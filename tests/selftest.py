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
s, me, _ = call("/points/me", user="alice"); ok(s == 200 and me["eligible"], "alice 非均衡负载可参加")
s, me, _ = call("/points/me", user="bob"); ok(s == 200 and not me["eligible"] and me["load_balance"], "bob 均衡负载灰色")
ok(me["config"]["checkin_points"] == 10 and len(me["config"]["tiers"]) == 4, "默认规则配置返回")
# 签到与防重复
s, r, _ = call("/points/checkin", "POST", {}, user="alice"); ok(s == 200 and r["points"] == 10 and r["streak"] == 1, "签到+10")
s, r, _ = call("/points/checkin", "POST", {}, user="alice"); ok(s == 400, "重复签到拦截")
s, r, _ = call("/points/checkin", "POST", {}, user="bob"); ok(s == 400, "Vip 签到拦截")
# 后台登录与批量发放
s, r, ck = call("/admin/api/login", "POST", {"username": "admin", "password": "test"})
ok(s == 200 and "points_admin=" in ck, "后台登录")
cookie = ck.split(";")[0]
s, r, _ = call("/admin/api/overview", cookie=cookie)
ok(any(g["name"]=="自备网盘" and g["eligible"]==2 for g in r["group_details"]), "分组名读NE真实分组")
s, r, _ = call("/admin/api/batch-grant", "POST", {"amount": 100, "note": "节日快乐", "preview": True}, cookie=cookie)
ok(r["count"] == 2 and r["total"] == 200, "批量发放预览（仅非均衡2人）")
s, r, _ = call("/admin/api/batch-grant", "POST", {"amount": 100, "note": "节日快乐"}, cookie=cookie)
ok(r["count"] == 2, "批量发放执行")
# 小游戏每日一次
s, r, _ = call("/points/game", "POST", {"kind": "scratch"}, user="alice"); ok(s == 200 and 0 <= r["points"] <= 10, "刮刮乐")
s, r, _ = call("/points/game", "POST", {"kind": "wheel"}, user="alice"); ok(s == 400, "小游戏每日一次拦截")
s, r, _ = call("/points/game", "POST", {"kind": "wheel"}, user="bob"); ok(s == 400, "均衡负载游戏拦截")
# 兑换叠加：alice 2027-01-03 +7天 = 2027-01-10；积分存容器并扣分
s, me, _ = call("/points/me", user="alice"); bal_before = me["points"]
s, r, _ = call("/points/redeem", "POST", {"cost": 100}, user="alice")
ok(s == 200 and r["new_expiry"] == "2027-01-10" and r["balance"] == bal_before - 100, f"兑换叠加扣分 {r}")
s, me, _ = call("/points/me", user="alice"); ok(me["points"] == bal_before - 100, "容器积分已扣同步")
s, r, _ = call("/points/redeem", "POST", {"cost": 999}, user="alice"); ok(s == 400, "非法档位拦截")
s, r, _ = call("/points/redeem", "POST", {"cost": 100}, user="bob"); ok(s == 400, "均衡负载兑换拦截")
# 网页配置：状态不露密钥，保存后脱敏
s, r, _ = call("/admin/api/config/status"); ok(s == 200 and r["configured"] and "ne_api_key" not in r, "配置状态脱敏")
s, r, _ = call("/admin/api/config", "POST", {"ne_base": "https://example.com", "ne_api_key": "test-key-not-real"}, cookie=cookie)
ok(s == 200 and r["has_ne_api_key"] and "test-key" not in str(r), "网页配置保存脱敏")
s, r, _ = call("/admin/api/config", "POST", {"public_base": "https://example.com/points"}, cookie=cookie)
ok(s == 200 and r["public_base"].endswith("/points"), "外网地址保存")
# 规则设置：改签到/连签/小游戏/兑换档位，保存立即生效（carol 未签到未玩游戏）
s, r, _ = call("/admin/api/settings", "POST",
    {"checkin_points": 12, "streak3_bonus": 13, "streak7_bonus": 24,
     "wheel_max": 30, "scratch_max": 6, "quiz_points": 8,
     "redeem_tiers": [{"cost": 50, "days": 3}, {"cost": 100, "days": 7}]}, cookie=cookie)
ok(s == 200 and r["config"]["checkin_points"] == 12 and r["config"]["wheel_max"] == 30
   and r["config"]["tiers"][0] == {"cost": 50, "days": 3}, "规则保存返回新配置")
s, me, _ = call("/points/me", user="carol")
ok(me["config"]["scratch_max"] == 6 and me["config"]["quiz_points"] == 8, "用户侧读到新小游戏规则")
s, r, _ = call("/points/checkin", "POST", {}, user="carol")
ok(s == 200 and r["points"] == 12, "新签到积分生效")
s, r, _ = call("/points/game", "POST", {"kind": "scratch"}, user="carol")
ok(s == 200 and 0 <= r["points"] <= 6, "新刮刮乐上限生效")
s, r, _ = call("/admin/api/settings", "POST",
    {"redeem_tiers": [{"cost": 50, "days": 3}, {"cost": 50, "days": 9}]}, cookie=cookie)
ok(s == 400, "兑换档位积分重复拦截")
print("ALL PASS")
