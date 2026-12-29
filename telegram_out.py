"""Telegram outbound only. No update polling, no webhook configuration."""
import base64
import http.client
import json
import os
import re
import socket
import ssl
from urllib.parse import urlsplit, unquote

HOST = "api.telegram.org"
KEYS = {"tg_token", "tg_proxy", "tg_group", "tg_person", "tg_login", "tg_enabled", "tg_bot"}


def settings(a):
    with a.db() as c:
        values = {k: v for k, v in c.execute("SELECT key,value FROM settings WHERE key LIKE 'tg_%'")}
    values.setdefault("tg_group", os.getenv("NE_GROUP_ID", ""))
    return values


def public(a):
    s = settings(a)
    return dict(status=s.get("tg_status",""),group=s["tg_group"], person=s.get("tg_person", ""), login=s.get("tg_login", ""),
                has_token=bool(s.get("tg_token")), has_proxy=bool(s.get("tg_proxy")),
                enabled=s.get("tg_enabled") == "1", bot=s.get("tg_bot", ""))


def proxy_parts(value):
    u = urlsplit(value)
    if (u.scheme not in ("http", "socks5", "socks5h") or not u.hostname or not u.port
            or u.path not in ("", "/") or u.query or u.fragment):
        raise ValueError
    return u


def configure(a, body):
    old = settings(a)
    body = {"group": old.get("tg_group", ""), **body}
    s = {}
    for k in ("group", "person", "login", "token", "proxy"):
        value = str(body.get(k, "")).strip()
        if k in ("token", "proxy") and not value and not body.get("clear_"+k):
            value = old.get("tg_"+k, "")
        s["tg_"+k] = value
    if s["tg_group"] and not re.fullmatch(r"-[1-9]\d{1,15}", s["tg_group"]):
        raise a.BizError("群 ID 需要负整数")
    if s["tg_person"] and not re.fullmatch(r"[1-9]\d{0,15}", s["tg_person"]):
        raise a.BizError("个人 ID 需要正整数")
    if s["tg_login"]:
        try:
            u = urlsplit(s["tg_login"])
            if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
                raise ValueError
        except ValueError:
            raise a.BizError("登录地址需要 HTTPS 且不能包含凭据或参数")
    if s["tg_proxy"]:
        try:
            proxy_parts(s["tg_proxy"])
        except ValueError:
            raise a.BizError("请填写 HTTP 或 SOCKS5 代理地址和端口")
    if s["tg_token"] and not re.fullmatch(r"\d{5,20}:[A-Za-z0-9_-]{25,100}", s["tg_token"]):
        raise a.BizError("Bot Token 格式错误")
    s["tg_enabled"] = "1" if body.get("enabled") is True else "0"
    if s["tg_enabled"] == "1" or body.get("test"):
        if not s["tg_token"]:
            raise a.BizError("请先填写原 Bot Token")
        try:
            bot = call(s, "getMe", {})
            if not bot.get("is_bot") or not bot.get("username"):
                raise ValueError
        except Exception:
            raise a.BizError("Telegram 验证失败，请检查 Token、代理和网络") from None
        s["tg_bot"] = bot["username"]
        if body.get("test"):
            return {"ok": True, "bot": s["tg_bot"]}
        if body.get("verified") != s["tg_bot"]:
            raise a.BizError("请先测试并确认原机器人名称")
    with a._db_lock, a.db() as c:
        c.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", s.items())
        if "tg_bot" not in s:
            c.execute("DELETE FROM settings WHERE key='tg_bot'")
    return public(a)


def receive(sock, size):
    result = bytearray()
    while len(result) < size:
        chunk = sock.recv(size-len(result))
        if not chunk:
            raise ConnectionError
        result.extend(chunk)
    return bytes(result)


def socks_connect(sock, u):
    username, password = [unquote(x or "").encode() for x in (u.username, u.password)]
    method = 2 if username else 0
    sock.sendall(bytes([5, 1, method]))
    if receive(sock, 2) != bytes([5, method]):
        raise ConnectionError
    if username:
        sock.sendall(bytes([1, len(username)]) + username + bytes([len(password)]) + password)
        if receive(sock, 2) != bytes([1, 0]):
            raise ConnectionError
    sock.sendall(bytes([5, 1, 0, 3, len(HOST)]) + HOST.encode() + (443).to_bytes(2, "big"))
    header = receive(sock, 4)
    if header[:3] != bytes([5, 0, 0]):
        raise ConnectionError
    n = receive(sock, 1)[0] if header[3] == 3 else {1:4, 4:16}[header[3]]
    receive(sock, n+2)


def call(config, method, payload):
    if method not in ("getMe", "sendMessage"):
        raise ValueError
    conn = http.client.HTTPSConnection(HOST, timeout=9)
    try:
        if config.get("tg_proxy"):
            u = proxy_parts(config["tg_proxy"])
            if u.scheme == "http":
                headers = {}
                if u.username:
                    credentials = unquote(u.username)+":"+unquote(u.password or "")
                    headers["Proxy-Authorization"] = "Basic "+base64.b64encode(credentials.encode()).decode()
                conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=9)
                conn.set_tunnel(HOST, 443, headers)
            else:
                sock = socket.create_connection((u.hostname, u.port), timeout=9)
                try:
                    socks_connect(sock, u)
                    conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=HOST)
                except Exception:
                    sock.close()
                    raise
        conn.request("POST", "/bot"+config["tg_token"]+"/"+method, json.dumps(payload).encode(),
                     {"Content-Type":"application/json", "Host":HOST})
        response = conn.getresponse()
        if response.status != 200:
            raise ConnectionError
        data = json.loads(response.read(100000))
        if not data.get("ok"):
            raise ConnectionError
        return data["result"]
    finally:
        conn.close()


def info_card(a, cfg, name, user):
    with a.db() as c:
        row = c.execute("SELECT points FROM users WHERE username=?", (name,)).fetchone()
    expiry = user.get("expiry_date")
    if a.permanent_expiry(expiry):
        expiry = "永不过期"
    state = user.get("status")
    if user.get("disabled") is True or user.get("is_disabled") is True:
        state = "已禁用"
    elif state in ("active", "normal", "enabled"):
        state = "正常"
    elif state not in ("正常", "已禁用", "已过期"):
        state = "已绑定"
    text = (f"👤 我的信息\n\n👤 用户名：{name}\n🪪 身份权限：{user.get('template') or '未分组'}"
            f"\n📌 账号状态：{state}\n🪙 我的积分：{row[0] if row else 0} 分"
            f"\n📅 到期时间：{expiry or '未设置'}")
    if cfg.get("tg_login"):
        text += "\n\n🌐 登录地址："+cfg["tg_login"]
    return text


def requests(c, cfg):
    """Only private requests. Do not export Telegram IDs to the event file."""
    if cfg.get("tg_enabled") != "1":
        return {}
    rows = c.execute("""SELECT v.chat,v.rowid,v.value,min(b.account_id)
        FROM tg_group_values v JOIN bot_user_bindings b ON v.chat=b.telegram_id
        WHERE v.chat>0 AND v.key='nd_info' GROUP BY v.chat
        HAVING count(distinct b.account_id)=1 AND count(*)=1""")
    return {int(chat):(rowid, value, str(account).strip().lower())
            for chat,rowid,value,account in rows
            if account and (not cfg.get("tg_person") or str(chat)==cfg["tg_person"])}


def checkin_requests(c, cfg):
    """读取 NE BOT 写入的私聊签到标记；不轮询 Telegram。"""
    rows = c.execute("""SELECT v.chat,v.rowid,v.value,min(b.account_id)
        FROM tg_group_values v JOIN bot_user_bindings b ON v.chat=b.telegram_id
        WHERE v.chat>0 AND v.key='nd_checkin' GROUP BY v.chat
        HAVING count(distinct b.account_id)=1 AND count(*)=1""")
    return {int(chat):(rowid, value, str(account).strip().lower())
            for chat,rowid,value,account in rows
            if account and (not cfg.get("tg_person") or str(chat)==cfg["tg_person"])}


def reply(a, cfg, chat, account):
    if chat <= 0 or (cfg.get("tg_person") and str(chat) != cfg["tg_person"]):
        return False
    def matches(user):
        return str(user.get("emby_id") or "").strip().lower() == account
    names = [k for k,v in a.ne_all_users(force=True, require_complete=True).items() if matches(v)]
    if len(names) != 1:
        return False
    user = a.user_record(names[0], force=True)
    if not user or not matches(user):
        return False
    call(cfg, "sendMessage", dict(chat_id=chat, text=info_card(a,cfg,names[0],user),
         link_preview_options={"is_disabled":True}))
    return True


def reply_checkin(a, cfg, chat, account):
    if chat <= 0 or (cfg.get("tg_person") and str(chat) != cfg["tg_person"]):
        return False
    def matches(user):
        return str(user.get("emby_id") or "").strip().lower() == account
    names = [k for k,v in a.ne_all_users(force=True, require_complete=True).items() if matches(v)]
    if len(names) != 1:
        return False
    name = names[0]
    try:
        result = a.do_private_checkin(name, str(chat))
        text = result["message"]
    except a.BizError as exc:
        with a.db() as c:
            row = c.execute("SELECT points,streak FROM users WHERE username=?", (name,)).fetchone()
        if "今日已签到" not in str(exc) or not row:
            text = "❌ " + str(exc)
        else:
            text = (f"ℹ️ 今天已签到\n📅 连续签到：{row['streak']} 天\n"
                    f"💰 当前积分：{row['points']} 分")
    call(cfg, "sendMessage", dict(chat_id=chat, text=text,
         link_preview_options={"is_disabled":True}))
    return True


def watch(a):
    import sqlite3
    import time
    from pathlib import Path
    previous = None
    previous_checkin = None
    while True:
        try:
            cfg = settings(a)
            if cfg.get("tg_enabled") != "1":
                previous = None
                previous_checkin = None
            else:
                path = Path("/ne/telegram-bindings.db")
                conn = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)
                try:
                    current = requests(conn, cfg)
                    current_checkin = checkin_requests(conn, cfg)
                finally:
                    conn.close()
                last, previous = previous, current
                last_checkin, previous_checkin = previous_checkin, current_checkin
                if last is not None:
                    for chat, item in current.items():
                        if chat in last and (last[chat][:2] == item[:2] or last[chat][2] != item[2]):
                            continue
                        try:
                            if settings(a) != cfg:
                                break
                            ok = reply(a,cfg,chat,item[2])
                            a.set_setting("tg_status", a.ts()+(" 私聊已回复" if ok else " 绑定不匹配"))
                        except Exception:
                            a.set_setting("tg_status", a.ts()+" 私聊回复失败，请测试连接")
                    if last_checkin is not None:
                        for chat, item in current_checkin.items():
                            if chat in last_checkin and last_checkin[chat][:2] == item[:2]:
                                continue
                            try:
                                if settings(a) != cfg:
                                    break
                                ok = reply_checkin(a, cfg, chat, item[2])
                                a.set_setting("tg_status", a.ts()+(" 签到已回复" if ok else " 签到绑定不匹配"))
                            except Exception:
                                a.set_setting("tg_status", a.ts()+" 签到回复失败，请测试连接")
        except Exception:
            previous = None
        time.sleep(2)
