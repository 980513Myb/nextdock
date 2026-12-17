"""Offline sync regression tests, using an isolated SQLite database."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app


class SyncTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        for key, val in dict(DB_PATH=os.path.join(temp.name, 'test.db'), NE_MOCK=True,
                             _ne_cache={"at": 0, "users": {}}, _mock_expiry={},
                             MOCK_USERS={k: dict(v) for k, v in app.MOCK_USERS.items()}).items():
            mock = patch.object(app, key, val)
            mock.start()
            self.addCleanup(mock.stop)
        app.init_db()

    def listing(self):
        with patch.object(app.Handler, 'send_json', side_effect=lambda obj: obj):
            result = app.Handler.admin_get(app.Handler, '/admin/api/users', {})
            return {u['username']: u for u in result['users']}

    def test_new_and_changed(self):
        self.assertNotIn('new', self.listing())
        app.MOCK_USERS['new'] = dict(app.MOCK_USERS['alice'], username='new')
        self.assertTrue(app.user_overview('new')['eligible'])
        self.assertIn('new', self.listing())
        app.adjust_points('new', 25, 'test')
        app.MOCK_USERS['new'].update(template='updated', expiry_date='2032-12-31', p115_uid='load_balance')
        with self.assertRaises(app.BizError):
            app.do_checkin('new')
        user = self.listing()['new']
        self.assertFalse(user['eligible'])
        self.assertEqual((user['template'], user['expiry_date'], user['points']), ('updated', '2032-12-31', 25))
        del app.MOCK_USERS['new']
        self.assertNotIn('new', self.listing())

    def test_adjustment(self):
        app.adjust_points("alice", 8, "one", "id", 0)
        for args in [(8,"one","id",0), (9,"old","id2",0), (-9,"over","id3",8)]:
            with self.assertRaises(app.BizError):
                app.adjust_points("alice", *args)
        self.assertEqual(app.user_overview("alice")["points"], 8)
        self.assertEqual(app.adjust_points("alice", -8, "ok", "id3", 8), 0)
        with self.assertRaises(app.BizError):
            app.adjust_points("removed", 10, "no")

    def test_temporary(self):
        app.MOCK_USERS["tmp"] = dict(app.MOCK_USERS["alice"], username="tmp", in_temporary_list=True)
        self.assertNotIn("tmp", app.fetch_users())
        self.assertTrue(self.listing()["tmp"]["temporary"])
        self.assertTrue(app.user_overview("tmp")["eligible"])
        app.MOCK_USERS["tmp"].update(template="another", in_temporary_list=False)
        self.assertEqual(self.listing()["tmp"]["template"], "another")
        self.assertFalse(self.listing()["tmp"]["temporary"])
        self.assertEqual(len(self.listing()), 4)
        self.assertFalse(app.lookup_user("tm"))

    def test_pagination(self):
        pages = [{'data': [{'username': str(i)}], 'total': 3} for i in range(3)]
        with patch.object(app, 'ne_request', side_effect=pages + [{'temp_user_list': []}]):
            self.assertEqual(len(self.listing()), 3)
        with patch.object(app, 'ne_request', return_value=pages[0]):
            with self.assertRaises(app.BizError):
                self.listing()
        self.assertEqual(len(app._ne_cache['users']), 3)

    def test_identity(self):
        self.assertIsNone(app.verify_ne_identity("session=; user_session="))
        with self.assertRaises(app.IdentityError):
            app.verify_ne_identity("mock=unknown")
        self.assertEqual(app.verify_ne_identity('mock=alice')['username'], 'alice')
        app.save_web_config({'ne_base': 'http://admin.local', 'user_base': 'http://login.local'})
        with patch.object(app, 'NE_MOCK', False), patch.object(app._ne_http, 'open') as send:
            send.return_value.__enter__.return_value.read.return_value = b'{}'
            app.ne_request('GET', '/api/user/info', cookie='mock=alice')
            req = send.call_args.args[0]
            self.assertEqual(req.host, 'login.local')
            self.assertNotIn('Authorization', req.headers)
            app.ne_request('GET', '/api/users/list', api_key=True)
            req = send.call_args.args[0]
            self.assertEqual(req.host, 'admin.local')
            self.assertNotIn('Cookie', req.headers)

    def test_permanent(self):
        app.adjust_points("alice", 150, "test")
        for value in ("永不过期", "永久", "9999-12-31"):
            app.MOCK_USERS["alice"]["expiry_date"] = value
            result = app.do_redeem("alice", 100)
            self.assertEqual(result["balance"], 150)
            self.assertTrue(result["permanent"])
            self.assertEqual(app._mock_expiry, {})

    def test_noop(self):
        app.adjust_points("alice", 100, "test")
        original = app.ne_request
        def noop(method, path, *args, **kwargs):
            if method == "POST":
                return {"status": "success"}
            return original(method, path, *args, **kwargs)
        with patch.object(app, "ne_request", noop), patch.object(app.time, "sleep"):
            with self.assertRaises(app.BizError):
                app.do_redeem("alice", 100)
        self.assertEqual(app.user_overview("alice")["points"], 100)

    def test_refund(self):
        app.adjust_points('alice', 100, 'test')
        with patch.object(app, 'ne_request', side_effect=[{'data':app.MOCK_USERS}, {'status':'success','count':0}]):
            with self.assertRaises(app.BizError):
                app.do_redeem('alice', 100)
        self.assertEqual(app.user_overview('alice')['points'], 100)


if __name__ == '__main__':
    unittest.main()
