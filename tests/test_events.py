import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app



class Rewards(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mock = patch.object(app, "DB_PATH", str(Path(tmp.name)/"test.db"))
        mock.start()
        self.addCleanup(mock.stop)
        app.init_db()
    def test_grant(self):
        app.batch_grant(9,'test',['1','2'],'once')
        with self.assertRaises(app.BizError):
            app.batch_grant(9,'test',['1','2'],'once')
        self.assertEqual(len(app.export_backup()['data']['ledger']),2)


    def test_registration(self):
        users = {"existing": {"emby_id":"old"}}
        with patch.object(app, "ne_all_users", return_value=users):
            app.sync_registration({"registration_points":"50"})
            users.update(new={"emby_id":"one"}, blocked={"emby_id":"two","load_balance":True})
            app.sync_registration()
            app.sync_registration()
            users["renamed"] = users.pop("new")
            users["blocked"]["load_balance"] = False
            app.sync_registration({"registration_points":"0"})
            users["while_off"] = {"emby_id":"three"}
            app.sync_registration({"registration_points":"20"})
            users["another"] = {"emby_id":"four"}
            app.sync_registration()
            data = app.export_backup()
            app.import_backup(data)
            app.sync_registration()
            self.assertEqual([(r["username"],r["delta"]) for r in app.export_backup()["data"]["ledger"]],
                             [("new",50),("another",20)])

    def test_prizes(self):
        for maximum in (10,20,100):
            for bucket in range(5):
                for end in (0,1):
                    with patch.object(app.secrets, "randbelow", side_effect=[bucket,(4 if not bucket else maximum-10)*end]):
                        self.assertEqual(app.draw_prize(maximum), (5,9)[end] if not bucket else (10,maximum)[end])

    def test_limit(self):
        for key in ("wheel_max","scratch_max"):
            with self.assertRaises(app.BizError):
                app.Handler.admin_post(app.Handler,"/admin/api/settings",{key:9})
        with patch.object(app,"require_eligible"):
            for k in ("wheel","scratch"):
                with patch.object(app.secrets,"randbelow",side_effect=[0,0]):
                    self.assertEqual(app.do_game(k,k)["points"],5)
                with self.assertRaises(app.BizError):
                    app.do_game(k,"wheel")


if __name__=="__main__":
    main()
