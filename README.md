# B站下载器

B站 视频 / 动态下载工具。搜索 UP主即可批量下载投稿视频与图文动态，支持自动化定时监控、
下载历史与自定义命名、下载完成后自动同步到百度网盘、直播录制。

代码本身**跨平台**：同一份代码既能在 Linux 服务器部署，也能在 Windows 本地单机运行。
区别只在打包 —— 见下。

## 两个分发版本

| 版本 | 说明 | 打包内容 |
|---|---|---|
| **服务器版** | Linux 部署，监听 `127.0.0.1:8000` + Nginx 反代 | 纯净代码（无 `start.bat` / `ffmpeg.exe`）|
| **本地版** | Windows 单机，双击 `start.bat` 一键启动 | 代码 + `start.bat` + 内置 `ffmpeg/ffmpeg.exe` |

GitHub Releases 里每个版本号会附带两个压缩包：
- `bili-downloader-server-*.zip` —— 服务器版
- `bili-downloader-local-*.zip` —— 本地版

部署方式按版本二选一：
- **服务器版** → 看下方「部署」章节
- **本地版** → 解压后双击 `start.bat`，自动装 Python/venv 并启动

## 文件

按类型分目录：入口留在根目录，业务模块收进 `blbl/` 包，前端在 `static/`，
本地开发脚本在 `tools/`（不入库）。

```
server.py              入口：HTTP 服务 / 路由 / API / 下载调度
requirements.lock.txt  服务器版依赖锁版本（pip install 只用这个）
requirements.txt       本地版宽松依赖声明（start.bat 用它装环境）
start.bat              Windows 本地版一键启动脚本（自动装 Python/venv）
ARCHITECTURE.md        架构说明

blbl/                  业务模块包（import 时用 from blbl import ...）
  __init__.py
  bilibili.py          B站 API 调用与下载、合并逻辑
  db.py                SQLite 存储层（下载历史、配置、任务队列、同步状态）
  cloudsync.py         百度网盘同步调度（扫描 / 状态 / 重试）
  blblbdy.py           百度网盘客户端（分片上传 / 文件管理，替代 bypy）
  liverecord.py        直播录制（开播检测、ffmpeg 录制、分段落盘）

static/                前端（HTTP 路径仍是 /static/...）
  index.html
  app.js

ffmpeg/                本地版自带的 Windows ffmpeg 二进制
  ffmpeg.exe

tools/                 本地开发脚本，故意不入库
  gen_styleguide.py    从 index.html 抽取样式生成 styleguide.html
  check_styleguide.py  校验 styleguide.html 是否与源码同步
```

运行时自动生成 `data/`（数据库）、`logs/`（日志）、`downloads/`（下载文件）、
`live/`（直播录制）与 `.blblbdy_token.json`（网盘授权令牌）。

> **`data/` 含登录态与全部配置，绝不可提交。** 本仓库用**白名单**模式的 `.gitignore`
> （默认忽略一切，只放行上表列出的文件），因此 `data/` / `logs/` / `downloads/`
> 天然不会被跟踪。新增入库文件时必须在这里加一行 `!/文件名`，否则 git 看不见它。

## 部署

### 服务器版（Linux）

#### 1. 准备目录与环境

```bash
mkdir -p /www/wwwroot/bili-downloader/{data,logs,downloads}
cd /www/wwwroot/bili-downloader

# 用独立虚拟环境，别装进系统 Python
python3 -m venv /www/server/pyporject_evn/bili-downloader
/www/server/pyporject_evn/bili-downloader/bin/pip install -r requirements.lock.txt
```

依赖闭包共 10 个包（4 个直接依赖 `curl_cffi` / `qrcode` / `Pillow` / `requests` + 6 个传递依赖），
已 `pip-audit` 审计无已知漏洞。

系统还需要两点：

- **ffmpeg**（`apt install ffmpeg`）—— 所有 DASH 流的音视频合并都依赖它。
  缺失时下载会以 `FFMPEG` 错误码失败；只想下载图文动态时可以不装。
- **可写的 `data/`** —— 数据库与 WAL 都在里面，程序启动时会自建目录，
  但父目录需可写，否则 `sqlite3` 直接报 `unable to open database file`。

#### 2. 启动

```bash
BIND_HOST=127.0.0.1 \
BILI_DL_AUTH=on \
BILI_DL_DATA_DIR=/www/wwwroot/bili-downloader/data \
BILI_DL_DOWNLOAD_DIR=/www/wwwroot/bili-downloader/downloads \
BILI_DL_LOG_DIR=/www/wwwroot/bili-downloader/logs \
/www/server/pyporject_evn/bili-downloader/bin/python -u server.py
```

长期运行请交给进程守护（systemd / 面板项目托管），不要挂在前台。

> **注意：本程序不是 WSGI 应用。** `server.py` 用 `ThreadingHTTPServer` 自己监听端口，
> 没有暴露 `app` 可调用对象，因此**不要用 gunicorn / uwsgi 的 `server:app` 去拉起**，
> 会直接导入失败。面板项目请用 `command` 类型、启动命令指向 `python -u server.py`。

#### 3. Nginx 反代

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    # 下载进度是长轮询，超时别设太短
    proxy_read_timeout 300s;
    proxy_buffering    off;
}
```

`X-Real-IP` / `X-Forwarded-For` 不只是排障用：登录失败节流按来源 IP 计数，
反代必须下发真实 IP，否则所有访客共用 `127.0.0.1` 一个桶，
**任何人连错 5 次密码就能把管理员一起锁在门外**。

#### 4. 鉴权必须显式开启

`BILI_DL_AUTH=on` **不能省**。程序原本根据监听地址推断要不要登录——「监听 `127.0.0.1`
说明是内网开发，不设门」。但反代场景下应用看到的每个请求都来自本机，于是这条判断会让
**公网访客完全畅通，登录门形同虚设**。`BILI_DL_AUTH` 就是用来解耦「绑定地址」与
「要不要鉴权」的：`on` 强制开、`off` 强制关、不设则维持旧的 `auto` 推断。

若 `login_user` / `login_password` 为空，程序 **fail-closed**：登录一律被拒（503），
不会回落到默认账号 `admin`。这是刻意的——「坏掉就恢复默认口令」等于把门锁换成一把
众所周知的钥匙。

#### 5. 环境变量速查

| 变量 | 作用 |
| --- | --- |
| `BIND_HOST` | 监听地址，反代场景填 `127.0.0.1` |
| `BILI_DL_PORT` | 端口，优先级最高，其次配置项 `port`，默认 `8000` |
| `BILI_DL_AUTH` | `on` / `off` / `auto`，反代场景**必须填 `on`** |
| `BILI_DL_DATA_DIR` | 数据库与 WAL 所在目录 |
| `BILI_DL_DOWNLOAD_DIR` | 下载文件落盘目录 |
| `BILI_DL_LOG_DIR` | 日志目录 |
| `BILI_DL_FFMPEG` | 指定 ffmpeg 可执行文件路径，省去 `PATH` 查找 |
| `BILI_DL_ALLOW_ANY_DOWNLOAD_DIR` | `1` 时允许下载目录指向项目之外，默认关闭 |

#### 6. 升级与备份

**升级**：覆盖代码文件 → `chown www:www` 保持属主 → 重启进程。
数据库 schema 由程序启动时按 `PRAGMA user_version` 自动迁移，前向兼容。

**备份**：拷 `data/` 整个目录（含 WAL 的 `-wal` / `-shm`）即可，配置与历史都在里面。

**回滚**：改代码前把待改文件备份到 `.bak-*` 目录，需要时拷回并重启。
数据库改动前同样先 `cp` 一份 `.db` 快照。

### 本地版（Windows）

解压 `bili-downloader-local-*.zip` 后，双击 `start.bat`。

脚本会自动完成：

1. 检测/安装 Python 3.13（下载到 `%LOCALAPPDATA%\BiliDownloader\python`，装系统外的独立副本）
2. 创建 `.venv` 虚拟环境并装依赖（`requirements.txt`）
3. 启动 `server.py`，浏览器打开 `http://127.0.0.1:8000`

自带的 `ffmpeg/ffmpeg.exe` 免去单独安装 ffmpeg；`data/` / `logs/` / `downloads/`
在解压目录下自动生成。本地版默认监听 `127.0.0.1`，无需反代与鉴权配置。

## 配置

**配置只存在数据库里。** 首次启动自动建表；老部署的 `config.json` / `sync.json` 会被
一次性导入 `app_config` / `sync_config` 表，回读校验通过后才删除文件。此后程序既不读
也不写任何配置文件——要改配置请在页面「设置」里改，或直接改库。

写入 `/api/config` 有一个**键白名单**，不在表里的键会被静默丢弃并在响应里回报
`dropped_keys`。`host` / `port` / `access_token` 故意不在白名单：它们只允许环境变量决定，
界面上改不会生效（`/api/config` 会额外回显 `host_effective` / `host_source` /
`host_writable` 说明真实生效值）。

登录账号口令也是例外：它们是库内 `login_user` / `login_password` 两行，
**不在可写白名单里**，请用页面「设置 → 账号设置」（只改账号时把「新口令」留空）。

口令以 **PBKDF2-SHA256（20 万轮 + 随机盐）**存储，库里只有哈希、不可反查；
老库里的明文会在启动时自动升级一次。因此**忘记口令只能重置不能找回**：

```bash
python3 -c "import db;c=db.load_user_config();c['login_user']='admin';c['login_password']='新口令';db.save_user_config('default',c)"
```

写完重启即可。

### 存储位置

- 数据库：`data/bili_history.db`（用 `BILI_DL_DATA_DIR` 可换目录）
- `app_config`：业务配置　　`sync_config`：网盘同步设置
- `download_queue`：未完成的下载任务，进程重启后据此重新排队，不再丢任务
- `sync_files`：网盘同步状态（已传/失败/待传）

命令行查看当前配置：

```bash
python3 -c "
import sqlite3, json
con = sqlite3.connect('data/bili_history.db')
for k, v in con.execute('SELECT key, value FROM app_config ORDER BY key'):
    print(k, '=', json.loads(v))
"
```

### 配置项

| 配置项 | 说明 |
| --- | --- |
| `sessdata` | B站 登录态 Cookie。**切勿提交到任何公开仓库**，泄露等同账号被盗 |
| `download_dir` | 下载根目录，留空则用内置 `downloads/`。**受限**：必须绝对路径且 realpath 落在下载根目录/程序目录之内，否则保存被拒（需写别处时设 `BILI_DL_ALLOW_ANY_DOWNLOAD_DIR=1`） |
| `folder_template` | 文件夹命名模板，见下节 |
| `file_template` | 文件名命名模板，见下节 |
| `qn` | 画质档位 |
| `download_types` | 允许下载的动态类型。**空数组 = 全部禁止**（与前端复选框一致）；键缺失才表示全部允许 |
| `max_pages` | 多 P 视频最多下前 N 集，`0`=不限。用于自动监控防爆盘 |
| `max_duration` | 单条视频最大时长（分钟，超出跳过） |
| `download_threads` | 单文件分段下载线程数（1–8，默认 3） |
| `max_concurrent` | 同时下载的任务数（1–8，默认 2） |
| `speed_limit` | 单文件限速（KB/s，`0`=不限；限速时自动降为单线程） |
| `proxy` | 下载代理，如 `http://127.0.0.1:7890` |
| `ffmpeg_timeout` | ffmpeg 合并/转码单步超时（秒，`60`~`7200`，默认 `600`） |
| `insecure_tls` | 默认 `false`（校验 TLS 证书）；经代理 / 抓包环境可设 `true` 关闭校验 |
| `auto_uids` | 自动化监控的 UP主 列表，每项 `{uid, name, face, enabled}` |
| `auto_schedule_enabled` | 定时检查总开关 |
| `auto_interval` | 定时检查间隔（秒，最小 `300`，默认 `1800`） |
| `auto_cutoff_date` | 只下载此日期（`YYYY-MM-DD`）之后的内容 |
| `auto_cooldown_minutes` | 某 UP 连续失败 3 次后的冷却时长（分钟，默认 `30`，`0`=不冷却） |
| `notify_urls` | 检查完成后推送的通知地址，逗号分隔。仅支持 http/https，内网/回环地址会被拒绝 |
| `fav_ups` | 「常用 UP 主」列表，每项 `{uid, name, face}` |
| `host` | 监听地址。**只读**：真正生效的是环境变量 `BIND_HOST` |

### 画质档位（`qn`）

| 值 | 标签 | 值 | 标签 |
| --- | --- | --- | --- |
| `127` | 最高画质 | `80` | 1080P |
| `120` | 4K | `64` | 720P |
| `116` | 1080P60 | `32` | 480P |
| `112` | 1080P+ | `16` | 360P |

实际可用画质受账号等级限制；未登录最高 480P。请求会自高向低逐级降级，
拿不到 DASH 时回退 FLV 单文件（无需合并，风控相对宽松）。

### 命名模板

`folder_template` / `file_template` 支持两种写法：

- **裸变量名**：`avTitle`、`UpName`、`bvid`、`qn`、`uid`、`dynType`、`pubdate`、`pubtime`、`dynamicId`
- **条件替换** `(:变量名 默认值)`：变量为空时用默认值，默认值可含 `/` 设计子目录结构

`/` 和 `\` 都作子文件夹分隔符。示例：

```
folder_template = UpName/:dynType 其他
file_template   = (:pubdate 未知日期)-avTitle
→ downloads/B站昵称/老番茄/其他/2026-12-11-【标题】.mp4
```

> 单用户版不再在路径里插入「网页账号」这一层：所有下载都归属固定的 `default`
> 用户，那一层永远只有一个值、不区分任何东西，只是让路径和网盘同步路径凭空多一级。
> 多用户部署（`_owner` 不是 `default`）时仍会保留该层，避免不同账号互相覆盖。

默认值：视频为 `视频/avTitle`，图文/文字动态为 `动态/avTitle`。
变量值里的 `\ / : * ? " < > | # % &`、控制字符、emoji 都会被清理
（emoji 统一替换为 `[emoji]`），避免 Windows/网盘拒绝创建文件。

### 获取 SESSDATA

浏览器登录 B站 → F12 → Application → Cookies → 复制 `SESSDATA` 的值，
在界面右上角设置中粘贴即可。

### 扫码登录（推荐）

1. 界面右上角设置 → 账号设置 → 点击 **扫码登录**。
2. 弹窗显示二维码，用 **B站 App** 扫码并确认。
3. 成功后后端从扫码返回中提取 `SESSDATA` 纯值写入配置，无需手工粘贴。

二维码有效期 180 秒，过期后点「刷新二维码」。后端用 `qrcode` 库生成 PNG（依赖 `Pillow`）。

## 网盘同步

下载完成后自动同步到百度网盘，由本项目自带的 `blblbdy`（见 `blbl/blblbdy.py`）上传，
失败不影响主服务。

> **传输层不是 bypy。** bypy 的分片上传调用的是已废弃的 `/rest/2.0/pcs/file` 端点且缺
> `uploadid`，百度一律返回 `31064 file is not authorized`，被它误报成
> `Slice MD5 mismatch`，结果大于 20MB 的视频永远传不上去。`blblbdy` 按百度现行
> xpan 协议重写（precreate → superfile2 → create），实测 4–6MB/s，任意大小都能传。

同步状态落 `sync_files` 表，重启不丢；失败的按 5min→10min→20min…（上限 24h）指数退避重试，
不会永久封杀。

**首次使用需要授权**（OAuth 设备码，`redirect_uri=oob`）：

1. 设置 → 百度网盘同步 → 「打开授权页」，在浏览器里登录百度账号。
2. 复制页面给出的授权码，粘贴回弹窗提交。
3. token 落在程序目录下 `.blblbdy_token.json`（权限 600），之后自动免授权。

要换账号请点「更换账号」——它会**真正删除**旧凭据（`POST /api/sync/reset_auth`），
再走一遍授权流程。

| 同步设置 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `false` | 总开关，默认关闭避免刚部署就刷网盘 |
| `remote_dir` | `bilibili` | 相对应用根目录的目标目录（只存相对路径，见下） |
| `interval_seconds` | `60` | 扫描间隔，最小 `15` |
| `settle_seconds` | `300` | 文件最后修改后至少等这么久才上传，避免传半成品 |
| `upload_timeout` | `600` | 单文件上传超时（秒，上限 `600`） |
| `on_dup` | `overwrite` | 远端同名文件：`overwrite` / `skip`（内容变了会自动强制覆盖） |
| `delete_local` | `false` | 上传成功后删除本地文件 |
| `local_retention_days` | `7` | 配合上一项：按「上传完成时间」保留 N 天才删，`0`=传完立即删 |
| `exclude_suffixes` | `.m4s .part .tmp …` | 不参与同步的扩展名 |
| `app_dir_name` | `bypy` | 应用目录名：远端路径为 `/apps/<app_dir_name>`（默认沿用历史数据） |

> **`remote_dir` 只能写相对路径。** 百度网盘的应用只能操作 `/apps/<app_dir_name>` 这一个
> 应用目录：填 `bilibili` 实际就是 `/apps/bypy/bilibili`；若填 `/apps/bypy/bilibili`
> 程序会自动剥掉前缀，避免拼成 `/apps/bypy/apps/bypy/bilibili`。

授权使用你自己的百度应用（AppKey / SecretKey），配置在程序目录下 `.baidu_app.json`
（权限 600，不入库）；也可用环境变量 `BILI_DL_BAIDU_KEY` / `BILI_DL_BAIDU_SECRET` 覆盖。

删除本地只作用于下载**子目录**内的文件，根目录顶层文件不动；上传期间被你改过的文件会
跳过不删（二次 stat 比对 size/mtime）。

## 功能

- 按 UP主下载全部投稿视频（支持多 P、充电专属标记）
- 下载图文 / 文字动态（含图片与表情还原），转发动态自动解析原内容
- 稍后再看 / 收藏夹下载
- 自定义命名模板（文件夹 / 文件名）
- 自动化定时监控下载，结束后可推送 webhook / Server酱通知
- 下载历史（服务端分页，可去重、可按 UP 过滤，支持按标题 / UP名 / UID / BV号搜索）
- 直播录制：监控 UP 开播自动用 ffmpeg 录制，支持手动开始/停止，分段落盘后可自动同步网盘
- 任务队列持久化：进程重启后未完成任务自动重新排队
- 下载失败按错误类型自动重试（仅可恢复错误），速度 / 进度实时展示
- 扫码登录：B站 App 扫二维码一键登录，免手动复制 Cookie
- 单用户登录鉴权（无注册、无多账号，全部数据只有一份）

可下载的动态类型：`投稿视频`、`动态视频`、`充电专属`、`图文`、`文字`、`转发`、
`联合投稿`、`未知`。与前端 TAB 筛选共用同一份分类定义。

## HTTP API 速查

完整实现见 `server.py` 的 `GET_ROUTES` / `POST_ROUTES`。

**鉴权规则**（三步）：

1. 非 `/api/` 路径（网页与静态资源）直接放行。
2. `/api/health`、`/api/login`、`/api/me` 免令牌。
3. 其余 `/api/` 需令牌：请求头 `X-Access-Token`、查询串 `?token=` 或 `bili_token` cookie。
   令牌由库内账号口令 HMAC 派生，**改密码即刻作废旧令牌**。

其中标记为「需 B站 登录」的接口（搜索 / 视频 / 动态 / 下载 / 稍后再看 / 收藏夹等）
还要求已配置 `sessdata`，否则返回 `412` + `need_bili_login`。
POST 另有同源校验（`Origin` / `Referer` / `Sec-Fetch-Site`），防 CSRF。

**GET**

| 端点 | 作用 |
| --- | --- |
| `/api/health` | 健康探针，匿名可访问，只报存活 |
| `/api/me` | 本次请求是否已通过鉴权（前端据此决定弹不弹登录框） |
| `/api/search` | 搜索 UP主（用户 + 视频 + 动态首屏） |
| `/api/videos` | 视频分页列表 |
| `/api/dynamics` | 动态分页 + 类型筛选 |
| `/api/status` | 所有下载任务状态（前端轮询，不含敏感 params） |
| `/api/history` | 下载历史。带 `page`/`page_size` 返回分页对象，不带则维持旧的裸数组；`keyword` 可按标题 / UP名 / UID / BV号模糊搜索 |
| `/api/history/keys` | 只返回 `{data-dyid, bvid}` 两列，供首屏标记「已下载」 |
| `/api/config` | 当前配置（脱敏，不返回明文 SESSDATA 与登录凭据） |
| `/api/check_cookie` | 校验登录态 |
| `/api/up_card` | 按 UID 取 UP 主头像/昵称（免 SESSDATA，用于头像兜底） |
| `/api/self` | 当前 B站 登录用户信息 |
| `/api/watchlater` | 稍后再看 |
| `/api/favorites` | 收藏夹列表（含各自资源） |
| `/api/video_pages` | 单个视频的分 P 列表 |
| `/api/video_page_counts` | 批量分 P 计数（决定是否显示「分P」按钮） |
| `/api/video_infos` | 按 `bvids=a,b,c` 批量取视频信息（标题/时长/分P数） |
| `/api/auto/log` | 自动化监控实时日志（增量轮询） |
| `/api/logs/download` | 下载后端日志文件（最多 8MB） |
| `/api/qr/status` | 二维码剩余有效期与最近状态 |
| `/api/sync/status` | 网盘同步状态、计数、最近记录 |
| `/api/sync/log` | 网盘同步实时日志（增量轮询） |
| `/api/sync/log/export` | 导出网盘同步日志全文 |
| `/api/sync/auth_url` | 生成百度网盘授权链接 |
| `/api/live/status` | 直播录制状态（会话列表、分段、统计） |
| `/api/live/log` | 直播录制实时日志（增量轮询） |

**POST**

| 端点 | 作用 |
| --- | --- |
| `/api/login` | 账号口令登录，成功返回令牌（免令牌，有失败节流） |
| `/api/logout` | 登出（前端清本地令牌即可） |
| `/api/change_password` | 修改账号/口令，返回新令牌（旧令牌立即失效） |
| `/api/download/video` | 提交视频下载 |
| `/api/download/dynamic` | 提交动态下载 |
| `/api/download/cancel` | 取消任务 |
| `/api/download/retry` | 重试失败/已取消的任务 |
| `/api/tasks/clear` | 清理任务列表（**只清已结束的**，进行中的永不删除） |
| `/api/config` | 保存配置（受键白名单与下载目录边界校验） |
| `/api/check_cookie` | 校验登录态 |
| `/api/history/clear` | 清空历史（可按 `uid` 只清某个 UP） |
| `/api/history/remove` | 删除单条历史 |
| `/api/auto/check` | 手动触发一次监控检查（5 秒节流） |
| `/api/auto/status` | 监控 UP主 的新内容状态 |
| `/api/qr/generate` | 生成登录二维码（返回 base64 PNG + key） |
| `/api/qr/poll` | 轮询扫码状态 |
| `/api/sync/config` | 保存网盘同步设置 |
| `/api/sync/scan` | 立即扫描一轮（不受 `enabled` 限制） |
| `/api/sync/auth_code` | 提交百度网盘授权码 |
| `/api/sync/reset_failed` | 重置失败记录，让它们立即重新进入队列 |
| `/api/sync/reset_auth` | 取消网盘授权（删除本地凭据） |
| `/api/live/start` | 对指定直播间开始录制 |
| `/api/live/stop` | 停止录制（先发 `q` 让 ffmpeg 正常收尾） |
| `/api/live/config` | 保存直播录制设置 |

## 自动化监控

在设置中填入要监控的 UP主（`auto_uids`）并开启 `auto_schedule_enabled`，程序会按
`auto_interval` 秒间隔自动检查新投稿 / 动态并下载。

几个设计细节值得知道：

- 监控走**内部 HTTP 自调用**复用下载队列，因此服务必须监听在本机可访问的地址。
- **未配置 SESSDATA 时直接跳过检查**：匿名请求 B站 基本回 412，定时任务一天几百次
  只会把出口 IP 的风控分刷上去，还什么都查不到。
- 按批次往前翻，遇到「整批都比截止日期老」或「整批都已下载」即停，不做无谓空扫。
- 连续失败达 3 次的 UP 会进入冷却（`auto_cooldown_minutes`），避免被风控时全量狂打。

## 直播录制

监控列表里的 UP 开播后自动用 `ffmpeg` 录制，也可以手动对某个直播间开始/停止。
录制文件落在 `live_record_dir`（默认 `<下载根>/live/<UP昵称>/`），
录完的文件与普通下载一样参与网盘同步。

前置条件：

- 服务器装有 `ffmpeg`（`which ffmpeg` 能查到即可）
- 已设置有效的 `SESSDATA`（未登录拿不到直播流地址）

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `live_record_enabled` | `false` | 自动录制总开关（开启后监控 UP 开播即录） |
| `live_qn` | `10000` | 画质：`10000` 原画 / `400` 蓝光 / `250` 超清 / `150` 高清 |
| `live_segment_minutes` | `30` | 分段时长（分钟），`0` = 不分段 |
| `live_reconnect_delay` | `30` | 断流后重试间隔（秒） |
| `live_max_retry` | `10` | 连续重试上限，超过即结束该场会话 |

相关接口：`GET /api/live/status`、`GET /api/live/log`、`POST /api/live/start`、
`POST /api/live/stop`、`POST /api/live/config`。

> 停止录制会先向 `ffmpeg` 的 stdin 发 `q` 让它正常收尾再退出。直接 kill 会让
> flv 缺少收尾信息，产出的文件 `duration=0`、播放器打不开。

## 常见问题

**Q：为什么需要 SESSDATA？**
A：未登录时 B站 限制画质最高 480P；填入后可解锁更高画质，也能读到充电专属以外的
完整动态。

**Q：下载很慢或频繁失败？**
A：先看任务面板的**错误码徽章**（悬停看原始异常）：

| 错误码 | 含义与处理 |
| --- | --- |
| `HTTP 412` / `BILI -352` / `BLOCKED_HTML` | 风控拦截。会按 30/60/120 秒自动退避重试；持续出现请降并发、加代理或稍等 |
| `CURL 7` | CDN 节点不可达（多见于 `mcdn:8082` 被网络拦截）。程序会优先选 `upos` 节点并自动换源 |
| `HTTP 403` / `PAY` | 需大会员 / 付费专享 / 区域限制，重试无用 |
| `NOPAGE` | 视频信息不完整（分P缺 `cid`）或指定分P不存在 |
| `FFMPEG` | 音视频合并失败。确认 ffmpeg 已装且 `ffmpeg_timeout` 够大 |
| `TEMPLATE` | 命名模板语法错误 |

**Q：任务显示成功但目录是空的？**
A：本问题已修复——早期版本在分P全部缺 `cid` 时会误报「下载完成：共 0 个分P」
并写入历史，导致之后再也提交不了。现在这种情况会明确报 `NOPAGE` 失败，
不会写历史。若仍遇到，请确认代码已更新。

**Q：如何备份我的数据？**
A：保留 `downloads/`、`data/`、`logs/`（配置与历史都在 `data/` 里）。

**Q：忘记面板密码了？**
A：口令只存哈希、无法反查，只能按上文「配置」一节重置后重启。

## 安全须知

- **切勿提交 `data/`**：含登录态（SESSDATA）、面板口令哈希与全部下载记录。
  本仓库用白名单模式 `.gitignore`，只放行代码文件。
- 服务器**不向前端返回明文 SESSDATA**（`/api/config`、`/api/check_cookie` 仅告知是否已设置）。
- 下载队列（`download_queue`）落库时**剔除凭据字段**，凭据只存在于 `app_config`。
- 公网部署必须显式设 `BILI_DL_AUTH=on`，否则登录门形同虚设。
- 登录失败按来源 IP 节流（5 次后指数退避），反代务必下发真实 IP。
- 下载目录有边界校验（realpath 必须落在允许的根内），防止登录后被指到任意路径写入。
- 通知 Webhook 拒绝内网/回环地址，避免配置项变成 SSRF 通道。

## 许可证

本项目以 [Apache License 2.0](LICENSE) 发布。

```
Copyright 2026 mmmmmmmmmn8023/Bilibili-Downloader

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
    http://www.apache.org/licenses/LICENSE-2.0
```
