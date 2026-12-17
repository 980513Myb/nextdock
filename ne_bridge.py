"""Run on the NE host. Read a single authorized group's events, never bot credentials."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time


def digest(value):
    return hashlib.sha256(str(value).strip().lower().encode()).hexdigest()


def snapshot(c, chat):
    day = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()
    aliases = {}
    for uid, account in c.execute("SELECT telegram_id,account_id FROM bot_user_bindings"):
        if account:
            aliases.setdefault(str(uid), set()).add(digest(account))
    rows = []
    rejected = 0

    def record(key, event, uid, account=None, answer=None):
        nonlocal rejected
        ids = aliases.get(str(uid), set())
        if len(ids) != 1 or (account and digest(account) not in ids):
            rejected += 1
            return
        rows.append([key, event, digest(uid), next(iter(ids)), answer])

    for uid, date in c.execute("SELECT uid,day FROM tg_checkin WHERE chat=? AND name='nd_daily' ORDER BY rowid", (chat,)):
        if str(date) in (day, day.replace('-', '')):
            record(day, day, uid)

    for uid, date in c.execute("SELECT uid,day FROM tg_checkin WHERE ((chat=uid AND chat>0) OR chat=?) AND name='nd_web'", (chat,)):
        if str(date) in (day, day.replace('-', '')):
            record("private:" + day, day, uid)

    for eid, raw in c.execute("SELECT id,settings FROM tg_activities WHERE chat=? AND deadline>? ORDER BY rowid",
                              (chat, int(time.time()) - 86400)):
        settings = {k.lower(): v for k, v in json.loads(raw).items()}
        title = str(settings.get('title', ''))
        m = re.match(r'^(积分红包|影视猜谜) (ND[0-9a-f]{16})\b', title)
        if not m:
            continue
        kind = 'signup' if m[1] == '积分红包' else 'poll'
        if settings.get('kind') != kind:
            continue
        for uid, account, choices in c.execute(
                "SELECT uid,account,choices FROM tg_participants WHERE event=? AND submitted=1 ORDER BY rowid", (eid,)):
            if not account:
                rejected += 1
                continue
            choice = None
            if kind == 'poll':
                try:
                    value = json.loads(choices)
                    choice = value[0] if isinstance(value, list) and len(value) == 1 else value
                except (ValueError, TypeError):
                    choice = 'unknown'
                if type(choice) is not int:
                    choice = 'unknown'
            record(m[2], digest(eid), uid, account, choice)
    return dict(at=int(time.time()), rows=rows, rejected=rejected,
                bindings=sorted({x for ids in aliases.values() for x in ids}))


def run(path, target, chat):
    c = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        c.execute('BEGIN')
        data = snapshot(c, chat)
    finally:
        c.close()
    with tempfile.NamedTemporaryFile(mode='w', dir=target, delete=False) as f:
        json.dump(data, f)
    os.replace(f.name, target / 'ne-events.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('database', type=Path)
    parser.add_argument('data_dir', type=Path)
    parser.add_argument('chat', type=int)
    args = parser.parse_args()
    if args.chat >= 0:
        parser.error('Specify one Telegram group ID')
    while True:
        try:
            run(args.database, args.data_dir, args.chat)
        except Exception as exc:
            print('NE event read failed:', type(exc).__name__, flush=True)
        time.sleep(3)
