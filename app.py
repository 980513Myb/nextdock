#!/usr/bin/env python3
"""帧界积分容器：NextEmby 积分账本（页面签到/兑换/管理后台）。
仅用 Python 标准库。积分真值只在本容器 SQLite，NE 页面只做前台。
"""
import sys, telegram_out
import csv, hashlib, hmac, io, json, os, random, re, secrets, sqlite3, threading, time
import urllib.request, urllib.error
from contextlib import contextmanager
from datetime import datetime, timedelta, date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs, quote
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    from datetime import timezone
    TZ = timezone(timedelta(hours=8))

# ---------------- 配置（全部走环境变量，不写死任何密钥） ----------------
PORT = int(os.environ.get("PORT", "8787"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "points.db"))
NE_BASE = os.environ.get("NE_BASE", "").rstrip("/")
NE_API_KEY = os.environ.get("NE_API_KEY", "")
NE_BOT_KEY = os.environ.get("NE_BOT_KEY", "")  # NE 现有 Bot 调用群签到的共享密钥；未设置时复用 NE_API_KEY
NE_MOCK = os.environ.get("NE_MOCK", "") == "1"          # 自测/演示模式，不连真实 NE
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")    # 必填，部署时在 compose 里改
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "") or ADMIN_PASSWORD or "change-me"

ELIGIBLE_LABEL = "可签到"  # 分组名读 NE template，不写死
REDEEM_TIERS = {100: 7, 300: 30, 1800: 180, 3600: 360}   # 积分 -> 天数
CHECKIN_POINTS, STREAK3_BONUS, STREAK7_BONUS = 10, 10, 20

def now():
    return datetime.now(TZ) if TZ else datetime.now()
def today():
    return now().date()
def ts():
    return now().strftime("%Y-%m-%d %H:%M:%S")

# ---------------- 数据库 ----------------
_db_lock = threading.Lock()
@contextmanager
def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    try:
        with c:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            yield c
    finally:
        c.close()

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns(
 code TEXT PRIMARY KEY, command TEXT, start INTEGER, kind TEXT, amount INTEGER,
 slots INTEGER, answer INTEGER, event TEXT DEFAULT '', stopped INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS awards(
 code TEXT, uid TEXT, account TEXT, amount INTEGER, PRIMARY KEY(code,uid), UNIQUE(code,account));
CREATE TABLE IF NOT EXISTS grants(request TEXT PRIMARY KEY);

CREATE TABLE IF NOT EXISTS registrations(account TEXT PRIMARY KEY, username TEXT NOT NULL, awarded INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY, points INTEGER NOT NULL DEFAULT 0,
  streak INTEGER NOT NULL DEFAULT 0, last_checkin TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, delta INTEGER, balance_after INTEGER,
  reason TEXT, note TEXT, ref_id TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS checkins(
  username TEXT, day TEXT, points INTEGER, streak INTEGER, source TEXT,
  PRIMARY KEY(username, day));
CREATE TABLE IF NOT EXISTS redemptions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, points_cost INTEGER, days INTEGER,
  old_expiry TEXT, new_expiry TEXT, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS game_plays(
  username TEXT, day TEXT, kind TEXT, points INTEGER, created_at TEXT,
  PRIMARY KEY(username, day));
CREATE TABLE IF NOT EXISTS group_packets(
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL, creator_username TEXT NOT NULL,
  total_points INTEGER NOT NULL, remaining_points INTEGER NOT NULL,
  total_count INTEGER NOT NULL, remaining_count INTEGER NOT NULL,
  note TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS packet_claims(
  packet_id TEXT NOT NULL, username TEXT NOT NULL, telegram_id TEXT NOT NULL,
  points INTEGER NOT NULL, claimed_at TEXT, PRIMARY KEY(packet_id, username));
CREATE TABLE IF NOT EXISTS group_quizzes(
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL, creator_username TEXT NOT NULL,
  question TEXT NOT NULL, answer TEXT NOT NULL, reward INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', created_at TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS quiz_answers(
  quiz_id TEXT NOT NULL, username TEXT NOT NULL, telegram_id TEXT NOT NULL,
  correct INTEGER NOT NULL, points INTEGER NOT NULL, answered_at TEXT,
  PRIMARY KEY(quiz_id, username));
"""
def init_db():
    with _db_lock, db() as c:
        c.executescript(SCHEMA)

def get_setting(k, default=""):
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
    return r["value"] if r else default
def set_setting(k, v):
    with _db_lock, db() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))

# ---- 网页配置（存 data/points.db settings，环境变量仅作首次兜底） ----
def cfg_ne_base(): return (get_setting("cfg_ne_base") or NE_BASE).rstrip("/")
def cfg_user_base():
    return (get_setting("cfg_user_base") or os.environ.get("NE_USER_BASE", "") or cfg_ne_base()).rstrip("/")
def cfg_ne_key(): return get_setting("cfg_ne_api_key") or NE_API_KEY
def cfg_bot_key(): return get_setting("cfg_ne_bot_key") or NE_BOT_KEY or cfg_ne_key()
def cfg_public_base(): return get_setting("cfg_public_base").rstrip("/")  # 容器外网地址，给 NE 页面用
def cfg_admin_user(): return get_setting("cfg_admin_user") or ADMIN_USER
def _hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 120000).hex()
    return f"{salt}${h}"
def admin_configured(): return bool(get_setting("cfg_admin_pass_hash") or ADMIN_PASSWORD)
def check_admin_pw(user, pw):
    if user != cfg_admin_user(): return False
    stored = get_setting("cfg_admin_pass_hash")
    if stored:
        try: return hmac.compare_digest(_hash_pw(pw, stored.split("$")[0]), stored)
        except Exception: return False
    return bool(ADMIN_PASSWORD) and hmac.compare_digest(pw, ADMIN_PASSWORD)
def cfg_admin_secret():
    v = get_setting("cfg_admin_secret")
    if not v:
        v = ADMIN_SECRET if ADMIN_SECRET != "change-me" else secrets.token_hex(32)
        set_setting("cfg_admin_secret", v)
    return v
def save_web_config(body, first=False):
    if body.get("user_base") is not None:
        v = str(body["user_base"]).strip().rstrip("/")
        if v:
            u = urlparse(v)
            if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
                raise BizError("用户中心地址格式不正确")
        set_setting("cfg_user_base", v)
    if body.get("ne_base") is not None:
        v = str(body["ne_base"]).strip().rstrip("/")
        if v and not v.startswith(("http://","https://")): raise BizError("NE 地址需以 http:// 或 https:// 开头")
        if v: set_setting("cfg_ne_base", v)
    if body.get("ne_api_key"): set_setting("cfg_ne_api_key", str(body["ne_api_key"]).strip())
    if body.get("public_base") is not None:
        v = str(body["public_base"]).strip().rstrip("/")
        if v and not v.startswith(("http://","https://")): raise BizError("容器外网地址需以 http:// 或 https:// 开头")
        set_setting("cfg_public_base", v)
    if body.get("admin_user"): set_setting("cfg_admin_user", str(body["admin_user"]).strip())
    if body.get("admin_password"):
        if len(str(body["admin_password"])) < 6: raise BizError("管理员密码至少 6 位")
        set_setting("cfg_admin_pass_hash", _hash_pw(str(body["admin_password"])))
    cfg_admin_secret(); _ne_cache["at"] = 0
def masked_config():
    return {"configured": admin_configured(), "ne_base": cfg_ne_base(), "user_base": get_setting("cfg_user_base"),
            "has_ne_api_key": bool(cfg_ne_key()), "admin_user": cfg_admin_user(),
            "public_base": cfg_public_base()}

def _test_http(url, headers=None):
    if not url or not url.startswith(("http://", "https://")):
        raise BizError("地址需以 http:// 或 https:// 开头")
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with _ne_http.open(req, timeout=8) as r:
            r.read(2048); return {"ok": True, "status": r.status}
    except urllib.error.HTTPError as e:
        if e.code in (401, 403): raise BizError(f"连通但密钥被拒（HTTP {e.code}）")
        raise BizError(f"HTTP {e.code}")
    except Exception as e:
        raise BizError(f"连不上：{e}")
def test_connection(body):
    target = str(body.get("target") or "")
    if target == "ne":
        base = str(body.get("ne_base") or cfg_ne_base()).strip().rstrip("/")
        key = str(body.get("ne_api_key") or cfg_ne_key()).strip()
        if NE_MOCK: return {"ok": True, "mock": True}
        return _test_http(base + "/api/users/list?page=1&pageSize=1",
                          {"Authorization": "Bearer " + key} if key else {})
    if target == "public":
        base = str(body.get("public_base") or cfg_public_base()).strip().rstrip("/")
        if not base: raise BizError("请先填容器外网地址")
        try: return _test_http(base + "/health")
        except BizError: return _test_http(base + "/")
    raise BizError("未知测试目标")

# 可配置规则（后台设置页改，存 settings 表，立即生效）
CONFIG_DEFAULTS = {"registration_points": 0, "checkin_points": 10, "streak3_bonus": 10, "streak7_bonus": 20,
                   "wheel_max": 20, "scratch_max": 10, "quiz_points": 5}
def cfg_int(k):
    try:
        v = int(get_setting(k, str(CONFIG_DEFAULTS[k])))
        return max(10, v) if k in ("wheel_max", "scratch_max") else v
    except Exception: return CONFIG_DEFAULTS[k]
def cfg_tiers():
    try:
        d = json.loads(get_setting("redeem_tiers", ""))
        return {int(k): int(v) for k, v in d.items() if int(k) > 0 and int(v) > 0}
    except Exception:
        return dict(REDEEM_TIERS)
def public_config():
    with _db_lock:
        return _read_config()

def _read_config():
    return {"registration_points": cfg_int("registration_points"), "checkin_points": cfg_int("checkin_points"), "streak3_bonus": cfg_int("streak3_bonus"),
            "streak7_bonus": cfg_int("streak7_bonus"),
            "wheel_max": cfg_int("wheel_max"), "scratch_max": cfg_int("scratch_max"),
            "quiz_points": cfg_int("quiz_points"),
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
_ne_lock = threading.Lock()
NE_CACHE_SECONDS = 2

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

_ne_http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)

def ne_request(method, path, body=None, cookie=None, api_key=False, timeout=20, auth=None):
    if NE_MOCK:
        return mock_ne(method, path, body, cookie)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + cfg_ne_key()
    if cookie:
        headers["Cookie"] = cookie
    if auth:
        headers["Authorization"] = auth
    data = json.dumps(body).encode() if body is not None else None
    # 用户会话只交给用户中心。列表、管理和续期只走管理端。
    base = cfg_user_base() if path == "/api/user/info" and not api_key else cfg_ne_base()
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    with _ne_http.open(req, timeout=timeout) as r:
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
    if path.startswith("/api/stats"):
        return {"temp_user_list": [n for n, u in MOCK_USERS.items() if u.get("in_temporary_list")]}
    if path.startswith("/api/users/list"):
        data = {}
        search = parse_qs(urlparse(path).query).get("search", [""])[0]
        for n, u in MOCK_USERS.items():
            if (not search and u.get("in_temporary_list")) or search not in n:
                continue
            x = dict(u); x["expiry_date"] = _mock_expiry.get(n, u["expiry_date"]); data[n] = x
        return {"status": "success", "total": len(data), "data": data}
    if path == "/api/users/expiry":
        _mock_expiry[body["username"]] = body["expiry_date"]
        return {"status": "success"}
    if path.startswith("/api/users/batch_expiry"):
        for item in body["users"]:
            _mock_expiry[item["username"]] = item["expiry_date"]
        return {"status": "success", "count": len(body["users"])}
    raise urllib.error.HTTPError(path, 404, "not found", None, None)

def fetch_users(search=""):
    query = "&search=" + quote(search, safe="") if search else ""
    users, limit = {}, 200
    for page in range(1, 501):
        r = ne_request("GET", f"/api/users/list?page={page}&pageSize={limit}{query}", api_key=True)
        if not isinstance(r, dict) or r.get("status") in ("error", "failed") or r.get("success") is False:
            raise BizError("NE 未能返回用户列表")
        data = r.get("data")
        total = r.get("total")
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            total = data.get("total", total)
            data = data["list"]
        if isinstance(data, list):
            rows = {str(row["username"]): row for row in data if isinstance(row, dict) and row.get("username")}
        elif isinstance(data, dict):
            rows = {str(row.get("username") or k): row for k, row in data.items() if isinstance(row, dict)}
        else:
            raise BizError("NE 用户列表格式异常，已停止同步")
        if len(rows) != len(data):
            raise BizError("NE 用户记录不完整，已停止同步")
        previous = len(users)
        users.update(rows)
        if not rows or len(users) == previous:
            if total is not None and int(total) > len(users):
                raise BizError("NE 返回的用户分页不完整，请重试")
            return users
        if total is not None and len(users) >= int(total):
            return users
        if total is None and len(rows) < limit:
            return users
    raise BizError("NE 用户列表分页超出范围")

def lookup_user(username):
    # The normal NE directory excludes accounts on the temporary list.
    # A search can return partial matches, so always require the exact name.
    return fetch_users(username).get(username) or {}


def directory():
    users = fetch_users()
    warnings = []
    try:
        stats = ne_request("GET", "/api/stats?refresh=true", api_key=True, timeout=8)
        names = stats.get("temp_user_list")
        if not isinstance(names, list) or len(names) != int(stats.get("temp_users", len(names))):
            raise ValueError()
    except Exception:
        return users, "NE 临时名单无法读取，当前仅显示普通列表"
    for name in dict.fromkeys(n for n in names if isinstance(n, str) and n):
        if name in users:
            continue
        try:
            row = lookup_user(name)
        except Exception:
            row = None
        if row:
            users[name] = dict(row, in_temporary_list=True)
        else:
            warnings.append(name)
    if warnings or any(not isinstance(n, str) or not n for n in names):
        return users, "部分临时账号尚未同步，请重试"
    return users, ""


def ne_all_users(force=False, require_complete=False):
    started = time.monotonic()
    with _ne_lock:
        recent = _ne_cache["at"] and time.monotonic() - _ne_cache["at"] < NE_CACHE_SECONDS
        if _ne_cache["at"] < started and (force or not recent):
            users, warning = directory()
            _ne_cache.update(at=time.monotonic(), users=users, warning=warning)
        if require_complete and _ne_cache.get("warning"):
            raise BizError(_ne_cache["warning"])
        return _ne_cache["users"]


def user_record(username, force=False):
    # Interactive requests read one NE account, independently of the bulk refresh.
    if not force and time.monotonic() - _ne_cache["at"] < NE_CACHE_SECONDS:
        cached = _ne_cache["users"].get(username)
        if cached:
            return cached
    return lookup_user(username)

def is_load_balance(u):
    if not u:
        return False
    if u.get("load_balance") is True:
        return True
    fields = ("uid115","p115_uid","uid_115","drive_mode","line_mode","mode","line","template","route","group_mode")
    return any(str(u.get(k, "")).strip().lower() in {"load_balance","负载均衡","均衡负载"} for k in fields)

def eligible_user(u):
    return bool(u) and not is_load_balance(u)

def avatar_url(u):
    if not u: return ""
    for k in ("avatar","avatar_url","headimg","head_img","profile_image","photo","image_url"):
        v=u.get(k)
        if isinstance(v,str) and v.startswith(("http://","https://","/")): return v
    return ""
def eligible(username): return eligible_user(user_record(username, force=True))

class IdentityError(Exception):
    pass

def verify_ne_identity(cookie_header, auth=None):
    if not auth and not any(part.partition("=")[2].strip() for part in (cookie_header or "").split(";")):
        return None
    try:
        r = ne_request("GET", "/api/user/info", cookie=cookie_header, auth=auth, timeout=10)
    except urllib.error.HTTPError as exc:
        if exc.code in (401,403):
            raise IdentityError("NE 登录校验被拒绝，请确认用户中心地址和登录状态") from None
        raise ConnectionError("NE 用户中心响应异常") from None
    except Exception:
        raise ConnectionError("无法连接 NE 用户中心，请检查用户中心地址") from None
    u = r.get("user") if isinstance(r, dict) else None
    if not isinstance(u, dict) or not u.get("username") or r.get("loggedIn") is False:
        raise IdentityError("NE 未返回已登录用户")
    return u

# ---------------- 核心业务 ----------------
class BizError(Exception):
    pass

def require_eligible(username):
    if not eligible(username):
        raise BizError("当前账号不能参与积分活动")

def do_checkin(username, source="web", day=None):
    require_eligible(username)
    day = day or today()
    with _db_lock, db() as c:
        return checkin_tx(c, username, source, day)


def checkin_tx(c, username, source, day):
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
    return {"points": pts, "bonus": bonus, "streak": streak, "balance": bal}

def permanent_expiry(value):
    raw = str(value or "").strip().lower()
    return raw in ("never", "permanent", "unlimited", "长期有效") or any(
        term in raw for term in ("永不", "永久", "无限")) or raw.startswith("9999-")


def update_expiry(username, target, previous):
    item = {"username": username, "expiry_date": str(target)}
    # Match NE's own single-user editor. Older versions only offer batch expiry.
    paths = [("/api/users/expiry", item), ("/api/users/batch_expiry", {"users": [item]})]
    detail = []
    for path, body in paths:
        state = "日期未生效"
        try:
            result = ne_request("POST", path, body, api_key=True, timeout=8)
            if isinstance(result, dict) and (result.get("count") == 0 or result.get("status") in ("error", "fail")):
                state = "未更新用户"
        except urllib.error.HTTPError as exc:
            state = "HTTP " + str(exc.code)
        except Exception:
            state = "响应异常"
        detail.append(state)
        for delay in (0, .4, 1):
            if delay:
                time.sleep(delay)
            try:
                actual = lookup_user(username).get("expiry_date")
            except Exception:
                continue
            if parse_expiry(actual) == target:
                return
            if permanent_expiry(actual) or parse_expiry(actual) != previous:
                raise BizError("NE 账号日期已变更")
        if state not in ("HTTP 404", "HTTP 405", "未更新用户", "日期未生效"):
            break
    raise BizError("NE 续期未确认（" + " / ".join(detail) + "）")

def do_group_checkin(username, telegram_id, group_id=""):
    """由 NE 现有机器人调用的群签到。

    机器人已经完成 Telegram ID -> NE 用户的绑定和鉴权，这里只接收
    可信的用户名并复用网页签到的同一张 checkins 表，保证每日只能领一次。
    """
    result = do_checkin(username, "tg_group")
    total = int(result["points"]) + int(result.get("bonus") or 0)
    if result.get("streak") == 3 and result.get("bonus"):
        message = f"连续签到 3 天，签到成功，积分 +{total}（含连续奖励 +{result['bonus']}）"
    elif result.get("streak") == 7 and result.get("bonus"):
        message = f"连续签到 7 天，签到成功，积分 +{total}（含连续奖励 +{result['bonus']}）"
    else:
        message = f"签到成功，积分 +{total}"
    result.update({"username": username, "telegram_id": str(telegram_id), "group_id": str(group_id or ""),
                   "total_points": total, "message": message})
    return result

def do_private_checkin(username, telegram_id):
    """NE 私聊签到与群签到共用同一账本/连续天数，只标记不同来源。"""
    username, telegram_id = str(username or '').strip(), str(telegram_id or '').strip()
    if not username or not telegram_id:
        raise BizError("请先在 NE 绑定 Telegram 账号后再参加")
    result = do_checkin(username, "tg_private")
    total = int(result["points"]) + int(result.get("bonus") or 0)
    result.update({"username": username, "telegram_id": telegram_id, "total_points": total,
                   "message": f"签到成功，积分 +{total}" +
                   (f"（含连续奖励 +{result['bonus']}）" if result.get("bonus") else "")})
    return result

def _group_identity(username, telegram_id, group_id=""):
    username, telegram_id = str(username or '').strip(), str(telegram_id or '').strip()
    if not username or not telegram_id:
        raise BizError("请先在 NE 绑定 Telegram 账号后再参加")
    if not str(group_id or '').strip():
        raise BizError("缺少群组 ID")
    require_eligible(username)
    return username, telegram_id, str(group_id).strip()

def _packet_amount(remaining, count):
    """简单随机红包：保证最后一个领取者拿完剩余积分，避免超发。"""
    if count <= 1:
        return remaining
    # 每份至少 1 分，并限制在剩余平均值的 2 倍以内，体验更均衡
    max_take = max(1, min(remaining - (count - 1), (remaining // count) * 2 or 1))
    return random.randint(1, max_take)

def create_group_packet(username, telegram_id, group_id, total_points, count, note=""):
    username, telegram_id, group_id = _group_identity(username, telegram_id, group_id)
    try: total_points, count = int(total_points), int(count)
    except Exception: raise BizError("红包积分和个数必须是整数")
    if total_points < 1 or count < 1 or count > 200 or total_points < count:
        raise BizError("红包参数无效：总积分必须不小于红包个数")
    packet_id = secrets.token_urlsafe(10)
    with _db_lock, db() as c:
        # 发起者先扣除总积分；失败时整笔事务回滚
        bal = add_points(c, username, -total_points, "red_packet", f"群红包（{count}份）", packet_id)
        c.execute("INSERT INTO group_packets VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (packet_id, group_id, username, total_points, total_points, count, count,
                   str(note or "群红包")[:80], "open", ts(),
                   (now() + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
    return {"ok": True, "packet_id": packet_id, "group_id": group_id,
            "total_points": total_points, "count": count, "balance": bal,
            "message": f"红包已发出，共 {count} 份，总计 {total_points} 分"}

def claim_group_packet(packet_id, username, telegram_id, group_id):
    username, telegram_id, group_id = _group_identity(username, telegram_id, group_id)
    packet_id = str(packet_id or '').strip()
    if not packet_id: raise BizError("缺少红包 ID")
    with _db_lock, db() as c:
        p = c.execute("SELECT * FROM group_packets WHERE id=? AND group_id=?", (packet_id, group_id)).fetchone()
        if not p: raise BizError("红包不存在或不属于当前群")
        if p["status"] != "open" or p["remaining_count"] <= 0:
            raise BizError("红包已领完")
        if p["expires_at"] and p["expires_at"] < ts():
            c.execute("UPDATE group_packets SET status='expired' WHERE id=?", (packet_id,)); c.commit()
            raise BizError("红包已过期")
        if c.execute("SELECT 1 FROM packet_claims WHERE packet_id=? AND username=?", (packet_id, username)).fetchone():
            raise BizError("你已经领取过这个红包")
        pts = _packet_amount(p["remaining_points"], p["remaining_count"])
        # 余额在红包发起时已扣除，领取时只把红包额度转入领取者账本。
        bal = add_points(c, username, pts, "red_packet", f"领取群红包（{packet_id}）", packet_id)
        rem_pts, rem_count = p["remaining_points"] - pts, p["remaining_count"] - 1
        c.execute("INSERT INTO packet_claims VALUES(?,?,?,?,?)", (packet_id, username, telegram_id, pts, ts()))
        c.execute("UPDATE group_packets SET remaining_points=?,remaining_count=?,status=? WHERE id=?",
                  (rem_pts, rem_count, "open" if rem_count else "closed", packet_id))
        c.commit()
    return {"ok": True, "packet_id": packet_id, "points": pts, "balance": bal,
            "remaining_count": rem_count, "message": f"红包领取成功，积分 +{pts}"}

def create_group_quiz(username, telegram_id, group_id, question, answer, reward=None):
    username, telegram_id, group_id = _group_identity(username, telegram_id, group_id)
    question, answer = str(question or '').strip(), str(answer or '').strip()
    if not question or not answer: raise BizError("题目和答案不能为空")
    try: reward = cfg_int("quiz_points") if reward is None else int(reward)
    except Exception: raise BizError("奖励积分无效")
    if reward < 1 or reward > 10000: raise BizError("奖励积分范围无效")
    quiz_id = secrets.token_urlsafe(10)
    with _db_lock, db() as c:
        c.execute("INSERT INTO group_quizzes VALUES(?,?,?,?,?,?,?,?,?)",
                  (quiz_id, group_id, username, question, answer, reward, "open", ts(),
                   (now() + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
    return {"ok": True, "quiz_id": quiz_id, "group_id": group_id, "reward": reward,
            "message": f"猜谜已发出，答对奖励 {reward} 分"}

def answer_group_quiz(quiz_id, username, telegram_id, group_id, answer):
    username, telegram_id, group_id = _group_identity(username, telegram_id, group_id)
    with _db_lock, db() as c:
        q = c.execute("SELECT * FROM group_quizzes WHERE id=? AND group_id=?", (str(quiz_id or ''), group_id)).fetchone()
        if not q: raise BizError("题目不存在或不属于当前群")
        if q["status"] != "open" or (q["expires_at"] and q["expires_at"] < ts()):
            c.execute("UPDATE group_quizzes SET status='expired' WHERE id=?", (q["id"],)); c.commit()
            raise BizError("题目已结束")
        if c.execute("SELECT 1 FROM quiz_answers WHERE quiz_id=? AND username=?", (q["id"], username)).fetchone():
            raise BizError("你已经回答过这道题")
        correct = str(answer or '').strip().casefold() == str(q["answer"]).strip().casefold()
        pts = q["reward"] if correct else 0
        bal = add_points(c, username, pts, "quiz", "群猜谜答对" if correct else "群猜谜答错", q["id"]) if pts else ensure_user(c, username)["points"]
        c.execute("INSERT INTO quiz_answers VALUES(?,?,?,?,?,?)", (q["id"], username, telegram_id, 1 if correct else 0, pts, ts()))
        c.commit()
    return {"ok": True, "quiz_id": q["id"], "correct": correct, "points": pts, "balance": bal,
            "message": f"回答正确，积分 +{pts}" if correct else "回答错误，本题未获得积分"}
def parse_expiry(s):
    if not s or "永不" in str(s):
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None

_redeem_lock = threading.Lock()
_redeeming = set()

def do_redeem(username, cost):
    with _redeem_lock:
        if username in _redeeming:
            raise BizError("兑换正在处理中")
        _redeeming.add(username)
    try:
        return _redeem(username, cost)
    finally:
        with _redeem_lock:
            _redeeming.discard(username)

def _redeem(username, cost):
    tiers = cfg_tiers()
    if cost not in tiers:
        raise BizError("兑换档位不存在")
    days = tiers[cost]
    ne_user = user_record(username, force=True)
    if not eligible_user(ne_user): raise BizError("当前账号不能兑换")
    old_raw = ne_user.get("expiry_date")
    if permanent_expiry(old_raw):
        with db() as c:
            balance = ensure_user(c, username)["points"]
        return {"permanent": True, "days": 0, "old_expiry": old_raw, "new_expiry": old_raw, "balance": balance}
    old = parse_expiry(old_raw)
    if not old: raise BizError("NE 未提供明确到期日，本次不扣积分")
    base = max(old, today())   # 已过期从今天算
    new = base + timedelta(days=days)              # 叠加：3号兑7天 -> 10号
    # 积分存容器：先扣分，NE 延到期失败自动退回
    with _db_lock, db() as c:
        u = ensure_user(c, username)
        if u["points"] < cost: raise BizError(f"积分不足，还差 {cost-u['points']} 分")
        bal = add_points(c, username, -cost, "redeem", f"兑换 {days} 天", "")
        c.commit()
    try:
        update_expiry(username, new, old)
    except Exception as e:
        message = str(e) if isinstance(e, BizError) else "NE 延到期失败"
        with _db_lock, db() as c:
            add_points(c, username, cost, "redeem_refund", "兑换失败退回", "")
        raise BizError(message + "，积分已退回") from None
    finally:
        with _ne_lock:
            _ne_cache["at"] = 0
    with _db_lock, db() as c:
        ensure_user(c, username)
        c.execute("INSERT INTO redemptions(username,points_cost,days,old_expiry,new_expiry,status,created_at) VALUES(?,?,?,?,?,'ok',?)",
                  (username, cost, days, str(old_raw), str(new), ts()))
        c.commit()
    return {"days": days, "old_expiry": str(old_raw), "new_expiry": str(new), "balance": bal}

QUIZ = [("一只船在海上漂流，船长和老虎同行","少年派的奇幻漂流",["少年派的奇幻漂流","泰坦尼克号","荒岛余生","加勒比海盗"]),
("梦境里盗取秘密，陀螺分不清现实","盗梦空间",["星际穿越","盗梦空间","黑客帝国","源代码"]),
("爱弹吉他的男孩误入亡灵世界寻找家人","寻梦环游记",["寻梦环游记","飞屋环游记","玩具总动员","怪兽电力公司"]),
("机器人清扫地球并爱上探测机器人","机器人总动员",["机器人总动员","超能陆战队","疯狂动物城","头脑特工队"]),
("魔法学校、伤疤男孩与黑魔王","哈利波特",["指环王","纳尼亚传奇","哈利波特","霍比特人"]),
("外星人骑自行车飞过月亮","E.T.",["E.T.","阿凡达","侏罗纪公园","星球大战"]),
("黑帮家族的教父与权力传承","教父",["美国往事","教父","疤面煞星","好家伙"]),
("钢琴家在船上出生从未下船","海上钢琴师",["海上钢琴师","爆裂鼓手","放牛班的春天","音乐之声"]),
("警官与卧底互相潜伏多年","无间道",["无间道","窃听风云","寒战","使徒行者"]),
("小女孩误入神灵浴场工作","千与千寻",["龙猫","千与千寻","哈尔的移动城堡","天空之城"])]
def quiz_question(username):
    require_eligible(username)
    i = random.randrange(len(QUIZ)); q = QUIZ[i]
    opts = q[2][:]
    # 固定种子洗牌保证同一题选项稳定
    random.Random(i * 7 + 1).shuffle(opts)
    tok = hmac.new(cfg_admin_secret().encode(), f"{username}:{today()}:{i}".encode(), hashlib.sha256).hexdigest()[:16]
    return {"id": i, "question": q[0], "options": opts, "token": tok}
def draw_prize(maximum):
    if secrets.randbelow(5) == 0:
        return 5 + secrets.randbelow(5)
    return 10 + secrets.randbelow(maximum - 9)


def do_game(username, kind, answer=None, qid=None, token=None):
    require_eligible(username)
    if kind not in ("wheel", "scratch", "quiz"): raise BizError("游戏不存在")
    if kind in ("wheel", "scratch"):
        pts = draw_prize(cfg_int(kind + "_max"))
        note = "幸运转盘" if kind == "wheel" else "刮刮乐"
    else:
        try: i = int(qid)
        except Exception: raise BizError("题目无效")
        if not (0 <= i < len(QUIZ)): raise BizError("题目无效")
        exp = hmac.new(cfg_admin_secret().encode(), f"{username}:{today()}:{i}".encode(), hashlib.sha256).hexdigest()[:16]
        if not token or not hmac.compare_digest(str(token), exp): raise BizError("题目已过期，请重新开始")
        ok_ans = answer == QUIZ[i][1]
        pts, note = (cfg_int("quiz_points") if ok_ans else 0), ("猜电影答对" if ok_ans else "猜电影答错")
    with _db_lock, db() as c:
        ensure_user(c, username)
        if c.execute("SELECT 1 FROM game_plays WHERE username=? AND day=?", (username, str(today()))).fetchone():
            raise BizError("今日小游戏已玩")
        c.execute("INSERT INTO game_plays VALUES(?,?,?,?,?)", (username, str(today()), kind, pts, ts()))
        bal = add_points(c, username, pts, "game", note, kind) if pts else ensure_user(c, username)["points"]
        if not pts:
            c.execute("INSERT INTO ledger(username,delta,balance_after,reason,note,ref_id,created_at) VALUES(?,0,?,'game',?,?,?)",
                      (username, bal, note, kind, ts()))
        c.commit()
    return {"kind": kind, "points": pts, "balance": bal, "note": note}

def batch_grant(amount, note, usernames=None, request=None):
    """节日批量发放：默认全部可签到用户（按 NE 分组/线路判定）。"""
    if not 0 < amount <= 100000:
        raise BizError("每人发放积分必须在 1–100000 之间")
    if usernames is None:
        usernames = [n for n, u in ne_all_users(force=True, require_complete=True).items() if eligible_user(u)]
    with _db_lock, db() as c:
        if request and not c.execute("INSERT OR IGNORE INTO grants VALUES(?)", (request,)).rowcount:
            raise BizError("该批积分已经发放，请查看流水")
        for n in dict.fromkeys(usernames):
            add_points(c, n, amount, "festival", note or "节日发放", "")
        c.commit()
    return len(usernames), amount * len(usernames)

def adjust_points(username, delta, note, request=None, expected=None):
    if type(delta) is not int or not delta:
        raise BizError("调整值必须是非零整数")
    if not user_record(username, force=True):
        raise BizError("NE 账号不存在，请刷新用户列表")
    with _db_lock, db() as c:
        if request and not c.execute("INSERT OR IGNORE INTO grants VALUES(?)", (request,)).rowcount:
            raise BizError("该笔调整已完成，请查看流水")
        current = ensure_user(c, username)["points"]
        if expected is not None and current != expected:
            raise BizError("余额已变化，请刷新后重新调整")
        if current + delta < 0:
            raise BizError("积分不足")
        bal = add_points(c, username, delta, "admin", note or "管理员调整", "")
        c.commit()
    return bal

def record_registrations(c, users, amount):
    for name, user in users.items():
        uid = str(user.get("emby_id") or "").strip().lower()
        key = "id:" + uid if uid else "name:" + name
        if uid and c.execute("SELECT 1 FROM registrations WHERE account=?", ("name:"+name,)).fetchone():
            c.execute("INSERT OR IGNORE INTO registrations VALUES(?,?,0)", (key, name))
            continue
        if not uid and c.execute("SELECT 1 FROM registrations WHERE username=?", (name,)).fetchone():
            continue
        gift = amount if eligible_user(user) else 0
        if c.execute("INSERT OR IGNORE INTO registrations VALUES(?,?,?)", (key, name, gift)).rowcount and gift:
            add_points(c, name, gift, "registration", "注册赠送", key)


_registration_lock = threading.Lock()


def sync_registration(pending=None):
    # Close the previous rule period against a complete NE directory before changing it.
    with _registration_lock:
        amount = cfg_int("registration_points")
        if not amount and pending is None:
            return
        users = ne_all_users(force=True, require_complete=True)
        if not users:
            raise BizError("NE 用户列表为空，未启用注册赠分")
        with _db_lock, db() as c:
            ready = c.execute("SELECT 1 FROM registrations LIMIT 1").fetchone()
            record_registrations(c, users, amount if ready else 0)
            if pending is not None:
                c.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", pending.items())


def registration_worker():
    while True:
        try:
            sync_registration()
        except Exception as exc:
            print("Registration sync:", type(exc).__name__, flush=True)
        time.sleep(10)


def user_overview(username, identity=None):
    ne_u = user_record(username)
    blocked = is_load_balance(identity) or is_load_balance(ne_u)
    config = public_config()
    with db() as c:
        u = ensure_user(c, username); c.commit()
        week = []
        monday = today() - timedelta(days=today().weekday())
        done = {r["day"] for r in c.execute("SELECT day FROM checkins WHERE username=? AND day>=?", (username, str(monday)))}
        for i in range(7):
            d = monday + timedelta(days=i)
            week.append({"day": str(d), "weekday": i + 1, "checked": str(d) in done, "is_today": d == today()})
        gained = c.execute("SELECT COALESCE(SUM(delta),0) FROM ledger WHERE username=? AND delta>0 AND reason!='redeem_refund'", (username,)).fetchone()[0]
        played = bool(c.execute("SELECT 1 FROM game_plays WHERE username=? AND day=?", (username, str(today()))).fetchone())
        ledger = [dict(r) for r in c.execute(
            "SELECT delta,balance_after,reason,note,created_at FROM ledger WHERE username=? ORDER BY id DESC LIMIT 10", (username,))]
    return {"username": username, "permanent": permanent_expiry(ne_u.get("expiry_date")), "eligible": bool(ne_u) and not blocked, "load_balance": blocked,
            "template": (identity or {}).get("template") or ne_u.get("template"), "avatar": avatar_url(ne_u), "expiry_date": ne_u.get("expiry_date"),
            "points": u["points"], "gained": gained, "streak": u["streak"],
            "checked_today": u["last_checkin"] == str(today()), "week": week, "game_played_today": played,
            "config": config, "tiers": config["tiers"],
            "ledger": ledger}

BACKUP_TABLES = ["users","ledger","checkins","redemptions","game_plays","campaigns","awards","grants","registrations"]
BACKUP_SECRET_KEYS = telegram_out.KEYS | {"tg_status","cfg_ne_api_key","cfg_admin_pass_hash","cfg_admin_secret","cfg_ne_base","cfg_user_base","cfg_public_base","cfg_admin_user"}
def export_backup():
    with db() as c:
        data = {t: [dict(r) for r in c.execute(f"SELECT * FROM {t}")] for t in BACKUP_TABLES}
        data["settings"] = [dict(r) for r in c.execute("SELECT * FROM settings") if r["key"] not in BACKUP_SECRET_KEYS]
    return {"app":"nextdock","version":1,"exported_at":ts(),"data":data}
def import_backup(payload):
    if not isinstance(payload, dict) or payload.get("app") != "nextdock" or not isinstance(payload.get("data"), dict):
        raise BizError("备份文件格式不对")
    data = payload["data"]
    counts = {}
    with _db_lock, db() as c:
        try:
            for t in BACKUP_TABLES + ["settings"]:
                rows = data.get(t) or []
                if not isinstance(rows, list): raise BizError(f"备份 {t} 格式不对")
                cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")]
                if t == "settings":
                    rows = [r for r in rows if r.get("key") not in BACKUP_SECRET_KEYS]
                    # 保留现有密钥/管理员配置，只恢复规则类设置
                    c.execute("DELETE FROM settings WHERE key NOT IN (%s)" % ",".join("?"*len(BACKUP_SECRET_KEYS)), tuple(BACKUP_SECRET_KEYS))
                else:
                    c.execute(f"DELETE FROM {t}")
                for r in rows:
                    if not isinstance(r, dict): raise BizError(f"备份 {t} 行格式不对")
                    use = [k for k in cols if k in r]
                    if not use: continue
                    c.execute(f"INSERT OR REPLACE INTO {t}({','.join(use)}) VALUES({','.join('?'*len(use))})",
                              [r[k] for k in use])
                counts[t] = len(rows)
            c.commit()
        except BizError:
            c.rollback(); raise
        except Exception as e:
            c.rollback(); raise BizError(f"导入失败，已回滚：{e}")
    _ne_cache["at"] = 0
    return counts

# ---------------- HTTP 服务 ----------------
_rate = {}
def rate_ok(key, limit=60):
    t = time.time()
    hits = [x for x in _rate.get(key, []) if t - x < 60]
    hits.append(t); _rate[key] = hits
    return len(hits) <= limit

def admin_token():
    exp = str(int(time.time()) + 7 * 86400)
    sig = hmac.new(cfg_admin_secret().encode(), exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"
def admin_ok(cookie_header):
    try:
        tok = SimpleCookie(cookie_header or "")["points_admin"].value
        exp, sig = tok.split(".")
        return int(exp) > time.time() and hmac.compare_digest(
            sig, hmac.new(cfg_admin_secret().encode(), exp.encode(), hashlib.sha256).hexdigest())
    except Exception:
        return False

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "private, no-store")
        if not self.path.startswith("/admin/"):
            self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin", "*"))
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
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
        # 容器挂在 example.com 同域名下，浏览器自动带 NE 会话 cookie
        cookie = self.headers.get("Cookie", "")
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and "emby_token" not in cookie:
            cookie = (cookie + "; " if cookie else "") + "emby_token=" + auth[7:]
        if NE_MOCK and self.headers.get("X-Mock-User"):
            cookie = "mock=" + self.headers["X-Mock-User"]
        return verify_ne_identity(cookie, self.headers.get("Authorization"))

    def bot_authorized(self):
        """只允许 NE 现有机器人调用群签到，避免开放接口被伪造。"""
        expected = cfg_bot_key()
        if not expected:
            return False
        supplied = self.headers.get("X-NE-Bot-Key", "").strip()
        auth = self.headers.get("Authorization", "")
        if not supplied and auth.startswith("Bearer "):
            supplied = auth[7:].strip()
        return bool(supplied) and hmac.compare_digest(supplied, expected)

    def do_OPTIONS(self):
        if self.path.startswith("/admin/"):
            return self.send_json({"error":"管理接口仅支持同源请求"},403)
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin", "*"))
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
    def do_GET(self):
        p = urlparse(self.path); q = parse_qs(p.query)
        try:
            if p.path == "/health":
                return self.send_json({"ok": True, "service": "nextdock-points", "sync_version": 9})
            if p.path in ("/", "/admin"):
                body = ADMIN_HTML.encode()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers(); return self.wfile.write(body)
            if p.path == "/admin/api/config/status":
                return self.send_json(masked_config())
            if p.path == "/points/game/question":
                u = self.identity()
                if not u: return self.send_json({"error": "未登录"}, 401)
                if is_load_balance(u): raise BizError("负载均衡账号仅可查看积分")
                return self.send_json(quiz_question(u["username"]))
            if p.path == "/points/me":
                u = self.identity()
                if not u: return self.send_json({"error": "未登录"}, 401)
                return self.send_json(user_overview(u["username"], u))
            if p.path.startswith("/admin/api/"):
                if not admin_ok(self.headers.get("Cookie", "")):
                    return self.send_json({"error": "未登录"}, 401)
                return self.admin_get(p.path, q)
            return self.send_json({"error": "not found"}, 404)
        except IdentityError as e:
            return self.send_json({"error": str(e)}, 401)
        except ConnectionError as e:
            return self.send_json({"error": str(e)}, 502)
        except BizError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        p = urlparse(self.path)
        if not rate_ok(self.client_address[0]):
            return self.send_json({"error": "请求太频繁"}, 429)
        if p.path.startswith("/admin/") and (self.headers.get_content_type() != "application/json"
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            return self.send_json({"error":"请在管理后台提交"},403)
        body = self.read_json()
        try:
            if p.path == "/admin/api/setup":
                if admin_configured(): return self.send_json({"error": "已配置，请登录后修改"}, 400)
                if not body.get("admin_password"): return self.send_json({"error": "请设置管理员密码"}, 400)
                save_web_config(body, first=True)
                return self.send_json({"ok": True, **masked_config()}, headers={
                    "Set-Cookie": f"points_admin={admin_token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"})
            if p.path == "/admin/api/login":
                if check_admin_pw(str(body.get("username", "")), str(body.get("password", ""))):
                    return self.send_json({"ok": True}, headers={
                        "Set-Cookie": f"points_admin={admin_token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"})
                return self.send_json({"error": "账号或密码错误"}, 401)
            if p.path == "/points/group/checkin":
                if not self.bot_authorized():
                    return self.send_json({"error": "机器人未授权"}, 401)
                username = str(body.get("username") or "").strip()
                telegram_id = str(body.get("telegram_id") or body.get("from_id") or "").strip()
                group_id = str(body.get("group_id") or body.get("chat_id") or "").strip()
                if not username or not telegram_id:
                    return self.send_json({"error": "缺少绑定用户或 Telegram ID"}, 400)
                return self.send_json(do_group_checkin(username, telegram_id, group_id))
            if p.path == "/points/private/checkin":
                if not self.bot_authorized():
                    return self.send_json({"error": "机器人未授权"}, 401)
                return self.send_json(do_private_checkin(body.get("username"),
                                                        body.get("telegram_id") or body.get("from_id")))
            if p.path.startswith("/points/group/"):
                if not self.bot_authorized():
                    return self.send_json({"error": "机器人未授权"}, 401)
                username = body.get("username")
                telegram_id = body.get("telegram_id") or body.get("from_id")
                group_id = body.get("group_id") or body.get("chat_id")
                if p.path in ("/points/group/packet/create", "/points/group/red-packet/create"):
                    return self.send_json(create_group_packet(username, telegram_id, group_id,
                                                              body.get("total_points", body.get("amount")),
                                                              body.get("count", body.get("packet_count")), body.get("note")))
                if p.path in ("/points/group/packet/claim", "/points/group/red-packet/claim"):
                    return self.send_json(claim_group_packet(body.get("packet_id") or body.get("id"), username, telegram_id, group_id))
                if p.path in ("/points/group/quiz/create", "/points/group/poll/create"):
                    return self.send_json(create_group_quiz(username, telegram_id, group_id,
                                                            body.get("question"), body.get("answer"), body.get("reward")))
                if p.path in ("/points/group/quiz/answer", "/points/group/poll/answer"):
                    return self.send_json(answer_group_quiz(body.get("quiz_id") or body.get("id"), username,
                                                            telegram_id, group_id, body.get("answer")))
            if p.path.startswith("/points/"):
                u = self.identity()
                if not u: return self.send_json({"error": "未登录"}, 401)
                if is_load_balance(u): raise BizError("负载均衡账号仅可查看积分")
                name = u["username"]
                if p.path == "/points/checkin":
                    return self.send_json(do_checkin(name, "web"))
                if p.path == "/points/game":
                    return self.send_json(do_game(name, body.get("kind",""), body.get("answer"), body.get("id"), body.get("token")))
                if p.path == "/points/redeem":
                    return self.send_json(do_redeem(name, int(body.get("cost", 0))))
            if p.path.startswith("/admin/api/"):
                if not admin_ok(self.headers.get("Cookie", "")):
                    return self.send_json({"error": "未登录"}, 401)
                return self.admin_post(p.path, body)
            return self.send_json({"error": "not found"}, 404)
        except IdentityError as e:
            return self.send_json({"error": str(e)}, 401)
        except ConnectionError as e:
            return self.send_json({"error": str(e)}, 502)
        except BizError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)

    # ---- 管理后台 API ----
    def admin_get(self, path, q):
        if path == "/admin/api/telegram":
            return self.send_json(telegram_out.public(sys.modules[__name__]))
        if path == "/admin/api/config":
            return self.send_json(masked_config())
        if path == "/admin/api/overview":
            ne = ne_all_users(force=True)
            elig = [n for n, u in ne.items() if eligible_user(u)]
            with db() as c:
                pool = c.execute("SELECT COALESCE(SUM(points),0) s FROM users").fetchone()["s"]
                today_n = c.execute("SELECT COUNT(*) n FROM checkins WHERE day=?", (str(today()),)).fetchone()["n"]
                week = []
                for i in range(6, -1, -1):
                    d = today() - timedelta(days=i)
                    week.append({"day": str(d), "n": c.execute("SELECT COUNT(*) n FROM checkins WHERE day=?", (str(d),)).fetchone()["n"]})
                red_today = c.execute("SELECT COUNT(*) n,COALESCE(SUM(points_cost),0) s FROM redemptions WHERE date(created_at)=?", (str(today()),)).fetchone()
                red_total = c.execute("SELECT COUNT(*) n,COALESCE(SUM(points_cost),0) s,COALESCE(SUM(days),0) d FROM redemptions").fetchone()
            groups = {}; group_details = {}
            for u in ne.values():
                g = str(u.get("template") or "N/A")  # NE 真实分组名，原样显示
                groups[g] = groups.get(g, 0) + 1
                d = group_details.setdefault(g, {"name": g, "total": 0, "eligible": 0, "load_balance": 0})
                d["total"] += 1
                d["eligible" if eligible_user(u) else "load_balance"] += 1
            return self.send_json({"total_users": len(ne), "eligible": len(elig), "groups": groups,
                "group_details": sorted(group_details.values(), key=lambda x: -x["total"]),
                "points_pool": pool, "today_checkin": today_n, "week": week,
                "today_redeem_count": red_today["n"], "today_redeem_points": red_today["s"],
                "total_redeem_count": red_total["n"], "total_redeem_points": red_total["s"],
                "total_redeem_days": red_total["d"], "load_balance": len(ne)-len(elig),
                "config": public_config()})
        if path == "/admin/api/users":
            ne = ne_all_users(force=True)
            search = (q.get("search") or [""])[0].lower()
            with db() as c:
                rows = {r["username"]: dict(r) for r in c.execute("SELECT * FROM users")}
                agg = {r["username"]: dict(r) for r in c.execute(
                    "SELECT username,SUM(CASE WHEN delta>0 AND reason!='redeem_refund' THEN delta ELSE 0 END) gained,"
                    "SUM(CASE WHEN reason IN ('redeem','redeem_refund') THEN -delta ELSE 0 END) redeemed FROM ledger GROUP BY username")}
            out = []
            for name, u in ne.items():
                if search and search not in name.lower():
                    continue
                r = rows.get(name, {})
                out.append({"username": name, "temporary": bool(u.get("in_temporary_list")), "template": u.get("template"), "expiry_date": u.get("expiry_date"),
                    "eligible": eligible_user(u), "avatar": avatar_url(u), "load_balance": is_load_balance(u), "points": r.get("points", 0), "streak": r.get("streak", 0),
                    "last_checkin": r.get("last_checkin"),
                    "gained": (agg.get(name) or {}).get("gained") or 0,
                    "redeemed": (agg.get(name) or {}).get("redeemed") or 0})
            out.sort(key=lambda x: -x["points"])
            return self.send_json({"users": out, "synced_at": ts(), "warning": _ne_cache.get("warning", "")})
        if path == "/admin/api/ledger":
            name = (q.get("username") or [""])[0]
            with db() as c:
                if name:
                    rows = c.execute("SELECT * FROM ledger WHERE username=? ORDER BY id DESC LIMIT 200", (name,))
                else:
                    rows = c.execute("SELECT * FROM ledger ORDER BY id DESC LIMIT 200")
                return self.send_json({"ledger": [dict(r) for r in rows]})
        if path == "/admin/api/redemptions":
            with db() as c:
                return self.send_json({"redemptions": [dict(r) for r in c.execute("SELECT * FROM redemptions ORDER BY id DESC LIMIT 100")]})
        if path == "/admin/api/backup.json":
            body = json.dumps(export_backup(), ensure_ascii=False, indent=1).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f"attachment; filename=nextdock-backup-{today()}.json")
            self.end_headers(); return self.wfile.write(body)
        if path == "/admin/api/export.csv":
            buf = io.StringIO(); w = csv.writer(buf)
            w.writerow(["username", "template", "points", "streak", "last_checkin", "expiry_date"])
            ne = ne_all_users(force=True)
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
        if path == "/admin/api/telegram":
            return self.send_json(telegram_out.configure(sys.modules[__name__], body))
        if path == "/admin/api/backup/import":
            payload = body.get("backup") if isinstance(body, dict) and "backup" in body else body
            return self.send_json({"ok": True, "counts": import_backup(payload)})
        if path == "/admin/api/config/test":
            return self.send_json(test_connection(body))
        if path == "/admin/api/config":
            save_web_config(body)
            return self.send_json({"ok": True, **masked_config()})
        if path == "/admin/api/adjust":
            request = body.get("request")
            if not re.fullmatch("[0-9a-f]{32}", str(request)) or type(body.get("expected")) is not int:
                raise BizError("请刷新用户列表再调整")
            bal = adjust_points(body["username"], body["delta"], body.get("note", ""), request, body["expected"])
            return self.send_json({"ok": True, "balance": bal})
        if path == "/admin/api/batch-grant":
            amount, note = body["amount"], body.get("note", "")
            if type(amount) is not int:
                raise BizError("每人发放积分必须为整数")
            names = [n for n, u in ne_all_users(force=True, require_complete=True).items() if eligible_user(u)]
            if not 0 < amount <= 100000:
                raise BizError("每人发放积分必须在 1–100000 之间")
            scope = hashlib.sha256(json.dumps([sorted(names), amount, note]).encode()).hexdigest()
            if body.get("scope", scope) != scope:
                raise BizError("NE 用户范围已变化，请重新确认发放")
            if body.get("preview"):
                return self.send_json({"preview": True, "request": secrets.token_hex(16), "scope": scope, "count": len(names), "total": amount * len(names)})
            request = body.get("request")
            if not re.fullmatch("[0-9a-f]{32}", str(request)) or not body.get("scope"):
                raise BizError("请刷新后重新预览发放范围")
            n, total = batch_grant(amount, note, names, request)
            return self.send_json({"ok": True, "count": n, "total": total})
        if path == "/admin/api/settings":
            pending = {}
            for k in CONFIG_DEFAULTS:
                if k in body:
                    if type(body[k]) is not int:
                        raise BizError("规则积分必须是整数")
                    try: v = int(body[k])
                    except Exception: raise BizError("规则积分必须是整数")
                    if v < 0 or v > 100000: raise BizError("规则积分需在 0–100000 之间")
                    if k in ("wheel_max","scratch_max") and v < 10:
                        raise BizError("转盘和刮刮乐最高积分至少为 10")
                    pending[k] = str(v)
            if "redeem_tiers" in body:
                tiers = {}
                for t in body["redeem_tiers"]:
                    try: cost, days = int(t["cost"]), int(t["days"])
                    except Exception: raise BizError("兑换档位必须是整数")
                    if cost <= 0 or days <= 0: raise BizError("档位积分和天数必须大于0")
                    if str(cost) in tiers: raise BizError("兑换档位积分不能重复")
                    tiers[str(cost)] = days
                if not tiers: raise BizError("至少保留一个兑换档位")
                pending["redeem_tiers"] = json.dumps(tiers)
            if "registration_points" in pending and int(pending["registration_points"]) != cfg_int("registration_points"):
                sync_registration(pending)
            else:
                with _db_lock, db() as c:
                    c.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", pending.items())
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
    threading.Thread(target=telegram_out.watch, args=(sys.modules[__name__],), daemon=True).start()
    threading.Thread(target=registration_worker, daemon=True).start()
    print(f"nextdock 积分容器启动 :{PORT} mock={NE_MOCK}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
