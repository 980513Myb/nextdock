#!/usr/bin/env python3
"""自测：需先以 NE_MOCK=1 ADMIN_PASSWORD=test 启动 app.py（端口8787）。"""
import json, urllib.request, urllib.error
BASE = "http://127.0.0.1:8787"
def call(path, method="GET", body=None, user=None, cookie=None):
    h = {"Content-Type": "application/json"}
    if user: h["X-Mock-User"] = user
    if cookie: h["Cookie"] = cookie
    req = urllib.request.Request(BASE + path, method=method, headers=h,
        data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}"), r.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), ""
def ok(cond, name):
    print(("PASS" if cond else "FAIL"), name)
    assert cond, name

# 身份与资格
s, me, _ = call("/points/me", user="alice"); ok(s == 200 and me["eligible"], "alice 自备网盘可参加")
s, me, _ = call("/points/me", user="bob"); ok(s == 200 and not me["eligible"], "bob Vip 隐藏")
ok(me["config"]["checkin_points"] == 10 and len(me["config"]["tiers"]) == 4, "默认规则配置返回")
# 签到与防重复
s, r, _ = call("/points/checkin", "POST", {}, user="alice"); ok(s == 200 and r["points"] == 10 and r["streak"] == 1, "签到+10")
s, r, _ = call("/points/checkin", "POST", {}, user="alice"); ok(s == 400, "重复签到拦截")
s, r, _ = call("/points/checkin", "POST", {}, user="bob"); ok(s == 400, "Vip 签到拦截")
# 后台登录与批量发放
s, r, ck = call("/admin/api/login", "POST", {"username": "admin", "password": "test"})
ok(s == 200 and "points_admin=" in ck, "后台登录")
cookie = ck.split(";")[0]
s, r, _ = call("/admin/api/batch-grant", "POST", {"amount": 100, "note": "节日快乐", "preview": True}, cookie=cookie)
ok(r["count"] == 2 and r["total"] == 200, "批量发放预览（仅自备2人）")
s, r, _ = call("/admin/api/batch-grant", "POST", {"amount": 100, "note": "节日快乐"}, cookie=cookie)
ok(r["count"] == 2, "批量发放执行")
# 兑换叠加：alice 2027-01-03 +7天 = 2027-01-10；积分账本在NE存储，容器不查余额不扣分
s, me, _ = call("/points/me", user="alice"); bal_before = me["points"]
s, r, _ = call("/points/redeem", "POST", {"cost": 100}, user="alice")
ok(s == 200 and r["new_expiry"] == "2027-01-10" and "balance" not in r, f"兑换叠加 {r}")
s, me, _ = call("/points/me", user="alice"); ok(me["points"] == bal_before, "容器积分未扣")
s, r, _ = call("/points/redeem", "POST", {"cost": 999}, user="alice"); ok(s == 400, "非法档位拦截")
s, r, _ = call("/points/redeem", "POST", {"cost": 100}, user="bob"); ok(s == 400, "Vip兑换拦截")
# 规则配置修改立即生效：签到改15、新增档位 50=3
s, r, _ = call("/admin/api/settings", "POST",
    {"checkin_points": 15, "redeem_tiers": [{"cost": 50, "days": 3}, {"cost": 100, "days": 7}]}, cookie=cookie)
ok(r["config"]["checkin_points"] == 15 and len(r["config"]["tiers"]) == 2, "规则配置修改")
s, me, _ = call("/points/me", user="carol"); ok(me["config"]["checkin_points"] == 15, "用户侧拿到新配置")
s, r, _ = call("/points/checkin", "POST", {}, user="carol"); ok(r["points"] == 15, "新签到分生效")
# 还原默认，避免污染
call("/admin/api/settings", "POST", {"checkin_points": 10,
    "redeem_tiers": [{"cost": 100, "days": 7}, {"cost": 300, "days": 30},
                     {"cost": 1800, "days": 180}, {"cost": 3600, "days": 360}]}, cookie=cookie)
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("NE_MOCK", "1")
os.environ.setdefault("DATA_DIR", "/tmp/nextdock-test")  # 与启动服务的 DATA_DIR 一致
import app
# 连续奖励逻辑（直接调业务层模拟日期）
from datetime import date, timedelta
app.adjust_points("carol", 0, "x")
base = date(2026, 1, 1)
# carol 今天已签，换新用户逻辑用 alice 历史：清掉 alice 签到记录模拟连续7天
with app._db_lock, app.db() as c:
    c.execute("DELETE FROM checkins WHERE username='alice'")
    c.execute("UPDATE users SET streak=0,last_checkin=NULL WHERE username='alice'"); c.commit()
total = 0
for i in range(7):
    r = app.do_checkin("alice", "test", day=base + timedelta(days=i)); total += r["points"] + r["bonus"]
ok(total == 10 * 7 + 10 + 20, f"连续7天总分100（实得{total}，7天奖20不叠加）")
r = app.do_checkin("alice", "test", day=base + timedelta(days=9))
ok(r["streak"] == 1 and r["bonus"] == 0, "断签重计")
print("ALL PASS")
