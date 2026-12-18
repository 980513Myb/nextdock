# nextdock · 帧界积分容器

NextEmby 积分系统小容器：积分账本在容器 SQLite，NE 用户中心页面只做前台。
页面签到 / 连续奖励 / 积分兑换延到期 / 管理员后台。只用 NE 一个机器人，容器不接 TG。
技术：Python 3 标准库（无第三方依赖），单容器，镜像小、群晖上 build 快。

## 规则（定版）

- 负载均衡账号灰度禁用，其他账号按 NE 实际分组参与。积分保留。
- 签到：每日 10 分，连续 3 日奖 10，连续 7 日奖 20（不叠加），断签重计；
  在 NE 用户中心账户页签到（机器人小程序打开的也是这个页面），时区 Asia/Shanghai。
- 兑换：100分=7天、300=30天、1800=180天、3600=360天；到期日叠加
  （3号到期兑7天→10号），已过期从今天算，永不过期拦截。
- 以上签到积分、连3/连7奖励、小游戏奖励（转盘/刮刮乐最高分、猜电影答对分）、兑换档位（积分↔天数）均可在管理后台底部「规则」页里改，保存立即生效。

## 群晖部署（图形界面，不用命令行）

1. 把本目录（nextdock 全部文件）上传到 NAS：`/volume1/docker/nextdock/`
   （File Station 建文件夹后拖进去即可）。
2. 打开 **Container Manager → 项目 → 新增**：
   - 项目名称：`nextdock`
   - 路径：选 `/volume1/docker/nextdock`
   - 来源：选「使用现有的 docker-compose.yml」或把 docker-compose.yml 内容粘贴进去。
3. 部署前先在 File Station 里用文本编辑器改 `docker-compose.yml`：
   - `NE_API_KEY`：NE 后台智能体接口的密钥
   - `ADMIN_PASSWORD`：积分后台管理员密码（自己定）
   - `ADMIN_SECRET`：随便一串长随机字符
4. 点「下一步 → 完成」，Container Manager 会自动 build 镜像并启动
   （Dockerfile 基于 python:3.12-alpine，群晖上可直接 build）。
5. 浏览器打开 `http://NAS的IP:8787`，用 ADMIN_USER/ADMIN_PASSWORD 登录积分后台。
   数据在 `/volume1/docker/nextdock/data/points.db`。

端口被占用：改 compose 里 `"8787:8787"` 左边的数字。
数据卷路径可改：compose 里 `/volume1/docker/nextdock/data:/data` 左边换成你的路径。

## 挂到用户中心同域名（页面签到必需）

页面身份校验靠 NE 会话 cookie，容器需挂在 `example.com` 同域名下，
如反代 `https://example.com/points/` → `http://NAS内网IP:8787/`，
或子域名 `points.example.com`（cookie 域需覆盖子域名，先验证）。
在你现有反代（Lucky/nginx）里加一条规则即可，页面 JS 请求 `/points/me`、
`/points/checkin`、`/points/redeem` 时浏览器自动带 NE 登录 cookie，
容器转发 cookie 调 NE `/api/user/info` 确认用户名和分组，冒充不了。
管理后台建议只走内网/Tailscale，不要公开到外网。

## 环境变量

| 变量 | 说明 |
|---|---|
| NE_BASE | NE 地址，默认 https://example.com |
| NE_API_KEY | NE 智能体接口 Bearer 密钥 |
| ADMIN_USER / ADMIN_PASSWORD | 积分后台管理员账号密码（部署时设置） |
| ADMIN_SECRET | 后台会话签名密钥，随便一串长字符 |
| PORT / DATA_DIR | 默认 8787 / /data |

## 备份

数据库就一个文件：数据卷里的 `points.db`（含 -wal/-shm）。
群晖 Hyper Backup 把 `/volume1/docker/nextdock/data` 加入每日备份即可；
手动备份时先停容器再复制，避免写一半。

## 接口（页面对接）

- `GET /points/me` 当前用户积分/连续天数/本周签到/兑换档位/当前规则配置/流水
- `POST /points/checkin` 签到
- `POST /points/redeem {"cost":100}` 兑换
- 均需 NE 登录 cookie；非自备网盘返回 eligible=false，页面隐藏入口

## 本地自测

```
NE_MOCK=1 ADMIN_PASSWORD=test DATA_DIR=/tmp/nextdock-test python3 app.py
python3 tests/selftest.py
```
mock 模式用 X-Mock-User 头模拟身份（alice=自备网盘，bob=Vip，carol=已过期），不连真实 NE。


## 2026-12-17 更新
- 积分存容器 SQLite，NE 页面调 `/points/me|checkin|game|game/question|redeem` 同步；兑换扣容器积分，NE 延到期失败自动退回。
- 资格：分组名读 NE 真实分组；均衡负载不可签到/游戏/兑换，其余可参加，均衡负载（load_balance/负载均衡）页面灰色无法点击。
- Docker Hub 多架构：GitHub Actions 推 `<你的DockerHub用户名>/nextdock:latest`（linux/amd64+arm64），需仓库 Secrets `DOCKERHUB_USERNAME`、`DOCKERHUB_TOKEN`。
- NE 片段：`ne-points-container.html`，把 `__POINTS_BASE__` 改容器可达地址后内联进 NE 用户中心。

- 七页后台（概览/用户/发放/兑换/规则/流水/设置，底部悬浮 Dock 分页）：签到/连签/小游戏/兑换规则在「规则」页，管理员、备份在设置页；测试/保存按钮横排。

## 注册与游戏奖励

注册赠分默认关闭。首次启用时同步完整 NE 名单作为基准，以后每 10 秒检查新增账号。使用 NE 的 emby_id 去重，缺少 ID 时按用户名去重。负载均衡账号不发放。转盘和刮刮乐每次有 80% 概率在 10 分至设定上限之间均匀取整数，其余为 5 至 9 分。猜电影按答题结果计分。仅保留网页签到，节日狂欢由后台批量发放。旧活动流水保留。

## Telegram 私聊回复（可选）

需原容器直读绑定库。设置页单独保存原 Bot Token、可选的私聊个人 ID 限制、登录地址与 HTTP CONNECT 或 SOCKS5 代理。只对 Telegram 发起代理请求。设置测试只调用 getMe，发送只调用 sendMessage，不会设置 webhook 或拉取更新。首次启用请核对测试返回的机器人名称。Token 和代理只存放在本地数据库，保护好卷和整库备份，不进入导出 JSON。对公网只通过 HTTPS 管理。

私聊中的 interaction 可配置为 `{"type":"data","access":"bound","scope":"group","key":"nd_info","op":"set","value":"info"}`。仅处理能在本机 NE 私聊中产生变化记录的版本。先在测试命令验证，确保每次操作能产生新行号或新值，再考虑替换已有的 info 动作。重启前的旧记录不补发。仅正数个人会话、本人有效绑定、唯一 NE 账号才发送，不向群公开个人信息。个人 ID 留空时所有已绑定账号都可以查询自己。
