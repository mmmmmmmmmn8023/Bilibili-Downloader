# B站下载器

B站 视频 / 动态下载工具。搜索 UP主即可批量下载投稿视频与图文动态，支持自动化定时监控、下载历史记录与自定义命名。

![License](https://img.shields.io/badge/license-Apache%202.0-blue) ![Python](https://img.shields.io/badge/python-3.13%2B-blue) ![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)

> **注意**：本分支为**本地单机工具**，默认仅监听 `127.0.0.1`（本机），不对外暴露。

## 功能

- 按 UP主下载全部投稿视频（支持多 P、充电专属标记）
- 下载图文 / 文字动态（含图片）
- 转发动态自动解析原内容
- 稍后再看 / 收藏夹下载
- 自定义命名模板（文件夹 / 文件名）
- 自动化定时监控下载
- 下载历史记录（按 UP主 分组，可去重）
- 下载失败自动重试、速度 / 进度展示
- **扫码登录**：B站 App 扫二维码一键登录，免手动复制 Cookie

## 快速开始

### Windows（推荐）

双击 `start.bat` 即可，**不需要预装 Python**：

1. 自动探测可用的 Python 3.10+：PATH 中的 `python`/`py`（会实际执行版本检查，商店占位符会被跳过）→ 常见安装目录 → 注册表；
2. 一个都找不到时，自动下载官方安装包（华为云 / 阿里云 / npmmirror 镜像，约 30MB）静默安装到 `%LOCALAPPDATA%\BiliDownloader\python`，**只装当前用户、不需要管理员权限**；
3. 首次运行自动创建 `.venv` 并安装依赖（默认走清华 PyPI 镜像，失败自动回退官方源）；
4. 启动服务并打开 `http://localhost:8000`。

想跳过自动安装：先自行安装 Python 3.10+（安装时勾选 “Add python.exe to PATH”），再双击 `start.bat`。

### 手动运行

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python server.py
# 浏览器访问 http://localhost:8000
```

端口默认 8000，被占用时可换：设环境变量 `BILI_DL_PORT=8080`，或改 `config.json` 里的 `port`。


FFmpeg 已内置在 `ffmpeg/` 目录（Windows）。其它平台会从系统 `PATH` 自动查找 `ffmpeg`，或自行安装：`apt install ffmpeg` / `brew install ffmpeg`。

> 只想下载图文动态时可以不装 FFmpeg：音频视频合并才需要它。

## 配置

首次启动会生成 `config.json`（若不存在）。所有配置项均存于该文件。

| 配置项                                       | 说明                                                        |
| ----------------------------------------- | --------------------------------------------------------- |
| `sessdata`                                | B站 登录态 Cookie。**请勿提交到任何公开仓库**，泄露等同账号被盗                    |
| `download_dir`                            | 下载根目录，留空则用内置 `downloads/`                                 |
| `folder_template` / `file_template`       | 文件夹 / 文件名命名模板                                             |
| `qn`                                      | 画质档位（如 `127`=蓝光 1080P）                                    |
| `max_duration`                            | 单条视频最大时长（分钟，超出跳过）                                         |
| `download_threads`                        | 单文件下载线程数                                                  |
| `auto_uids`                               | 自动化监控的 UP主 列表                                             |
| `auto_schedule_enabled` / `auto_interval` | 定时检查开关与间隔（秒）                                              |
| `proxy` / `speed_limit`                   | 下载代理 / 限速（KB/s）                                           |
| `insecure_tls`                            | 默认 `true`（不校验 TLS 证书，兼容代理 / 抓包）；在不受信任网络建议设 `false` 开启严格校验 |
| `host`                                    | 监听地址，默认 `127.0.0.1`（本机），不对外暴露                       |

### 获取 SESSDATA

浏览器登录 B站 → F12 → Application → Cookies → 复制 `SESSDATA` 的值，在界面右上角设置中粘贴即可（无 Cookie 时画质限制 480P）。

### 扫码登录（推荐）

不想手动复制 Cookie？可以用扫码登录：

1. 打开界面右上角设置 → 设置 SESSDATA（Cookie）→ 点击 **📱 扫码登录**。
2. 弹窗显示二维码，**用 B站 App 扫一扫** 并确认登录。
3. 登录成功后，后端从扫码返回中提取 `SESSDATA` 纯值并写入 `config.json` 的 `sessdata` 字段（与手动粘贴等效），无需任何手动粘贴。

二维码有效期 180 秒，过期后点击「刷新二维码」重新获取即可。后端用 `qrcode` 库生成 PNG 图片（依赖 `Pillow`），前端直接展示，无额外前端依赖。

> 扫码登录与手动粘贴 SESSDATA 等效：两者都只把 `SESSDATA` 纯值（不含 `SESSDATA=` 前缀）存入 `config.json` 的 `sessdata` 字段。

## 目录结构

```
server.py             HTTP 服务 / 历史存储 / 前端 API
bilibili.py           B站 API 调用与下载逻辑
static/               前端页面（index.html / app.js）
ffmpeg/               内置 FFmpeg（Windows）
start.bat             Windows 一键启动
requirements.txt      依赖（curl_cffi / qrcode / Pillow）
config.json           运行配置（自动生成，勿提交）
bili_history.db*       下载历史（SQLite，自动生成，勿提交）
logs/                 运行日志（自动生成）
```

## HTTP API 速查

前端通过以下接口与后端交互，完整实现见 `server.py`。

**GET**

| 端点                       | 作用                      |
| ------------------------ | ----------------------- |
| `/api/search`            | 搜索 UP主（用户 + 视频 + 动态首屏）  |
| `/api/videos`            | 视频分页列表                  |
| `/api/dynamics`          | 动态分页 + 类型筛选             |
| `/api/status`            | 所有下载任务状态（前端轮询）          |
| `/api/history`           | 下载历史                    |
| `/api/config`            | 当前配置（脱敏，不返回明文 SESSDATA） |
| `/api/check_cookie`      | 校验登录态                   |
| `/api/self`              | 当前登录用户信息                |
| `/api/watchlater`        | 稍后再看                    |
| `/api/favorites`         | 收藏夹                     |
| `/api/video_pages`       | 分 P 列表                  |
| `/api/video_page_counts` | 批量分 P 计数                |
| `/api/auto/log`          | 自动化监控日志                 |
| `/api/logs/download`     | 下载日志文件                  |

**POST**

| 端点                      | 作用           |
| ----------------------- | ------------ |
| `/api/download/video`   | 提交视频下载       |
| `/api/download/dynamic` | 提交动态下载       |
| `/api/config`           | 保存配置         |
| `/api/check_cookie`     | 校验登录态        |
| `/api/history/clear`    | 清空历史         |
| `/api/history/remove`   | 删除单条历史       |
| `/api/auto/check`       | 手动触发监控检查     |
| `/api/auto/status`      | 监控 UP主 新内容状态 |
| `/api/download/cancel`  | 取消任务         |
| `/api/download/retry`   | 重试任务         |
| `/api/tasks/clear`      | 清理任务列表       |
| `/api/qr/generate`      | 生成登录二维码（返回 base64 PNG + key） |
| `/api/qr/poll`          | 轮询扫码状态（成功返回完整 Cookie）    |
| `/api/qr/status`        | 查询二维码剩余有效期与状态          |

## 自动化监控

在设置中填入要监控的 UP主（`auto_uids`）并开启 `auto_schedule_enabled`，程序会按 `auto_interval` 秒间隔自动检查新投稿 / 动态并下载。监控通过内部 HTTP 自调用复用下载队列，因此服务必须监听在本机可访问的地址。

## 安全须知

- **切勿提交 `config.json` 与 `bili_history.db*`**：两者均含隐私（登录态 / 下载记录），已写入 `.gitignore`。
- 服务器**不向前端返回明文 SESSDATA**（`/api/config`、`/api/check_cookie` 仅告知是否已设置）。
- 默认仅本机访问；若需局域网共享，请知悉风险并自行配置防火墙。

## 常见问题

**Q：为什么需要 SESSDATA？**  
A：未登录时 B站 限制画质最高 480P；填入 SESSDATA 后可解锁更高画质。

**Q：下载很慢或频繁失败？**  
A：检查代理（`proxy`）与限速（`speed_limit`）设置；批量请求已内置限流（约 0.3s/请求）与重试退避，触发风控（错误码 -412 / -352）时会自动重试。

**Q：如何备份我的数据？**  
A：保留 `downloads/`、`config.json`、`bili_history.db*`、`logs/` 即可。`config.json` 与 `bili_history.db*` 已纳入 `.gitignore`，请勿误提交。

## 许可证

本项目以 [Apache License 2.0](LICENSE) 发布。

```
Copyright 2026 mmmmmmmmmn8023/Bilibili-Downloader

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
    http://www.apache.org/licenses/LICENSE-2.0
```

---

# 部署版附录（仅 `develop/feature` 分支）

> 本节以上内容与 `main` 分支**逐字一致**，请勿在此之上修改。
> 这样 `main` 的任何改动都能自动合并进来，而不会在 `README.md` 上产生冲突。
> 部署版需要补充的内容一律**追加到本节之后**。

本分支（`develop/feature`）在 `main` 的单机版之上加了服务器部署能力：Docker + Caddy
反向代理、对外 HTTPS、应用内账号体系（网页注册/登录，按账号隔离配置与历史）、
下载完成后自动同步到百度网盘。

`server.py` 只监听容器内部的 `8000`，公网流量只能经 Caddy 进入。

- 功能上多一项：**网盘自动同步**（bypy，默认保留本地）
- 部署与运维（HTTPS、域名、账号、升级、备份、systemd、cron 自动更新）：
  见 **[DEPLOY.md](DEPLOY.md)**
- 安全要点与常见问题同样在 `DEPLOY.md`，本附录不再重复

## ⚠️ 本节覆盖上文（本分支必读）

上文与 `main` 逐字一致，描述的是**本地单机版**。在本分支（服务器版）上，以下几点**以上文为准会出错**：

| 上文写的 | 本分支实际情况 |
| --- | --- |
| 顶部「本分支为本地单机工具，仅监听 `127.0.0.1`」 | **不适用**。本分支对外提供 HTTPS，`BIND_HOST=0.0.0.0`，靠 Caddy 反代 + 应用内账号鉴权保护 |
| 徽章 `platform-Windows` | 指本地版。本分支运行在 Linux 容器（Docker） |
| 「快速开始」双击 `start.bat` | **本分支无 `start.bat`**（同步工作流会自动移除）。部署见 [DEPLOY.md](DEPLOY.md) |
| 「FFmpeg 已内置在 `ffmpeg/` 目录」 | **本分支无内置 FFmpeg**（同步工作流会自动移除）。镜像内用 `apt install ffmpeg`，代码经 `PATH` 回退查找 |
| 目录结构里的 `ffmpeg/`、`start.bat` | 同上，本分支没有这两个文件 |
| 数据库 `bili_history.db*`（根目录） | 已迁至 **`data/bili_history.db`**（整目录挂载，保住 WAL 的 `-wal`/`-shm`）。备份/迁移请拷 `data/` |
| 配置 `config.json`（扁平） | 本分支按账号分键：`{"default": {...}, "用户名": {...}}` |
| `insecure_tls` 默认 `true` | 本分支默认 **`false`**（默认校验 TLS） |
| 「默认仅本机访问」安全须知 | 本分支是公网服务，安全要点见 DEPLOY.md 第六节 |

> 这些文件（`start.bat`、`ffmpeg/ffmpeg.exe`、`ARCHITECTURE.md`）由 `.github/workflows/sync-from-main.yml`
> 在每次 `main` → 本分支同步时自动删除，因此 `main` 上的改动不会把它们带进来。
