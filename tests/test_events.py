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
import events
import ne_bridge


class Group(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mock = patch.object(app, "DB_PATH", str(Path(tmp.name)/"test.db"))
        mock.start()
        self.addCleanup(mock.stop)
        app.init_db()
        self.users = {str(i):dict(emby_id=str(i), load_balance=i==0) for i in range(8)}
        self.c = sqlite3.connect(':memory:')
        self.addCleanup(self.c.close)
        self.c.executescript("""
            CREATE TABLE bot_user_bindings(telegram_id,account_id);
            CREATE TABLE tg_checkin(uid,day,chat,name);
            CREATE TABLE tg_activities(id,settings,chat,deadline);
            CREATE TABLE tg_participants(event,uid,account,choices,submitted);
        """)
        self.c.executemany("INSERT INTO bot_user_bindings VALUES(?,?)", [(i,str(i)) for i in range(8)])

    def sync(self):
        data = ne_bridge.snapshot(self.c, -1)
        for _ in range(2):
            events.settle(app, data, self.users)

    def rules(self):
        events.submit(app,dict(kind='rules',daily=5,first=30,second=20,third=10,base=0))

    def test_private_and_web_share_one_checkin(self):
        day = datetime.now(events.CST).date()
        app.set_setting("checkin_points", "17")
        app.set_setting("streak3_bonus", "23")
        with app.db() as c:
            app.checkin_tx(c, "1", "web", day-app.timedelta(days=2))
            app.checkin_tx(c, "1", "web", day-app.timedelta(days=1))
            app.checkin_tx(c, "2", "web", day)
        self.c.executemany("INSERT INTO tg_checkin VALUES(?,?,?,'nd_web')",
                           [(1,str(day),1),(2,str(day),2),(3,str(day),-1),(4,str(day),5),(5,str(day),-2),(1,str(day),-1)])
        self.sync()
        with app.db() as c:
            self.assertEqual(c.execute("SELECT points FROM users WHERE username='1'").fetchone()[0], 74)
            self.assertEqual(c.execute("SELECT points FROM users WHERE username='2'").fetchone()[0], 17)
            self.assertEqual(c.execute("SELECT count(*) FROM checkins").fetchone()[0], 5)
            self.assertEqual(c.execute("SELECT points FROM users WHERE username='3'").fetchone()[0], 17)
            self.assertFalse(c.execute("SELECT 1 FROM users WHERE username IN ('4','5')").fetchone())
            with self.assertRaises(app.BizError):
                app.checkin_tx(c, "1", "web", day)

    def test_daily(self):
        day = datetime.now(events.CST).date().isoformat()
        self.c.executemany("INSERT INTO tg_checkin VALUES(?,?,?,'nd_daily')",[(i,day,-1) for i in range(9)]+[(2,day,-2)])
        self.sync()
        self.assertFalse(app.export_backup()['data']['ledger'])
        self.rules()
        self.sync()
        self.assertEqual([r['delta'] for r in app.export_backup()['data']['ledger']], [35,25,15,5,5,5,5])

    def create(self, kind, slots):
        events.submit(app, dict(kind=kind,amount=23,slots=slots))
        p = events.view(app)['items'][0]
        title = ('积分红包 ' if kind=='packet' else '影视猜谜 ') + p['command'].split(' ',1)[1]
        settings = dict(title=title,kind='signup' if kind=='packet' else 'poll')
        self.c.execute("INSERT INTO tg_activities VALUES(1,?,-1,?)", (app.json.dumps(settings),time.time()+86400))
        self.c.executemany("INSERT INTO tg_participants VALUES(1,?,?,?,1)",
                           [(i,str(i),str([(p['answer']+int(i==1))%4])) for i in range(8)])
        return p

    def test_packet(self):
        with self.assertRaises(app.BizError):
            events.submit(app,dict(kind='packet',amount=2,slots=3))
        self.create('packet',5)
        self.sync()
        backup = app.export_backup()
        app.import_backup(backup)
        self.sync()
        rewards = [r['delta'] for r in app.export_backup()['data']['ledger']]
        self.assertEqual((len(rewards),sum(rewards)),(5,23))
        self.assertGreater(min(rewards),0)

    def test_quiz(self):
        self.create('quiz',0)
        self.sync()
        self.assertFalse(app.export_backup()['data']['ledger'])
        self.rules()
        self.sync()
        self.assertEqual(events.view(app)['items'][0]['paid'],6*23)

    def test_grant(self):
        app.batch_grant(9,'test',['1','2'],'once')
        with self.assertRaises(app.BizError):
            app.batch_grant(9,'test',['1','2'],'once')
        self.assertEqual(len(app.export_backup()['data']['ledger']),2)

    def test_direct(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"telegram-bindings.db"
            target = sqlite3.connect(path)
            self.c.commit()
            self.c.backup(target)
            target.close()
            with patch.dict(app.os.environ, NE_GROUP_ID="-1"), patch.object(events, "Path",return_value=path), \
                    patch.object(app, "ne_all_users", return_value=self.users), \
                    patch.object(events.time, "sleep", side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    events.worker(app)
                state = events.view(app)
                self.assertTrue(state["online"] and state["direct"])
                self.assertEqual(state["matched"], 8)

    def test_early(self):
        self.create('packet',3)
        with app.db() as c:
            c.execute("UPDATE campaigns SET start=start+3600")
        self.sync()
        self.assertFalse(app.export_backup()['data']['ledger'])


if __name__ == '__main__':
    main()
