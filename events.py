"""Group rewards. Only the local read-only NE exporter supplies participation."""
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
import sqlite3
import ne_bridge
from datetime import datetime, timezone, timedelta

CST = timezone(timedelta(hours=8))
SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns(
 code TEXT PRIMARY KEY, command TEXT, start INTEGER, kind TEXT, amount INTEGER,
 slots INTEGER, answer INTEGER, event TEXT DEFAULT '', stopped INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS awards(
 code TEXT, uid TEXT, account TEXT, amount INTEGER, PRIMARY KEY(code,uid), UNIQUE(code,account));
CREATE TABLE IF NOT EXISTS grants(request TEXT PRIMARY KEY);
"""
status = {}


def submit(a, b):
    def number(name, low=0, high=100000):
        n = b.get(name)
        if type(n) != int or not low <= n <= high:
            raise a.BizError(f'{name} 需为 {low} 到 {high} 的整数')
        return n

    kind = b.get('kind')
    if kind == 'rules':
        rules = [number(x) for x in ('daily', 'first', 'second', 'third')]
        rules.append(number('base', -1, 1))
        a.set_setting('group_rewards', json.dumps(rules))
        return
    if kind == 'stop':
        with a._db_lock, a.db() as c:
            c.execute('UPDATE campaigns SET stopped=1 WHERE code=?', (b.get('code'),))
        return
    start = int(time.time())
    if b.get('start'):
        try:
            start = int(datetime.strptime(b['start'], '%Y-%m-%dT%H:%M').replace(tzinfo=CST).timestamp())
        except (TypeError, ValueError):
            raise a.BizError('开启时间无效')
        if start < time.time() - 60:
            raise a.BizError('请选择未来的时间')
    amount = number('amount', 1)
    code = 'ND' + secrets.token_hex(8)
    answer = -1
    if kind == 'packet':
        slots = number('slots', 1, min(amount, 10000))
        note = ' '.join(str(b.get('note', '')).split())[:40]
        command = f'/ndpacket {code} {amount}分共{slots}份 {note}'
    elif kind == 'quiz':
        slots = number('slots')
        question, correct, options = secrets.choice(a.QUIZ)
        choices = list(options)
        secrets.SystemRandom().shuffle(choices)
        answer = choices.index(correct)
        command = f'/ndquiz {code} {question}？ ' + ' '.join(
            f'{letter}.{value}' for letter, value in zip('ABCD', choices))
        command += f' 答对+{amount}分' + (f' 限前{slots}人' if slots else '')
    else:
        raise a.BizError('未知活动')
    with a._db_lock, a.db() as c:
        c.execute('INSERT INTO campaigns(code,command,start,kind,amount,slots,answer) VALUES(?,?,?,?,?,?,?)',
                  (code, command, start, kind, amount, slots, answer))


def view(a):
    with a.db() as c:
        items = [dict(r) for r in c.execute("""SELECT p.*,count(w.uid) AS winners,coalesce(sum(w.amount),0) AS paid
          FROM campaigns p LEFT JOIN awards w ON p.code=w.code GROUP BY p.code ORDER BY p.rowid DESC LIMIT 50""")]
    return dict(items=items, direct=bool(os.environ.get("NE_GROUP_ID")), rules=json.loads(a.get_setting('group_rewards', '[0,0,0,0,-1]')),
                **status, online=abs(time.time()-status.get('at', 0)) < 20)


def settle(a, data, users):
    global status
    now = int(time.time())
    if abs(now - data['at']) > 20:
        raise ValueError('stale')
    day = datetime.fromtimestamp(now, CST).date().isoformat()
    index = {}
    for name, user in users.items():
        key = str(user.get('emby_id') or '').strip().lower()
        if key:
            h = hashlib.sha256(key.encode()).hexdigest()
            index[h] = None if h in index else (name, user)
    skipped = data['rejected']
    pending = 0
    with a._db_lock, a.db() as c:
        c.execute('BEGIN IMMEDIATE')
        rules = json.loads(a.get_setting('group_rewards', '[0,0,0,0,-1]'))
        for code, event, uid, account, choice in data['rows']:
            pair = index.get(account)
            if not pair or not a.eligible_user(pair[1]):
                skipped += 1
                continue
            if c.execute('SELECT 1 FROM awards WHERE code=? AND (uid=? OR account=?)',
                         (code, uid, account)).fetchone():
                continue
            if code == "private:" + day:
                if not c.execute("SELECT 1 FROM checkins WHERE username=? AND day=?", (pair[0],day)).fetchone():
                    a.checkin_tx(c, pair[0], "Telegram", datetime.fromtimestamp(now, CST).date())
                c.execute("INSERT INTO awards VALUES(?,?,?,0)", (code,uid,account))
                continue
            count, paid = c.execute('SELECT count(*),coalesce(sum(amount),0) FROM awards WHERE code=?',
                                    (code,)).fetchone()
            if code == day:
                if not any(rules[:4]):
                    continue
                amount = rules[0] + (rules[count+1] if count < 3 else 0)
                note = f'群签到 第{count+1}名'
                reason = 'group_checkin'
            else:
                p = c.execute('SELECT * FROM campaigns WHERE code=? AND stopped=0', (code,)).fetchone()
                if not p or now >= p['start']+86400:
                    continue
                if (p['kind'] == 'packet') != (choice is None):
                    continue
                if now < p['start']:
                    # Publishing before the scheduled time must not create a queue of early winners.
                    c.execute('UPDATE campaigns SET stopped=1 WHERE code=?', (code,))
                    continue
                if p['event'] and p['event'] != event:
                    continue
                if p['slots'] and count >= p['slots']:
                    continue
                reason = p['kind']
                if reason == 'quiz':
                    if rules[4] == -1 or type(choice) is not int or choice-rules[4] not in range(4):
                        pending += 1
                        continue
                    if choice-rules[4] != p['answer']:
                        continue
                    amount, note = p['amount'], '群影视猜谜'
                else:
                    if choice is not None:
                        continue
                    left, n = p['amount'] - paid, p['slots'] - count
                    amount = left if n == 1 else 1 + secrets.randbelow(min(left-n+1, 2*left//n))
                    note = '群红包'
                c.execute('UPDATE campaigns SET event=? WHERE code=?', (event, code))
            c.execute('INSERT INTO awards VALUES(?,?,?,?)', (code, uid, account, amount))
            if amount:
                a.add_points(c, pair[0], amount, reason, note, code)
    status = dict(at=data['at'], skipped=skipped, pending=pending,
                  matched=sum(bool(index.get(h)) for h in data['bindings']), bindings=len(data['bindings']))


def worker(a):
    last = None
    while True:
        try:
            group = a.get_setting("tg_group", os.environ.get("NE_GROUP_ID", ""))
            if group or os.environ.get("NE_GROUP_ID"):
                if group and int(group) >= 0:
                    raise ValueError("Invalid group")
                path = Path("/ne/telegram-bindings.db")
                c = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                try:
                    c.execute("BEGIN")
                    if c.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                        raise ValueError("Use the external exporter for WAL")
                    data = ne_bridge.snapshot(c, int(group or 0))
                finally:
                    c.close()
            else:
                with open(os.path.join(a.DATA_DIR, 'ne-events.json')) as f:
                    data = json.load(f)
            signature = (data['rows'], data['bindings'], data['rejected'], a.get_setting('group_rewards'),
                         int(time.time())//60)
            if signature != last or status.get("error"):
                settle(a, data, a.ne_all_users(force=True, require_complete=True))
                last = signature
            elif abs(data['at']-time.time()) < 20:
                status['at'] = data['at']
        except FileNotFoundError:
            pass
        except Exception as exc:
            if status.get('error') != type(exc).__name__:
                status['error'] = type(exc).__name__
                print('Group sync:', type(exc).__name__, flush=True)
        time.sleep(3)
