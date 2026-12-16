#!/usr/bin/env python3
"""帧界积分容器：NextEmby 积分账本（签到/兑换/红包/猜题/管理后台/TG机器人）。
仅用 Python 标准库。积分真值只在本容器 SQLite，NE 页面只做前台。
"""
import csv, hashlib, hmac, io, json, os, random, re, secrets, sqlite3, threading, time
import urllib.request, urllib.error
from datetime import datetime, timedelta, date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs, quote
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ = None

# ---------------- 配置（全部走环境变量，不写死任何密钥） ----------------
PORT = int(os.environ.get("PORT", "8787"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "points.db"))
NE_BASE = os.environ.get("NE_BASE", "https://fb.framebase.top").rstrip("/")
NE_API_KEY = os.environ.get("NE_API_KEY", "")
NE_MOCK = os.environ.get("NE_MOCK", "") == "1"          # 自测/演示模式，不连真实 NE
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")    # 必填，部署时在 compose 里改
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "") or ADMIN_PASSWORD or "change-me"
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")        # 独立积分机器人 token，不要用 Asuka 的
TG_GROUP_ID = os.environ.get("TG_GROUP_ID", "")          # 群 chat_id，如 -100xxxxxxxxxx
TG_ADMIN_IDS = {x.strip() for x in os.environ.get("TG_ADMIN_IDS", "").split(",") if x.strip()}
QUESTIONS_PATH = os.environ.get("QUESTIONS_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "questions.txt"))

ELIGIBLE_TEMPLATE = "自备网盘"
REDEEM_TIERS = {100: 7, 300: 30, 1800: 180, 3600: 360}   # 积分 -> 天数
CHECKIN_POINTS, STREAK3_BONUS, STREAK7_BONUS, QUIZ_POINTS = 10, 10, 20, 10

def now():
    return datetime.now(TZ) if TZ else datetime.now()
def today():
    return now().date()
def ts():
    return now().strftime("%Y-%m-%d %H:%M:%S")

# ---------------- 数据库 ----------------
_db_lock = threading.Lock()
def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY, tg_id TEXT UNIQUE, points INTEGER NOT NULL DEFAULT 0,
  streak INTEGER NOT NULL DEFAULT 0, last_checkin TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, delta INTEGER, balance_after INTEGER,
  reason TEXT, note TEXT, ref_id TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS checkins(
  username TEXT, day TEXT, points INTEGER, streak INTEGER, source TEXT,
  PRIMARY KEY(username, day));
CREATE TABLE IF NOT EXISTS redpackets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, total INTEGER, count INTEGER,
  remaining_total INTEGER, remaining_count INTEGER, created_by TEXT,
  status TEXT DEFAULT 'open', created_at TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS redpacket_claims(
  packet_id INTEGER, username TEXT, amount INTEGER, claimed_at TEXT,
  PRIMARY KEY(packet_id, username));
CREATE TABLE IF NOT EXISTS quizzes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, question TEXT, answer TEXT, options TEXT,
  prize INTEGER DEFAULT 10, status TEXT DEFAULT 'open', winner TEXT,
  created_by TEXT, created_at TEXT, day TEXT);
CREATE TABLE IF NOT EXISTS redemptions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, points_cost INTEGER, days INTEGER,
  old_expiry TEXT, new_expiry TEXT, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS bind_codes(
  code TEXT PRIMARY KEY, username TEXT, expires_at REAL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""
def init_db():
    with _db_lock, db() as c:
        c.executescript(SCHEMA)
        c.execute("INSERT OR IGNORE INTO settings VALUES('quiz_daily_enabled','0')")
        c.execute("INSERT OR IGNORE INTO settings VALUES('quiz_daily_time','20:00')")

def get_setting(k, default=""):
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
    return r["value"] if r else default
def set_setting(k, v):
    with _db_lock, db() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))

# 可配置规则（后台设置页改，存 settings 表，立即生效）
CONFIG_DEFAULTS = {"checkin_points": 10, "streak3_bonus": 10, "streak7_bonus": 20, "quiz_points": 10}
def cfg_int(k):
    try: return int(get_setting(k, str(CONFIG_DEFAULTS[k])))
    except Exception: return CONFIG_DEFAULTS[k]
def cfg_tiers():
    try:
        d = json.loads(get_setting("redeem_tiers", ""))
        return {int(k): int(v) for k, v in d.items() if int(k) > 0 and int(v) > 0}
    except Exception:
        return dict(REDEEM_TIERS)
def public_config():
    return {"checkin_points": cfg_int("checkin_points"), "streak3_bonus": cfg_int("streak3_bonus"),
            "streak7_bonus": cfg_int("streak7_bonus"), "quiz_points": cfg_int("quiz_points"),
            "tiers": [{"cost": k, "days": v} for k, v in sorted(cfg_tiers().items())]}

def ensure_user(c, username):
    c.execute("INSERT OR IGNORE INTO users(username,created_at) VALUES(?,?)", (username, ts()))
    return c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()

def add_points(c, username, delta, reason, note="", ref_id=""):
    """在已有事务连接 c 内加减分并写流水，返回新余额。"""
    u = ensure_user(c, username)
    bal = u["points"] + delta
    if bal < 0:
        raise ValueError("积分不足")
    c.execute("UPDATE users SET points=? WHERE username=?", (bal, username))
    c.execute("INSERT INTO ledger(username,delta,balance_after,reason,note,ref_id,created_at) VALUES(?,?,?,?,?,?,?)",
              (username, delta, bal, reason, note, str(ref_id), ts()))
    return bal

# ---------------- NE 接口 ----------------
_ne_cache = {"at": 0, "users": {}}
def ne_request(method, path, body=None, cookie=None, api_key=False, timeout=20):
    if NE_MOCK:
        return mock_ne(method, path, body, cookie)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + NE_API_KEY
    if cookie:
        headers["Cookie"] = cookie
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(NE_BASE + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")

# mock 数据仅自测用：X-Mock-User 头指定身份
MOCK_USERS = {
    "alice": {"username": "alice", "template": "自备网盘", "expiry_date": "2027-01-03", "p115_uid": "111"},
    "bob":   {"username": "bob", "template": "Vip", "expiry_date": "永不过期", "p115_uid": "load_balance"},
    "carol": {"username": "carol", "template": "自备网盘", "expiry_date": "2020-01-01", "p115_uid": "222"},
}
_mock_expiry = {}
def mock_ne(method, path, body, cookie):
    if path.startswith("/api/user/info"):
        name = (cookie or "").replace("mock=", "")
        u = MOCK_USERS.get(name)
        if not u:
            raise urllib.error.HTTPError(path, 401, "unauthorized", None, None)
        u = dict(u); u["expiry_date"] = _mock_expiry.get(name, u["expiry_date"])
        return {"user": u}
    if path.startswith("/api/users/list"):
        data = {}
        for n, u in MOCK_USERS.items():
            x = dict(u); x["expiry_date"] = _mock_expiry.get(n, u["expiry_date"]); data[n] = x
        return {"status": "success", "total": len(data), "data": data}
    if path.startswith("/api/users/batch_expiry"):
        for item in body["users"]:
            _mock_expiry[item["username"]] = item["expiry_date"]
        return {"status": "success", "count": len(body["users"])}
    raise urllib.error.HTTPError(path, 404, "not found", None, None)

def ne_all_users(force=False):
    """全部 NE 用户（缓存10分钟），username -> {template,p115_uid,expiry_date,...}"""
    if not force and time.time() - _ne_cache["at"] < 600 and _ne_cache["users"]:
        return _ne_cache["users"]
    r = ne_request("GET", "/api/users/list?page=1&pageSize=1000", api_key=True)
    users = r.get("data") or {}
    # data 可能是 dict 或 list，统一成 dict
    if isinstance(users, list):
        users = {u.get("username"): u for u in users if u.get("username")}
    _ne_cache.update(at=time.time(), users=users)
    return users

def eligible(username):
    u = ne_all_users().get(username)
    return bool(u and u.get("template") == ELIGIBLE_TEMPLATE)

def verify_ne_identity(cookie_header):
    """转发 NE 会话 cookie 调 /api/user/info，返回 user dict 或 None。"""
    if not cookie_header:
        return None
    try:
        r = ne_request("GET", "/api/user/info", cookie=cookie_header)
        u = r.get("user") or {}
        return u if u.get("username") else None
    except Exception:
        return None

# ---------------- 核心业务 ----------------
class BizError(Exception):
    pass

def require_eligible(username):
    if not eligible(username):
        raise BizError("当前分组无积分资格（仅自备网盘用户参加）")

def do_checkin(username, source="web", day=None):
    require_eligible(username)
    day = day or today()
    with _db_lock, db() as c:
        u = ensure_user(c, username)
        if c.execute("SELECT 1 FROM checkins WHERE username=? AND day=?", (username, str(day))).fetchone():
            raise BizError("今日已签到")
        last = u["last_checkin"]
        streak = u["streak"] + 1 if last == str(day - timedelta(days=1)) else 1
        pts = cfg_int("checkin_points")
        bonus = 0
        if streak == 3:
            bonus = cfg_int("streak3_bonus")
        elif streak == 7:
            bonus = cfg_int("streak7_bonus")          # 第7天只奖20，不与3天档叠加
        bal = add_points(c, username, pts, "checkin", f"每日签到（{source}）", str(day))
        if bonus:
            bal = add_points(c, username, bonus, f"streak{streak}", f"连续签到{streak}天奖励", str(day))
        c.execute("INSERT INTO checkins VALUES(?,?,?,?,?)", (username, str(day), pts + bonus, streak, source))
        c.execute("UPDATE users SET streak=?,last_checkin=? WHERE username=?", (streak, str(day), username))
        c.commit()
    return {"points": pts, "bonus": bonus, "streak": streak, "balance": bal}

def parse_expiry(s):
    if not s or "永不" in str(s):
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None

def do_redeem(username, cost):
    require_eligible(username)
    tiers = cfg_tiers()
    if cost not in tiers:
        raise BizError("兑换档位不存在")
    days = tiers[cost]
    ne_user = ne_all_users(force=True).get(username) or {}
    old_raw = ne_user.get("expiry_date")
    if old_raw and "永不" in str(old_raw):
        raise BizError("你的账号永不过期，无需兑换")
    old = parse_expiry(old_raw)
    base = max(old, today()) if old else today()   # 已过期从今天算
    new = base + timedelta(days=days)              # 叠加：3号兑7天 -> 10号
    with _db_lock, db() as c:
        u = ensure_user(c, username)
        if u["points"] < cost:
            raise BizError(f"积分不足，还差 {cost - u['points']} 分")
        # 先延到期，成功才扣分；失败不扣
        try:
            r = ne_request("POST", "/api/users/batch_expiry",
                           {"users": [{"username": username, "expiry_date": str(new)}]}, api_key=True)
            if r.get("status") not in ("success", None) and not r.get("count"):
                raise BizError("NE 延到期失败，未扣积分")
        except BizError:
            raise
        except Exception as e:
            raise BizError(f"NE 延到期失败，未扣积分：{e}")
        bal = add_points(c, username, -cost, "redeem", f"兑换{days}天", "")
        c.execute("INSERT INTO redemptions(username,points_cost,days,old_expiry,new_expiry,status,created_at) VALUES(?,?,?,?,?,'ok',?)",
                  (username, cost, days, str(old_raw), str(new), ts()))
        c.commit()
    _ne_cache["at"] = 0
    return {"days": days, "old_expiry": str(old_raw), "new_expiry": str(new), "balance": bal}

def split_redpacket(remaining_total, remaining_count):
    """随机分配，保底1分，且保证后面每人至少1分。"""
    if remaining_count == 1:
        return remaining_total
    hi = remaining_total - (remaining_count - 1)
    # 二倍均值法，封顶 hi
    amt = random.randint(1, max(1, int(remaining_total / remaining_count * 2)))
    return min(amt, hi)

def create_redpacket(total, count, created_by):
    if total < count or count < 1:
        raise BizError("总分必须不少于个数（每人保底1分）")
    with _db_lock, db() as c:
        cur = c.execute("INSERT INTO redpackets(total,count,remaining_total,remaining_count,created_by,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
                        (total, count, total, count, created_by, ts(), str(now() + timedelta(days=1))))
        c.commit()
        return cur.lastrowid

def claim_redpacket(packet_id, username):
    require_eligible(username)
    with _db_lock, db() as c:
        p = c.execute("SELECT * FROM redpackets WHERE id=?", (packet_id,)).fetchone()
        if not p or p["status"] != "open" or p["remaining_count"] < 1:
            raise BizError("红包已领完或已关闭")
        if c.execute("SELECT 1 FROM redpacket_claims WHERE packet_id=? AND username=?", (packet_id, username)).fetchone():
            raise BizError("你已经领过这个红包了")
        amt = split_redpacket(p["remaining_total"], p["remaining_count"])
        c.execute("INSERT INTO redpacket_claims VALUES(?,?,?,?)", (packet_id, username, amt, ts()))
        left_t, left_c = p["remaining_total"] - amt, p["remaining_count"] - 1
        c.execute("UPDATE redpackets SET remaining_total=?,remaining_count=?,status=? WHERE id=?",
                  (left_t, left_c, "done" if left_c == 0 else "open", packet_id))
        bal = add_points(c, username, amt, "redpacket", "群红包", packet_id)
        c.commit()
    return {"amount": amt, "balance": bal, "remaining_count": left_c}

def load_questions():
    qs = []
    try:
        for line in open(QUESTIONS_PATH, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [x.strip() for x in line.split("|")]
            if len(parts) >= 5:
                qs.append({"q": parts[0], "answer": parts[1], "options": parts[1:5],
                           "explain": parts[5] if len(parts) > 5 else ""})
    except FileNotFoundError:
        pass
    return qs

def create_quiz(created_by, day=None):
    qs = load_questions()
    if not qs:
        raise BizError("题库为空，请维护 questions.txt")
    item = random.choice(qs)
    opts = item["options"][:]
    random.shuffle(opts)
    with _db_lock, db() as c:
        cur = c.execute("INSERT INTO quizzes(question,answer,options,prize,created_by,created_at,day) VALUES(?,?,?,?,?,?,?)",
                        (item["q"], item["answer"], json.dumps(opts, ensure_ascii=False),
                         cfg_int("quiz_points"), created_by, ts(), str(day or today())))
        c.commit()
        qid = cur.lastrowid
    return {"id": qid, "question": item["q"], "options": opts, "prize": cfg_int("quiz_points")}

def answer_quiz(quiz_id, username, choice):
    require_eligible(username)
    with _db_lock, db() as c:
        q = c.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not q or q["status"] != "open":
            raise BizError("这道题已结束")
        if choice.strip() != q["answer"]:
            return {"correct": False}
        c.execute("UPDATE quizzes SET status='done',winner=? WHERE id=?", (username, quiz_id))
        bal = add_points(c, username, q["prize"], "quiz", "猜影视题答对", quiz_id)
        c.commit()
    return {"correct": True, "prize": q["prize"], "balance": bal}

def batch_grant(amount, note, usernames=None):
    """节日批量发放：默认全部自备网盘用户。返回 (人数, 总分)。"""
    if usernames is None:
        usernames = [n for n, u in ne_all_users(force=True).items() if u.get("template") == ELIGIBLE_TEMPLATE]
    with _db_lock, db() as c:
        for n in usernames:
            add_points(c, n, amount, "festival", note or "节日发放", "")
        c.commit()
    return len(usernames), amount * len(usernames)

def adjust_points(username, delta, note):
    with _db_lock, db() as c:
        bal = add_points(c, username, delta, "admin", note or "管理员调整", "")
        c.commit()
    return bal

def user_overview(username):
    ne_u = ne_all_users().get(username) or {}
    with db() as c:
        u = ensure_user(c, username); c.commit()
        week = []
        monday = today() - timedelta(days=today().weekday())
        done = {r["day"] for r in c.execute("SELECT day FROM checkins WHERE username=? AND day>=?", (username, str(monday)))}
        for i in range(7):
            d = monday + timedelta(days=i)
            week.append({"day": str(d), "weekday": i + 1, "checked": str(d) in done, "is_today": d == today()})
        ledger = [dict(r) for r in c.execute(
            "SELECT delta,balance_after,reason,note,created_at FROM ledger WHERE username=? ORDER BY id DESC LIMIT 30", (username,))]
    return {"username": username, "eligible": ne_u.get("template") == ELIGIBLE_TEMPLATE,
            "template": ne_u.get("template"), "expiry_date": ne_u.get("expiry_date"),
            "points": u["points"], "streak": u["streak"],
            "checked_today": u["last_checkin"] == str(today()), "week": week,
            "config": public_config(), "tiers": public_config()["tiers"],
            "ledger": ledger}

# ---------------- Telegram 机器人（独立 token，勿与 Asuka 盯群共用） ----------------
def tg_api(method, payload=None, timeout=35):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}",
        data=json.dumps(payload or {}).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def tg_send(chat_id, text, buttons=None):
    p = {"chat_id": chat_id, "text": text}
    if buttons:
        p["reply_markup"] = {"inline_keyboard": buttons}
    try:
        return tg_api("sendMessage", p, timeout=15)
    except Exception as e:
        print("tg send fail", e, flush=True)

def username_by_tg(tg_id):
    with db() as c:
        r = c.execute("SELECT username FROM users WHERE tg_id=?", (str(tg_id),)).fetchone()
    return r["username"] if r else None

def tg_handle(update):
    msg = update.get("message") or {}
    cb = update.get("callback_query") or {}
    if cb:
        data, chat_id = cb.get("data", ""), cb["message"]["chat"]["id"]
        tg_id = cb["from"]["id"]
        username = username_by_tg(tg_id)
        try:
            tg_api("answerCallbackQuery", {"callback_query_id": cb["id"]}, timeout=10)
        except Exception:
            pass
        if not username:
            tg_send(chat_id, "先绑定账号：在用户中心账户页生成绑定码，再私聊我发送 /bind 绑定码")
            return
        try:
            if data.startswith("rp:"):
                r = claim_redpacket(int(data[3:]), username)
                tg_send(chat_id, f"🧧 {username} 领到 {r['amount']} 分，余额 {r['balance']} 分")
            elif data.startswith("quiz:"):
                _, qid, idx = data.split(":")
                with db() as c:
                    q = c.execute("SELECT * FROM quizzes WHERE id=?", (int(qid),)).fetchone()
                opts = json.loads(q["options"]) if q else []
                r = answer_quiz(int(qid), username, opts[int(idx)] if opts else "")
                tg_send(chat_id, f"🎉 {username} 答对了，+{r['prize']} 分！" if r["correct"] else "不对，再想想～")
        except BizError as e:
            tg_send(chat_id, str(e))
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    chat_id, tg_id = msg["chat"]["id"], msg["from"]["id"]
    is_admin = str(tg_id) in TG_ADMIN_IDS
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    try:
        if cmd in ("/checkin", "/qd", "签到"):
            username = username_by_tg(tg_id)
            if not username:
                tg_send(chat_id, "先绑定账号：在用户中心账户页生成绑定码，再私聊我发送 /bind 绑定码"); return
            r = do_checkin(username, source="tg")
            tg_send(chat_id, f"✅ {username} 签到成功 +{r['points']} 分"
                    + (f"，连续{r['streak']}天奖励 +{r['bonus']} 分" if r["bonus"] else "")
                    + f"，余额 {r['balance']} 分")
        elif cmd == "/bind" and len(parts) == 2:
            with _db_lock, db() as c:
                row = c.execute("SELECT * FROM bind_codes WHERE code=?", (parts[1].upper(),)).fetchone()
                if not row or row["expires_at"] < time.time():
                    tg_send(chat_id, "绑定码无效或已过期，请在账户页重新生成"); return
                ensure_user(c, row["username"])
                c.execute("UPDATE users SET tg_id=? WHERE username=?", (str(tg_id), row["username"]))
                c.execute("DELETE FROM bind_codes WHERE code=?", (parts[1].upper(),))
                c.commit()
            tg_send(chat_id, f"绑定成功：{row['username']}，以后群里发 /checkin 就能签到")
        elif cmd == "/points":
            username = username_by_tg(tg_id)
            if not username:
                tg_send(chat_id, "先绑定账号再查积分"); return
            o = user_overview(username)
            tg_send(chat_id, f"{username} 当前 {o['points']} 分，连续签到 {o['streak']} 天，到期 {o['expiry_date']}")
        elif cmd == "/redpacket" and is_admin and len(parts) == 3:
            total, count = int(parts[1]), int(parts[2])
            pid = create_redpacket(total, count, f"tg:{tg_id}")
            tg_send(chat_id, f"🧧 红包来了！{total} 分 {count} 个，随机分配，先到先得（仅自备网盘用户）",
                    buttons=[[{"text": "领红包", "callback_data": f"rp:{pid}"}]])
        elif cmd == "/quiz" and is_admin:
            q = create_quiz(f"tg:{tg_id}")
            btns = [[{"text": o, "callback_data": f"quiz:{q['id']}:{i}"}] for i, o in enumerate(q["options"])]
            tg_send(chat_id, f"🎬 猜影视题（答对 +{q['prize']} 分）：\n{q['question']}", buttons=btns)
        elif cmd == "/quizdaily" and is_admin and len(parts) == 2:
            on = parts[1] in ("on", "开启", "1")
            set_setting("quiz_daily_enabled", "1" if on else "0")
            tg_send(chat_id, f"每日自动猜题已{'开启' if on else '关闭'}（{get_setting('quiz_daily_time','20:00')}）")
    except BizError as e:
        tg_send(chat_id, str(e))
    except Exception as e:
        print("tg handle fail", e, flush=True)

def tg_poll_loop():
    offset = 0
    while True:
        try:
            r = tg_api("getUpdates", {"offset": offset, "timeout": 25})
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                tg_handle(u)
        except Exception as e:
            print("tg poll fail", e, flush=True); time.sleep(5)

def daily_quiz_loop():
    sent = ""
    while True:
        try:
            if (TG_BOT_TOKEN and TG_GROUP_ID and get_setting("quiz_daily_enabled") == "1"
                    and now().strftime("%H:%M") == get_setting("quiz_daily_time", "20:00")
                    and sent != str(today())):
                sent = str(today())
                q = create_quiz("daily")
                btns = [[{"text": o, "callback_data": f"quiz:{q['id']}:{i}"}] for i, o in enumerate(q["options"])]
                tg_send(int(TG_GROUP_ID), f"🎬 每日猜影视题（答对 +{q['prize']} 分）：\n{q['question']}", buttons=btns)
        except Exception as e:
            print("daily quiz fail", e, flush=True)
        time.sleep(30)

# ---------------- HTTP 服务 ----------------
_rate = {}
def rate_ok(key, limit=60):
    t = time.time()
    hits = [x for x in _rate.get(key, []) if t - x < 60]
    hits.append(t); _rate[key] = hits
    return len(hits) <= limit

def admin_token():
    exp = str(int(time.time()) + 7 * 86400)
    sig = hmac.new(ADMIN_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"
def admin_ok(cookie_header):
    try:
        tok = SimpleCookie(cookie_header or "")["points_admin"].value
        exp, sig = tok.split(".")
        return int(exp) > time.time() and hmac.compare_digest(
            sig, hmac.new(ADMIN_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest())
    except Exception:
        return False

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)
    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}
    def identity(self):
        # 容器挂在 fb.framebase.top 同域名下，浏览器自动带 NE 会话 cookie
        cookie = self.headers.get("Cookie", "")
        if NE_MOCK and self.headers.get("X-Mock-User"):
            cookie = "mock=" + self.headers["X-Mock-User"]
        return verify_ne_identity(cookie)

    def do_GET(self):
        p = urlparse(self.path); q = parse_qs(p.query)
        try:
            if p.path == "/health":
                return self.send_json({"ok": True, "service": "nextdock-points"})
            if p.path in ("/", "/admin"):
                body = ADMIN_HTML.encode()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers(); return self.wfile.write(body)
            if p.path == "/points/me":
                u = self.identity()
                if not u: return self.send_json({"error": "未登录"}, 401)
                return self.send_json(user_overview(u["username"]))
            if p.path.startswith("/admin/api/"):
                if not admin_ok(self.headers.get("Cookie", "")):
                    return self.send_json({"error": "未登录"}, 401)
                return self.admin_get(p.path, q)
            return self.send_json({"error": "not found"}, 404)
        except BizError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        p = urlparse(self.path)
        if not rate_ok(self.client_address[0]):
            return self.send_json({"error": "请求太频繁"}, 429)
        body = self.read_json()
        try:
            if p.path == "/admin/api/login":
                if ADMIN_PASSWORD and body.get("username") == ADMIN_USER and hmac.compare_digest(str(body.get("password", "")), ADMIN_PASSWORD):
                    return self.send_json({"ok": True}, headers={
                        "Set-Cookie": f"points_admin={admin_token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"})
                return self.send_json({"error": "账号或密码错误"}, 401)
            if p.path.startswith("/points/"):
                u = self.identity()
                if not u: return self.send_json({"error": "未登录"}, 401)
                name = u["username"]
                if p.path == "/points/checkin":
                    return self.send_json(do_checkin(name, "web"))
                if p.path == "/points/redeem":
                    return self.send_json(do_redeem(name, int(body.get("cost", 0))))
                if p.path == "/points/bind-code":
                    require_eligible(name)
                    code = secrets.token_hex(3).upper()
                    with _db_lock, db() as c:
                        ensure_user(c, name)
                        c.execute("INSERT OR REPLACE INTO bind_codes VALUES(?,?,?)", (code, name, time.time() + 600))
                        c.commit()
                    return self.send_json({"code": code, "expires_in": 600})
            if p.path.startswith("/admin/api/"):
                if not admin_ok(self.headers.get("Cookie", "")):
                    return self.send_json({"error": "未登录"}, 401)
                return self.admin_post(p.path, body)
            return self.send_json({"error": "not found"}, 404)
        except BizError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)

    # ---- 管理后台 API ----
    def admin_get(self, path, q):
        if path == "/admin/api/overview":
            ne = ne_all_users()
            elig = [n for n, u in ne.items() if u.get("template") == ELIGIBLE_TEMPLATE]
            with db() as c:
                pool = c.execute("SELECT COALESCE(SUM(points),0) s FROM users").fetchone()["s"]
                today_n = c.execute("SELECT COUNT(*) n FROM checkins WHERE day=?", (str(today()),)).fetchone()["n"]
                week = []
                for i in range(6, -1, -1):
                    d = today() - timedelta(days=i)
                    week.append({"day": str(d), "n": c.execute("SELECT COUNT(*) n FROM checkins WHERE day=?", (str(d),)).fetchone()["n"]})
                red_today = c.execute("SELECT COUNT(*) n,COALESCE(SUM(points_cost),0) s FROM redemptions WHERE date(created_at)=?", (str(today()),)).fetchone()
            groups = {}
            for u in ne.values():
                groups[u.get("template") or "N/A"] = groups.get(u.get("template") or "N/A", 0) + 1
            return self.send_json({"total_users": len(ne), "eligible": len(elig), "groups": groups,
                "points_pool": pool, "today_checkin": today_n, "week": week,
                "today_redeem_count": red_today["n"], "today_redeem_points": red_today["s"],
                "quiz_daily_enabled": get_setting("quiz_daily_enabled") == "1",
                "quiz_daily_time": get_setting("quiz_daily_time", "20:00"), "config": public_config()})
        if path == "/admin/api/users":
            ne = ne_all_users()
            search = (q.get("search") or [""])[0].lower()
            with db() as c:
                rows = {r["username"]: dict(r) for r in c.execute("SELECT * FROM users")}
                agg = {r["username"]: dict(r) for r in c.execute(
                    "SELECT username,SUM(CASE WHEN delta>0 THEN delta ELSE 0 END) gained,"
                    "SUM(CASE WHEN reason='redeem' THEN -delta ELSE 0 END) redeemed FROM ledger GROUP BY username")}
            out = []
            for name, u in ne.items():
                if search and search not in name.lower():
                    continue
                r = rows.get(name, {})
                out.append({"username": name, "template": u.get("template"), "expiry_date": u.get("expiry_date"),
                    "points": r.get("points", 0), "streak": r.get("streak", 0),
                    "last_checkin": r.get("last_checkin"), "tg_bound": bool(r.get("tg_id")),
                    "gained": (agg.get(name) or {}).get("gained") or 0,
                    "redeemed": (agg.get(name) or {}).get("redeemed") or 0})
            out.sort(key=lambda x: -x["points"])
            return self.send_json({"users": out})
        if path == "/admin/api/ledger":
            name = (q.get("username") or [""])[0]
            with db() as c:
                if name:
                    rows = c.execute("SELECT * FROM ledger WHERE username=? ORDER BY id DESC LIMIT 200", (name,))
                else:
                    rows = c.execute("SELECT * FROM ledger ORDER BY id DESC LIMIT 200")
                return self.send_json({"ledger": [dict(r) for r in rows]})
        if path == "/admin/api/activities":
            with db() as c:
                return self.send_json({
                    "redpackets": [dict(r) for r in c.execute("SELECT * FROM redpackets ORDER BY id DESC LIMIT 50")],
                    "claims": [dict(r) for r in c.execute("SELECT * FROM redpacket_claims ORDER BY claimed_at DESC LIMIT 100")],
                    "quizzes": [dict(r) for r in c.execute("SELECT * FROM quizzes ORDER BY id DESC LIMIT 50")],
                    "redemptions": [dict(r) for r in c.execute("SELECT * FROM redemptions ORDER BY id DESC LIMIT 100")]})
        if path == "/admin/api/export.csv":
            buf = io.StringIO(); w = csv.writer(buf)
            w.writerow(["username", "template", "points", "streak", "last_checkin", "expiry_date"])
            ne = ne_all_users()
            with db() as c:
                rows = {r["username"]: r for r in c.execute("SELECT * FROM users")}
            for name, u in sorted(ne.items()):
                r = rows.get(name)
                w.writerow([name, u.get("template"), r["points"] if r else 0,
                            r["streak"] if r else 0, r["last_checkin"] if r else "", u.get("expiry_date")])
            body = ("﻿" + buf.getvalue()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename=points.csv")
            self.end_headers(); return self.wfile.write(body)
        return self.send_json({"error": "not found"}, 404)

    def admin_post(self, path, body):
        if path == "/admin/api/adjust":
            bal = adjust_points(body["username"], int(body["delta"]), body.get("note", ""))
            return self.send_json({"ok": True, "balance": bal})
        if path == "/admin/api/batch-grant":
            amount, note = int(body["amount"]), body.get("note", "")
            names = [n for n, u in ne_all_users(force=True).items() if u.get("template") == ELIGIBLE_TEMPLATE]
            if body.get("preview"):
                return self.send_json({"preview": True, "count": len(names), "total": amount * len(names)})
            n, total = batch_grant(amount, note, names)
            return self.send_json({"ok": True, "count": n, "total": total})
        if path == "/admin/api/redpacket":
            pid = create_redpacket(int(body["total"]), int(body["count"]), "admin")
            if TG_BOT_TOKEN and TG_GROUP_ID:
                tg_send(int(TG_GROUP_ID), f"🧧 红包来了！{body['total']} 分 {body['count']} 个，随机分配，先到先得（仅自备网盘用户）",
                        buttons=[[{"text": "领红包", "callback_data": f"rp:{pid}"}]])
            return self.send_json({"ok": True, "id": pid})
        if path == "/admin/api/quiz":
            q = create_quiz("admin")
            if TG_BOT_TOKEN and TG_GROUP_ID:
                btns = [[{"text": o, "callback_data": f"quiz:{q['id']}:{i}"}] for i, o in enumerate(q["options"])]
                tg_send(int(TG_GROUP_ID), f"🎬 猜影视题（答对 +{q['prize']} 分）：\n{q['question']}", buttons=btns)
            return self.send_json({"ok": True, "quiz": q})
        if path == "/admin/api/settings":
            if "quiz_daily_enabled" in body:
                set_setting("quiz_daily_enabled", "1" if body["quiz_daily_enabled"] else "0")
            if "quiz_daily_time" in body:
                set_setting("quiz_daily_time", body["quiz_daily_time"])
            for k in CONFIG_DEFAULTS:
                if k in body:
                    v = int(body[k])
                    if v < 0: raise BizError("积分不能为负")
                    set_setting(k, v)
            if "redeem_tiers" in body:
                tiers = {}
                for t in body["redeem_tiers"]:
                    cost, days = int(t["cost"]), int(t["days"])
                    if cost <= 0 or days <= 0: raise BizError("档位积分和天数必须大于0")
                    tiers[str(cost)] = days
                if not tiers: raise BizError("至少保留一个兑换档位")
                set_setting("redeem_tiers", json.dumps(tiers))
            return self.send_json({"ok": True, "config": public_config()})
        return self.send_json({"error": "not found"}, 404)

ADMIN_HTML = ""
def load_admin_html():
    global ADMIN_HTML
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin.html")
    try:
        ADMIN_HTML = open(p, encoding="utf-8").read()
    except FileNotFoundError:
        ADMIN_HTML = "<h1>nextdock points</h1>"

def main():
    init_db(); load_admin_html()
    if TG_BOT_TOKEN:
        threading.Thread(target=tg_poll_loop, daemon=True).start()
        threading.Thread(target=daily_quiz_loop, daemon=True).start()
        print("TG 积分机器人已启动（独立 token）", flush=True)
    print(f"nextdock 积分容器启动 :{PORT} mock={NE_MOCK}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
