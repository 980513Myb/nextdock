import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import telegram_out as tg


class TelegramTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for key, val in dict(DB_PATH=str(Path(tmp.name)/"test.db"),NE_MOCK=True,
                             _ne_cache={"at":0,"users":{}}).items():
            context = patch.object(app,key,val)
            context.start()
            self.addCleanup(context.stop)
        app.init_db()
        self.body = dict(token="123456:"+"x"*34,proxy="http://test:dummy@localhost:7890",
                         group="-123456",person="123",enabled=True,verified="demo_bot")
        self.bot = dict(is_bot=True,username="demo_bot")

    def test_settings(self):
        with patch.object(tg,"call",return_value=self.bot) as send:
            t = tg.configure(app,self.body)
            self.assertEqual(send.call_args.args[1],"getMe")
            self.assertTrue(t['enabled'])
            self.assertTrue(t['has_proxy'])
            self.assertTrue(t['has_token'])
            self.assertEqual(t['group'],"-123456")
            for key in ('token','proxy','person','group'):
                self.assertNotIn(self.body[key],json.dumps(app.export_backup()))
            self.assertNotIn("dummy",json.dumps(t))
            self.assertNotIn(self.body['token'],json.dumps(t))
            with self.assertRaises(app.BizError):
                tg.configure(app,dict(self.body,verified="wrong"))
            with self.assertRaises(app.BizError):
                tg.configure(app,dict(self.body,group="123"))
            tg.configure(app,dict(self.body,proxy="",clear_proxy=True))
            self.assertFalse(tg.public(app)['has_proxy'])

    def test_only_telegram_tunnels(self):
        with patch.object(tg.http.client,"HTTPSConnection") as https:
            https.return_value.getresponse.return_value.status = 200
            https.return_value.getresponse.return_value.read.return_value = json.dumps(dict(ok=True,result=self.bot)).encode()
            tg.configure(app,self.body)
            self.assertEqual(https.return_value.set_tunnel.call_args.args[:2],("api.telegram.org",443))
            self.assertEqual(https.return_value.request.call_args.args[3]["Host"],"api.telegram.org")
            self.assertNotIn("Proxy-Authorization",https.return_value.request.call_args.args[3])
            with self.assertRaises(ValueError):
                tg.call({}, "getUpdates", {})
            self.assertFalse(any(getattr(x,'proxies',None) for x in app._ne_http.handlers))

    def test_private_binding_and_balance(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE tg_group_values(chat INTEGER,key TEXT,value TEXT);
        CREATE TABLE bot_user_bindings(telegram_id TEXT,account_id TEXT);
        INSERT INTO bot_user_bindings VALUES('123','abc'),('321','def'),('321','ghi');
        INSERT INTO tg_group_values VALUES(123,'nd_info','my'),(321,'nd_info','my'),(-123,'nd_info','my');""")
        cfg=dict(tg_enabled='1',tg_login='https://example.invalid',tg_person='123')
        self.assertEqual(list(tg.requests(db,cfg)),[123])
        self.assertEqual(list(tg.requests(db,dict(cfg,tg_person=''))),[123])
        user = dict(app.MOCK_USERS["alice"],emby_id="abc")
        with patch.dict(app.MOCK_USERS,alice=user), patch.object(tg,"call") as send:
            app.adjust_points('alice',91,"test")
            self.assertFalse(tg.reply(app,cfg,-123,"abc"))
            self.assertFalse(tg.reply(app,cfg,321,"abc"))
            self.assertFalse(tg.reply(app,cfg,123,"def"))
            self.assertTrue(tg.reply(app,cfg,123,"abc"))
            self.assertEqual(send.call_count,1)
            msg = send.call_args.args[2]
            self.assertEqual(msg["chat_id"],123)
            self.assertIn("当前积分：91 分",msg["text"])
            self.assertLess(msg["text"].index("到期时间"),msg["text"].index("当前积分"))
            self.assertLess(msg["text"].index("当前积分"),msg["text"].index("登录地址"))
            self.assertNotIn("reply_markup",msg)


if __name__=="__main__":
    unittest.main()
