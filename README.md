# B站下载器

B站 视频 / 动态下载工具。搜索 UP主即可批量下载投稿视频与图文动态，支持自动化定时监控、
下载历史与自定义命名、下载完成后自动同步到百度网盘、直播录制。

代码**跨平台**：同一份代码既能在 Linux 服务器部署，也能在 Windows 本地单机运行，区别只在打包。

响应式断点与新增 CSS 写法约定见 [RESPONSIVE.md](https://github.com/mmmmmmmmmn8023/Bilibili-Downloader/blob/main/RESPONSIVE.md)（开发文档，不随发行包分发）。

## 两个分发版本

| 版本 | 说明 | 打包内容 |
|---|---|---|
| **服务器版** | Linux 部署，监听 `127.0.0.1:8000` + Nginx 反代 | 纯净代码（无 `start.bat` / `ffmpeg.exe`）|
| **本地版** | Windows 单机，双击 `start.bat` 一键启动 | 代码 + `start.bat` + 内置 `ffmpeg/ffmpeg.exe` |

GitHub Releases 每个版本号附带两个压缩包：`bili-downloader-server-*.zip`（服务器版）、
`bili-downloader-local-*.zip`（本地版）。

## 部署

### 服务器版（Linux）

```bash
mkdir -p /www/wwwroot/bili-downloader/{data,logs,downloads}
cd /www/wwwroot/bili-downloader

python3 -m venv /www/server/pyporject_evn/bili-downloader
/www/server/pyporject_evn/bili-downloader/bin/pip install -r requirements.txt

BIND_HOST=127.0.0.1 \
BILI_DL_AUTH=on \
BILI_DL_DATA_DIR=/www/wwwroot/bili-downloader/data \
BILI_DL_DOWNLOAD_DIR=/www/wwwroot/bili-downloader/downloads \
BILI_DL_LOG_DIR=/www/wwwroot/bili-downloader/logs \
/www/server/pyporject_evn/bili-downloader/bin/python -u server.py
```

系统需装 **ffmpeg**（`apt install ffmpeg`），音视频合并依赖它。

> **注意：本程序不是 WSGI 应用**，`server.py` 用 `ThreadingHTTPServer` 自己监听端口，
> 不要用 gunicorn/uwsgi 的 `server:app` 拉起。面板项目请用 `command` 类型。

#### Nginx 反代

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
    proxy_buffering    off;
}
```

**必须下发 `X-Real-IP`**：登录失败按来源 IP 节流，否则所有访客共用 `127.0.0.1`，
一人连错密码会把管理员一起锁在门外。

**`BILI_DL_AUTH=on` 不能省**：反代场景下应用看到的请求都来自本机，不显式开启登录门形同虚设。

#### 环境变量

| 变量 | 作用 |
| --- | --- |
| `BIND_HOST` | 监听地址，反代填 `127.0.0.1` |
| `BILI_DL_PORT` | 端口，默认 `8000` |
| `BILI_DL_AUTH` | `on`/`off`/`auto`，反代**必须 `on`** |
| `BILI_DL_DATA_DIR` | 数据库目录 |
| `BILI_DL_DOWNLOAD_DIR` | 下载落盘目录 |
| `BILI_DL_LOG_DIR` | 日志目录 |
| `BILI_DL_FFMPEG` | 指定 ffmpeg 路径 |
| `BILI_DL_ALLOW_ANY_DOWNLOAD_DIR` | `1` 时允许下载目录指向项目外 |

#### 升级与备份

**升级**：覆盖代码 → 重启（数据库 schema 自动迁移）。**备份**：拷 `data/` 整个目录。

### 本地版（Windows）

解压 `bili-downloader-local-*.zip`，双击 `start.bat`。脚本自动装 Python/venv/依赖并启动，
内置 `ffmpeg.exe` 免单独安装。默认监听 `127.0.0.1`，无需反代与鉴权。

## 配置

配置只存数据库（`data/bili_history.db`），首次启动自动建表；页面「设置」里改。

### 默认账号密码

首次启动（全新库）时，登录账号与密码都是 **`admin`**：

```
账号：admin
密码：admin
```

登录后请立刻在「设置 → 修改密码」里改掉 —— 尤其公网部署时，默认口令形同虚设。
程序启动时若检测到密码仍是 `admin`，会打印安全提醒。

> 密码以 **PBKDF2-SHA256** 存储，库里只有哈希、无法反查；忘记只能重置：

```bash
python3 -c "from blbl import db;c=db.load_user_config();c['login_user']='admin';c['login_password']='新口令';db.save_user_config('default',c)"
```

改完重启进程生效；启动时会自动把明文口令转成 PBKDF2 哈希（旧登录令牌随之失效）。

### 关键配置项

| 配置项 | 说明 |
| --- | --- |
| `download_dir` | 下载根目录，留空用内置 `downloads/`（受边界校验）|
| `download_target` | 手动下载去向：`server`（默认，下载到服务器）/ `local`（下载到当前浏览器设备）|
| `folder_template` / `file_template` | 文件夹/文件名命名模板 |
| `qn` | 画质档位（`127` 最高 / `120` 4K / `116` 1080P60 / `112` 1080P+ / `80` 1080P / `64` 720P / `32` 480P / `16` 360P）|
| `download_types` | 允许下载的动态类型，空数组=全部禁止；设置弹窗勾选列表有独立展示顺序（`DL_TYPE_CHECK_ORDER`），不影响主页 TAB 顺序 |
| `max_concurrent` | 同时下载任务数（默认 1）|
| `download_threads` | 单文件分段线程数（默认 2）|
| `speed_limit` | 单文件限速（KB/s，0=不限）|
| `proxy` | B站接口与下载的 HTTP 代理 |
| `max_duration` | 单视频最大时长（分钟，0=不限）|
| `max_pages` | 分P 最多下载数量（0=不限）|
| `ffmpeg_timeout` | 单次 ffmpeg 合并超时（秒，默认 600，范围 60~7200）|
| `insecure_tls` | 1 时跳过 B站接口的 TLS 校验（默认 0）|
| `auto_uids` | 自动监控的 UP主 列表 |
| `auto_schedule_enabled` | 是否启用定时检查（默认关闭；关闭时仍可手动检查）|
| `auto_interval` | 定时检查间隔（秒，默认 1800，最短 300）|
| `auto_cutoff_date` | 只下载此日期及之后发布的内容（YYYY-MM-DD，含当天）|
| `auto_cooldown_minutes` | 某 UP 连续失败后的冷却时长（分钟，默认 30，0=不冷却）|
| `auto_batch_limit` | 每轮最多提交的新任务数（默认 5，1~50）|
| `wecom_webhook` | 企业微信群机器人 webhook，自动检查完成通知（留空关闭）|
| `live_record_enabled` | 录播总开关（关闭时禁止任何录制入口）|
| `live_qn` | 直播录制画质档位（默认 `10000` 原画；可选 `30000` 杜比 / `20000` 4K / `400` 蓝光 / `250` 超清 / `150` 高清 / `80` 流畅）|
| `live_segment_minutes` | 录播分段时长（分钟，0=整场一个文件，默认 30）|
| `live_reconnect_delay` | 断流重连间隔（秒，默认 30）|
| `live_max_retry` | 断流最大重试次数（默认 10）|
| `fav_ups` | 常用 UP主 列表 |

### 命名模板

`folder_template`/`file_template` 支持裸变量（`avTitle`、`UpName`、`bvid`、`dynType`、`pubdate` 等）
和条件替换 `(:变量名 默认值)`。`/`、`\` 作子文件夹分隔符。
下载目录不再自动追加 UP 主昵称，UP 主目录由模板里的 `UpName` / `uid` 控制。`UpName` 按 UID 锁定首次昵称（UP 主改名后仍落到同一目录）；推荐：

```
folder_template = UpName-uid/dynType/pubdate-avTitle
file_template   = avTitle-UpName-bvid-pubdate
```

```
folder_template = UpName/(:dynType 其他)
file_template   = (:pubdate 未知日期)-avTitle
→ downloads/B站昵称/老番茄/其他/2026-12-11-【标题】.mp4
```

变量值里的非法字符和 emoji 会被自动清理（emoji → `[emoji]`）。

### 登录

B站登录仅支持扫码：设置 → 账号设置 → 扫码登录，用 B站 App 确认即可。
登录成功后服务端自动保存登录态（SESSDATA 与 bili_jct），前端不持有明文；不需要、也不支持手动填写 Cookie。

## 网盘同步

下载完成后自动同步到百度网盘，用项目自带的 `blblbdy` 上传，失败不影响主服务。

首次使用：设置 → 网盘同步 → 打开授权页 → 登录百度账号 → 复制授权码粘贴提交。
授权 token 落在数据目录 `data/.blblbdy_token.json`，应用凭据同样放在数据目录
`data/.baidu_app.json`；之后自动免授权。

同步设置（页面里可改）：`enabled`（默认关）、`remote_dir`（相对路径）、`app_dir_name`（百度应用目录名，默认 `blblbdy`）、
`interval_seconds`（扫描间隔）、`delete_local` + `local_retention_hours` / `record_retention_hours`（上传后按小时保留并删本地）、
`upload_speed_limit`（限速）、`upload_window`（仅指定时段上传，如 `23:00-06:00`）。

远端默认路径为 `/apps/blblbdy/<remote_dir>`。同步弹窗还支持自动/手动把设置、作者目录映射与下载记录备份为
`<远端目录>/backup/blbl-backup-latest.json`，并自动把旧 latest 归档为时间戳文件，网盘保留最近 5 份备份；
支持「从网盘恢复最新备份」（恢复前自动做本地数据库快照），也可下载文件后在「账号设置 → 备份与恢复」导入（不含百度网盘凭据）。
- 远端路径会自动做 NFKC 归一化、清理每段首尾空格和平台非法字符（如数学花体字符会转为普通字母），本地文件名不变。
- 同名文件策略：`overwrite`（默认，覆盖云端）或 `skip`（保留云端旧版本；跳过记录不参与本地删除清理）。
- 授权失效（token 过期/被拒等）会立即中止整轮同步并在状态里提示，不会把同一错误逐文件记为失败。
- 自动备份与手动备份单份上限 20MB（与恢复下载上限一致）；超过时会失败且不覆盖云端 latest，可关闭「包含下载记录」后重试。

## 功能

- 按 UP主 批量下载投稿视频（多P、充电专属）
- 下载图文/文字/转发动态，自动解析
- 稍后再看 / 收藏夹下载，支持移除条目（需扫码登录）
- 自定义命名模板
- 自动化定时监控 + webhook 通知（带起始日期时日常只快速看最新批次，每 24 小时完整补扫一次；达到批次上限会保存断点下轮继续；手动检查立即完整补扫；每轮最多提交可配置，B站登录失效时自动暂停监控并通知，重新扫码后自动恢复）
- 下载历史（分页、搜索、按 UP 过滤；类型徽章统一只显示「视频 / 图文」，日期显示月-日时分不含年份；卡片为三行固定位置：徽章+标题 / 作者+UID+bv号 / 动态号+日期）
- 下载去向可选「下载到服务器 / 下载到本地」：本地模式仅影响网页手动下载，文件先暂存到 `data/.local_stage/<task_id>/`（BLD 合并完成后推流），浏览器完整下载后自动删除服务器暂存文件（中断或 30 分钟未取走也会自动清理）；不写服务器下载历史/去重、不触发网盘上传，多文件自动打包 zip，回传支持 Range 与短期票据鉴权。本地模式下服务器已下载的作品仍可勾选或直接点「下载到本机」，顶栏显示「下载到本机」模式胶囊；自动监控与直播录制始终下载到服务器
- 动态卡统一两行文案区：视频封面与图文容器从同一水平线开始；图文有图时仍显示正文文案
- 消息提示与确认弹窗：错误/警告/提示使用独立语义色，toast 带无障碍状态；长确认内容可滚动，关闭后焦点回到触发按钮
- 直播录制（自动/手动，分段落盘）：录播总开关关闭时任何入口都拒绝录制；
  自动录播需同时打开总开关并在监控列表给该 UP 点亮「录播」，系统每 90 秒独立检测开播
- 设置弹窗统一「点保存才生效」：表单与监控列表先改草稿，保存设置后生效；有未保存草稿时点「立即检查」先自动保存再检查（保存失败不执行检查）；设置菜单登出需弹窗二次确认
- 任务队列持久化（重启自动重排）
- 失败自动重试（仅可恢复错误）
- 扫码登录、单用户鉴权

## HTTP API

完整实现见 `blbl/web/routes.py` 的 `GET_ROUTES`/`POST_ROUTES`，此处仅列要点：

- **鉴权**：除 `/api/health`、`/api/login`、`/api/me`、`/api/image` 外都需令牌（`X-Access-Token` 头）；`/api/image` 使用 `/api/me` 下发的图片代理 key（`k` 参数）
- **B站接口**（搜索/视频/动态/下载等）另需已扫码登录
- **GET**：`/api/videos` `/api/dynamics` `/api/status` `/api/history` `/api/config` 等
- **POST**：`/api/download/video` `/api/download/dynamic` `/api/download/cancel` 等
- **移除**：`POST /api/watchlater/remove`（`{aid}`）、`POST /api/favorites/remove`（`{folder_id, aid}`），需已扫码登录
- **下载历史**：`/api/history` 带 `page`/`page_size` 返回分页对象；不传分页参数时保持旧行为返回数组（最多 5000 条，超出请分页获取）。

## 常见问题

| 错误码 | 含义与处理 |
| --- | --- |
| `HTTP 412` / `BILI -352` | 风控拦截，自动退避重试；持续出现降并发/加代理 |
| `CURL 7` | CDN 节点不可达，程序会自动换源 |
| `HTTP 403` / `PAY` | 需大会员/付费/区域限制 |
| `NOPAGE` | 分P缺 `cid` 或指定分P不存在 |
| `FFMPEG` | 合并失败，确认 ffmpeg 已装 |

**备份数据**：保留 `downloads/`、`data/`、`logs/`（配置与历史在 `data/`）。

## 安全须知

- **切勿提交 `data/`**（含 SESSDATA、口令哈希、下载记录），`.gitignore` 白名单已屏蔽
- 服务器不向前端返回明文 SESSDATA
- 公网部署必须 `BILI_DL_AUTH=on`
- 下载目录有边界校验；配置写入有白名单；写接口校验同源（Origin/Referer），防跨站请求
- 通知 Webhook 在日志中脱敏，不输出 key 明文

## 项目结构

```
server.py              入口：HTTP 服务、配置、下载调度、鉴权
blbl/
├── bilibili.py        B站 API 门面（BilibiliAPI 组装 + 共享名字导出）
├── db.py              SQLite 存储层（历史 / 配置 / 任务 / 同步状态）
├── cloudsync.py       下载目录 → 百度网盘同步调度
├── blblbdy.py         百度网盘客户端
├── liverecord.py      直播录制
├── bili/              B站 API 与下载逻辑
│   ├── api.py         BilibiliAPI 多继承组装
│   ├── client.py      会话 / cookies / WBI 签名 / _api_get
│   ├── user.py        用户与投稿列表
│   ├── dynamic.py     动态拉取与解析
│   ├── video.py       视频信息 / 分P
│   ├── login.py       登录态 / 扫码登录
│   ├── favorite.py    稍后再看 / 收藏夹
│   ├── stream.py      播放地址
│   ├── downloader.py  下载 / FFmpeg 合并 / 动态下载
│   ├── tasks.py       任务状态与取消机制
│   ├── dynbuf.py      动态分页缓冲
│   ├── author_dir.py  作者目录（按 UID 锁定首次昵称）
│   ├── naming.py errors.py labels.py ffmpeg.py constants.py files.py runtime.py
├── web/               HTTP 接口层
│   ├── base.py        BaseHandler（JSON / 鉴权 / 静态资源）
│   ├── routes.py      路由表
│   └── auth/auto/bili_api/config/download/history/live/misc/qr/sync.py  业务 mixin
├── core/              跨模块共享状态与工具（state.py / auth.py / bindutil.py / util.py）
└── auto/              自动化下载后台线程（autodl.py）
static/                前端静态资源（index.html / app.css / app.js 及按模块拆分的 js）
data/                  运行数据（配置、历史、数据库；不入库）
downloads/ logs/       下载与日志目录（不入库）
```

## 许可证

[Apache License 2.0](LICENSE)
