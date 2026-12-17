# nextdock · 帧界积分容器

NextEmby 积分系统小容器：积分账本在容器 SQLite，NE 用户中心页面只做前台。
页面签到 / 连续奖励 / 积分兑换延到期 / 管理员后台。只用 NE 一个机器人，容器不接 TG。
技术：Python 3 标准库（无第三方依赖），单容器，镜像小、群晖上 build 快。

## 规则（定版）

- 资格：只有 NE `template="自备网盘"` 能参加；Vip/负载均衡/小姐姐/N/A 隐藏。
  移出分组积分隐藏、回来恢复不清零。积分永久有效。
- 签到：每日 10 分，连续 3 日奖 10，连续 7 日奖 20（不叠加），断签重计；
  在 NE 用户中心账户页签到（机器人小程序打开的也是这个页面），时区 Asia/Shanghai。
- 兑换：100分=7天、300=30天、1800=180天、3600=360天；到期日叠加
  （3号到期兑7天→10号），已过期从今天算，永不过期拦截。
- 以上积分/奖励/兑换档位均可在管理后台「规则设置」里改，立即生效。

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

页面身份校验靠 NE 会话 cookie，容器需挂在 `fb.framebase.top` 同域名下，
如反代 `https://fb.framebase.top/points/` → `http://NAS内网IP:8787/`，
或子域名 `points.framebase.top`（cookie 域需覆盖子域名，先验证）。
在你现有反代（Lucky/nginx）里加一条规则即可，页面 JS 请求 `/points/me`、
`/points/checkin`、`/points/redeem` 时浏览器自动带 NE 登录 cookie，
容器转发 cookie 调 NE `/api/user/info` 确认用户名和分组，冒充不了。
管理后台建议只走内网/Tailscale，不要公开到外网。

## 环境变量

| 变量 | 说明 |
|---|---|
| NE_BASE | NE 地址，默认 https://fb.framebase.top |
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
- 都在容器页面设置：首次打开 `http://NAS:8787` 填 NE/NF 内网地址与密钥/容器外网地址/管理员账号密码，存 data 目录；之后后台「设置」页修改。NE/NF 地址填内网直连（容器与 NE/NF 同内网，不走代理）；设置页可分别测试 NE/NF/外网连接；容器外网地址给 NE 页面用（用户浏览器连容器，如 https://fb.framebase.top/points 反代到 8787）。密钥不进镜像/NE 页面。
- Docker Hub 多架构：GitHub Actions 推 `mouyanbin/nextdock:latest`（linux/amd64+arm64），需仓库 Secrets `DOCKERHUB_USERNAME`、`DOCKERHUB_TOKEN`。
- NE 片段：`ne-points-container.html`，把 `__POINTS_BASE__` 改容器可达地址后内联进 NE 用户中心。

- 六页后台（概览/用户/发放/兑换/流水/设置，底部悬浮 Dock 分页）：规则、管理员、备份在设置页；测试/保存按钮横排。群红包/猜谜走 NE 机器人，接入前后台仅预览/说明。
