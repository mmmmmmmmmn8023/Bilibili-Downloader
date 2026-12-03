# 部署指南（公网 + 域名 + 应用内账号鉴权）

本文档说明如何把 Bilibili-Downloader 的**服务器版（`develop/feature` 分支）**部署到一台带公网 IP 的 Linux 服务器，并通过 Caddy 反向代理对外提供 HTTPS 访问。

> **本地单机版（`main` 分支）不看本文档**：它双击 `start.bat` 即可，默认只监听 `127.0.0.1`，没有登录体系、网盘同步和 Docker 部署。

## 目录

- [一、部署架构与更新链路](#一部署架构与更新链路)
- [二、前置条件](#二前置条件)
- [三、首次部署](#三首次部署)
- [四、日常更新（推送即部署）](#四日常更新推送即部署)
- [五、运维命令](#五运维命令)
- [六、安全要点](#六安全要点)
- [七、常见问题（FAQ）](#七常见问题faq)
- [八、持久化数据与目录清理](#八持久化数据与目录清理)
- [九、百度网盘自动同步（可选）](#九百度网盘自动同步可选)
- [十、相关文件](#十相关文件)
- [十一、附录：旧部署方式（cron / systemd）](#十一附录旧部署方式cron--systemd)

---

## 一、部署架构与更新链路

```
浏览器
  │  HTTPS (443)  + 应用内账号鉴权
  ▼
[Caddy 容器]  对外 80/443（80 仅用于证书验证），仅做 HTTPS 反代
  │  反向代理 http://app:8000
  ▼
[app 容器]    仅内部暴露 8000（不映射公网），自建账号体系负责登录
  │
  ▼
持久化卷：downloads / config.json / data（含 bili_history.db） / logs / bypy
```

**代码更新链路（当前唯一在用的方式）**：

```
本地 push develop/feature
  → GitHub Actions：代码质量门禁（py-gate）
  → SSH 登录服务器 → git fetch + reset --hard origin/develop/feature
  → 用仓库内 deploy.sh 覆盖服务器上的 /var/www/deploy-bilibili.sh
  → bash /var/www/deploy-bilibili.sh → 本地 docker compose build + up -d
  → 等待 /api/health 返回 200 视为就绪
```

`main` 分支的改动由 `sync-from-main.yml` 自动合并进 `develop/feature` 再走同一条链路。冲突时工作流会自动 abort 并建 issue，不会把坏代码推上线。

**镜像来源**：本项目**不使用 GHCR**。`app` 镜像由服务器本地 `docker compose build` 基于仓库内 `Dockerfile` 构建。CI 只做质量门禁，不构建镜像。

---

## 二、前置条件

- 一台带**公网 IP** 的 Linux 服务器（x86_64 / aarch64 均可），已安装 **Docker** 与 **Docker Compose v2**
- 一个域名，已将 **A 记录**解析到该服务器公网 IP
- 安全组 / 防火墙已放行 **TCP 80 与 443** 入方向
- 若使用**中国大陆节点**，域名必须已完成 **ICP 备案**，否则 80/443 会被运营商阻断
- 若走自动部署：服务器需装 `git`，并已把 GitHub Actions 用的 **SSH 公钥**写入部署用户的 `~/.ssh/authorized_keys`

---

## 三、首次部署

```bash
# 1. 登录服务器
ssh root@你的服务器公网IP

# 2. 获取项目（默认分支是 main=单机版，必须切到 develop/feature）
git clone https://github.com/mmmmmmmmmn8023/Bilibili-Downloader.git /var/www/Bilibili-Downloader
cd /var/www/Bilibili-Downloader
git checkout develop/feature

# 3. 准备配置（.env 含敏感信息，已被 .gitignore 排除，不会进仓库）
cp .env.example .env
vim .env      # 填 DOMAIN / ADMIN_EMAIL；可选填 ADMIN_USER / ADMIN_PASSWORD 直接指定管理员
```

`.env` 字段说明：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `DOMAIN` | ✅ | 对外域名，需已解析到本机；Caddy 用它自动申请证书 |
| `ADMIN_EMAIL` | ✅ | Let's Encrypt 证书过期通知邮箱 |
| `ADMIN_USER` / `ADMIN_PASSWORD` | 否 | 服务启动时确保该账号存在且为管理员；**忘记密码时改这里重启即可重置**。留空则不自动创建 |

```bash
# 4. 一键部署
chmod +x deploy.sh
./deploy.sh

# 5. 浏览器打开 https://你的域名
#    首次用第 3 步的 ADMIN_USER/ADMIN_PASSWORD 登录；
#    没设管理员就先自行注册账号。登录后到「设置 → Cookie 设置」填 B 站 SESSDATA。
```

`deploy.sh` 自动完成：检查 Docker/Compose → 读 `.env` → 从 `Caddyfile.template` 渲染 `Caddyfile` → 确保挂载文件形态正确（防止 Docker 把文件建成目录）→ `docker compose up -d --build` → 通过 **`GET /api/health`** 轮询健康检查（最多 60 秒，失败则打印日志并以非零码退出，不会"假成功"）。

---

## 四、日常更新（推送即部署）

**常规做法：本地push，什么都不用在服务器上做。**

```bash
# 本地仓库
git checkout develop/feature
git commit -am "..."
git push origin develop/feature
```

推送后关注 GitHub 仓库的 Actions 页面：

- **代码质量检查** —— 语法 + 导入门禁（共用 `.github/actions/py-gate`）
- **同步 main 到 develop/feature** —— 仅在 push `main` 时触发；已含 main 提交时走 no-op
- **部署到服务器** —— 门禁通过后 SSH 执行部署

> **注意**：GitHub 用 `GITHUB_TOKEN` 推送的提交不会自动触发其它 workflow（防递归的硬限制）。所以同步工作流推完 dev 后会显式调用 `gh workflow run deploy.yml` 来触发部署，否则服务器会悄悄停在旧代码。

**服务器侧手动同步**（只在 Actions 不可用时用）：

```bash
cd /var/www/Bilibili-Downloader
git fetch origin develop/feature
git reset --hard origin/develop/feature     # 不用 git pull：远端历史被改写时 pull 会失败
./deploy.sh
```

`git reset --hard` 只影响被 git 跟踪的文件；`config.json`、`data/`、`downloads/`、`logs/`、`bypy/` 均被 `.gitignore` 排除，不会丢。

---

## 五、运维命令

```bash
cd /var/www/Bilibili-Downloader

# 查看日志（应用 + Caddy）
docker compose -f docker-compose.prod.yml logs -f
docker compose -f docker-compose.prod.yml logs -f app
docker compose -f docker-compose.prod.yml logs -f caddy

# 健康探针（等价于 compose 里的 healthcheck）
curl -s http://127.0.0.1:8000/api/health      # {"ok": true}

# 重启 / 停止 / 重新构建
docker compose -f docker-compose.prod.yml restart app
docker compose -f docker-compose.prod.yml down
docker compose -f docker-compose.prod.yml up -d --build

# 查看证书
docker compose -f docker-compose.prod.yml exec caddy caddy list-certificates

# 账号管理：网页内注册/登录；数据存于 data/bili_history.db 的 users 表。
# 忘记管理员密码：改 .env 里的 ADMIN_PASSWORD 后重新 ./deploy.sh。

# 手动授权网盘（网页不可用时）
docker exec -it bilibili-downloader python -m bypy --config-dir /app/.bypy info
```

> **切勿删除 `caddy_data` 卷**，否则证书需重新申请，可能触发 Let's Encrypt 频率限制。

---

## 六、安全要点

- **SESSDATA 是账号凭证**：仅在自己的浏览器会话中填写；服务端存在 `config.json`（按用户名分键），`/api/config` 只回传脱敏值
- **应用内账号密码务必强**：这是公网服务的访问凭证，建议 16 位以上随机串
- **登录门禁**：库里有账号后，除 `/api/me`、`/api/login`、`/api/register`、`/api/logout`、`/api/health` 外的所有 `/api/` 接口都要求登录；匿名访问返回 401
- **端口收敛**：app 容器只 `expose 8000`（内部网络），公网只经 Caddy 的 80/443
- **证书卷 `caddy_data` 不要删**
- **不要手动改服务器上的 `/var/www/deploy-bilibili.sh`**：每次部署都会用仓库内 `deploy.sh` 覆盖它；要改就改仓库里的文件再推

---

## 七、常见问题（FAQ）

**Q：浏览器打不开 / 连接超时？**
- 检查安全组是否放行 80/443；确认域名 A 记录已生效（`ping 你的域名`）
- 大陆未备案域名会被阻断，需完成 ICP 备案或临时改用非标准端口

**Q：部署显示成功但页面还是旧的？**
- 浏览器强刷（Ctrl+F5）；前端资源带版本号 `app.js?v=YYYYMMDD-N`，版本号没变说明部署没走到新代码
- 看 Actions 最后一次「部署到服务器」是否 success；`curl -s http://127.0.0.1:8000/api/health` 确认 app 活着

**Q：健康检查失败（`unhealthy`）？**
- `docker compose -f docker-compose.prod.yml logs --tail=50 app` 看错误
- 新探针是 HTTP `GET /api/health`，端口来源 `BILI_DL_PORT`（默认 8000）；改了端口要同步改 Dockerfile 的 `EXPOSE`、compose 的 healthcheck 和 `Caddyfile.template` 的 `reverse_proxy`

**Q：刷新网页要重新登录？**
- 会话存在 `data/bili_history.db` 的 `sessions` 表，容器重建后仍有效；若被登出，可能是 7 天有效期到期或服务端无法写库（查日志）
- 浏览器同时残留旧的 `sid=` 和新的 `__Host-sid=` 时服务端会逐个校验取有效者；清一次站点 cookie 也可

**Q：证书申请失败（ACME 报错）？**
- Caddy 首次申请需 **80 端口公网可达**；确认 80 未被占用、未被防火墙挡住
- 检查 `ADMIN_EMAIL` 是否填对；频繁重试可能触发频率限制，稍后再试

**Q：想用自己的证书（自有 / 通配符）？**
- 修改 **`Caddyfile.template`**（不是 `Caddyfile`）里的 `tls` 指令，填 `/path/fullchain.pem /path/privkey.pem`，再 `./deploy.sh`
- 原因：`Caddyfile` 每次部署都从模板重新生成，直接改它会被静默覆盖

**Q：可以用 Nginx 代替 Caddy 吗？**
- 可以。任意反代监听 443 并反代到 `http://app:8000` 即可（鉴权由 app 自建账号体系负责，反代层无需额外配置）

**Q：同步工作流报了冲突 issue？**
- 说明 main 和 dev 改了同一文件的同一处。工作流已自动 `git merge --abort`，线上代码没动。手动解决后推 dev 即可，然后把 issue 关掉。

---

## 八、持久化数据与目录清理

**必须保留**（删了会丢数据或服务起不来）：

| 路径 | 内容 |
| --- | --- |
| `config.json` | 所有账号的设置与 SESSDATA（按用户名分键）；容器内挂到 `/app/config.json` |
| `data/bili_history.db` | 下载历史 + users 账号表 + sessions 登录会话表；WAL 的 `-wal`/`-shm` sibling 必须同目录，所以挂的是整个 `data/` 而非单文件 |
| `downloads/` | 下载文件，按用户名/UP 主分目录 |
| `logs/` | `server.log` 及按日期归档 |
| `bypy/` | 网盘授权 token（`bypy.json`）与同步状态（`sync.json`） |
| `.env`、`Caddyfile`、`Caddyfile.template` | 部署配置与渲染产物 |
| `.git/` | 部署的 `git fetch + reset --hard` 依赖它 |

**可安全删除的旧版残留**（程序与部署脚本均零引用）：

- `download_history.json` —— 旧 JSON 历史，早已迁到 SQLite
- `appdata/` —— 旧数据目录；真库在 `data/`，真配置在根目录 `config.json`
- `data/config.json` —— 代码只读根目录 `config.json`（`db.py:59`）
- `config.json.bak.*` / `docker-compose.prod.yml.bak.*` —— 历史备份快照
- 项目**根目录**的 `bili_history.db-wal` / `bili_history.db-shm` —— 旧单文件库迁到 `data/` 后的孤儿 WAL sibling（根目录若无同名 `.db` 本体，这两个就是死文件）

> 另注意区分 `/var/www/bili_history.db`（项目目录**外**，无引用，可删）与 `/var/www/Bilibili-Downloader/bili_history.db`（项目根目录内，`deploy.sh` 有"抢救真库"逻辑，别乱删）。

删之前先备份：

```bash
cd /var/www/Bilibili-Downloader
cp -a config.json config.json.keep
cp -a data/bili_history.db data/bili_history.db.keep
```

---

## 九、百度网盘自动同步（可选）

下载完成的资源可自动上传到百度网盘（基于 [bypy](https://github.com/houtianze/bypy)），默认**保留本地文件**、只做备份。

### 1. 开启

1. 登录网页 → 右上角 ⚙ → **网盘同步**
2. 点「打开授权页」，用**要存文件的百度账号**登录授权；复制授权码粘贴回弹窗点「提交」
3. 填网盘目录（默认 `bilibili`，实际路径 `/apps/bypy/bilibili`）
4. 选重复文件策略：`overwrite`（**默认**，云端始终跟本地一致）/ `skip`（云端保留旧版本）
5. 按需勾选开关：

| 开关 | 作用 |
| --- | --- |
| 启用自动同步 | 后台定时扫描上传 |
| 上传后删除本地文件 | 仅删明确属于某用户下载目录里的文件；共享目录里的文件会跳过 |
| 同步删除网盘端副本 | 本地文件**连续消失满 1 小时**后才删云端对应文件，且只删本程序上传过的；单轮最多 50 个 |

开启后后台按设定间隔（最短 15 秒）扫描下载目录；下载完成时也会立即触发一次扫描，刚落盘的文件会跳过"等待文件稳定"的静默期。

### 2. 状态与排错

- 弹窗内直接显示：bypy 安装/授权状态、已同步/失败/待传/已清理数量、上次扫描结果、最近同步日志（每 5 秒刷新）
- 上传失败按**指数退避**自动重试（5 分钟起，最长 24 小时）；源文件一有变化立即重试，不再"失败 5 次就永久跳过"
- 若想立即重试所有失败项：点弹窗里的「重置失败记录」
- 凭据与配置都在宿主机 `./bypy/`：`bypy.json`（授权 token）、`sync.json`（同步设置）—— **备份或迁移时拷这个目录即可**
- 网页不可用时可手动授权：见第五节运维命令

### 3. 注意事项

- 只同步**下载目录内**的文件；`.m4s`、`.part`、`.tmp`、`.log` 等临时文件已排除
- 文件最后修改后默认要等 300 秒才上传（防止传半截），但下载完成触发的扫描会跳过这个等待
- 单轮扫描有 30 分钟总时限、最多上传 50 个文件，超出的下轮继续；单次上传超时上限 600 秒
- 首次开启会把历史文件一次性补传，建议低峰期开启
- 换服务器/重装后把旧机器的 `bypy/` 目录拷过来即可免重新授权（token 一般 30 天有效）

---

## 十、相关文件

| 文件 | 作用 |
| --- | --- |
| `server.py` / `bilibili.py` / `db.py` / `cloudsync.py` | 应用本体（Dockerfile 只 COPY 这四个 py） |
| `static/` | 前端页面与脚本 |
| `Dockerfile` | 运行镜像：Python 3.13-slim + 系统 ffmpeg，以非 root（UID 10001）运行 |
| `docker-compose.prod.yml` | 生产编排：app 本地构建 + 内部 8000；caddy 反代 80/443 |
| `Caddyfile.template` | Caddy 配置模板，由 `deploy.sh` 渲染出 `Caddyfile` |
| `.env.example` | 配置模板（`DOMAIN` / `ADMIN_EMAIL` / 可选管理员） |
| `deploy.sh` | 一键部署：读 `.env` → 渲染 Caddyfile → `up -d --build` → 健康检查 |
| `deploy/deploy-bilibili.sh` | 仓库内的服务器脚本副本；Actions 会用 `deploy.sh` 覆盖服务器上的同名脚本 |
| `.github/workflows/deploy.yml` | SSH 部署工作流（门禁 → 连服务器 → 重置代码 → 执行部署脚本 → 失败自动回滚） |
| `.github/workflows/sync-from-main.yml` | main → develop/feature 自动合并；冲突则 abort 并建 issue；成功后显式触发部署 |
| `.github/workflows/build.yml` | 独立的代码质量红/绿信号，不参与部署决策 |
| `.github/actions/py-gate/` | 共用的语法 + 导入门禁（三个 workflow 都调它） |
| `.gitignore` | 排除 `config.json`（含 SESSDATA）、数据库、`.env`、`Caddyfile`、`bypy/` 等敏感/运行时文件 |
| `.gitattributes` | 规范行尾：`*.sh` 强制 LF（否则 Linux 执行报 `^M`）、`*.bat` 强制 CRLF |

> **GitHub Actions 所需 Secrets**（`Settings → Secrets and variables → Actions`）：
> - `SSH_HOST` / `SSH_USER`：服务器地址与登录用户（必填）
> - `SSH_PRIVATE_KEY`：部署用 **SSH 私钥**（必填，公钥须预先写入服务器 `authorized_keys`）
> - `SSH_PORT`（选填，默认 22）、`DEPLOY_SCRIPT`（选填，默认 `/var/www/deploy-bilibili.sh`）
>
> 私钥生成：服务器执行 `ssh-keygen -t ed25519`（passphrase 留空），把 `id_ed25519.pub` 追加进 `authorized_keys`，将 `id_ed25519` 全文存入 `SSH_PRIVATE_KEY`。登录用 ssh-agent 注入私钥，不用明文密码。

---

## 十一、附录：旧部署方式（cron / systemd）

> **以下为历史方案，仅供参考。当前实际生效的是 GitHub Actions + SSH（见第一、四节）。**
> 仓库与 main 的同步工作流会自动删除单机版专属文件（`start.bat`、`ARCHITECTURE.md`、`ffmpeg/`），但不会动这些旧部署脚本。

### 1. cron 定时拉取（不再推荐）

早期用 cron 让服务器自己拉代码（公共仓库无需密钥）：

```cron
*/5 * * * * cd /var/www/Bilibili-Downloader && git pull --ff-only origin develop/feature && /var/www/deploy-bilibili.sh >> /var/log/bili-deploy.log 2>&1
```

**为什么不再推荐**：
- 当前部署链路是 Actions 推送触发，cron 与之重复，可能在同一时刻重建容器
- `git pull --ff-only` 在远端历史被 force push 改写时会失败；Actions 链路用的是 `fetch + reset --hard`
- Actions 每次部署会把仓库内 `deploy.sh` 覆盖到 `/var/www/deploy-bilibili.sh`，与这里的手动 `cp` 容易打架

如确需启用，先把上面的 `git pull --ff-only` 换成：

```bash
git fetch origin develop/feature && git reset --hard origin/develop/feature
```

### 2. systemd 开机自启（可选增强）

`restart: unless-stopped` 只在 Docker 已运行时让容器自愈；若服务器重启后 Docker 未设开机启动，可用仓库内模板兜底：

```bash
sudo cp deploy/bilibili-downloader.service /etc/systemd/system/bilibili-downloader.service
# 确认 WorkingDirectory 与部署目录（默认 /var/www/Bilibili-Downloader）一致
sudo systemctl daemon-reload
sudo systemctl enable --now bilibili-downloader
```

单元类型 `oneshot` + `RemainAfterExit`，`After/Requires=docker.service`，只负责开机拉起容器，不参与日常更新。若 Docker 本身已 `systemctl enable docker`，可不用它。

### 3. 相关历史文件

- `deploy/deploy-bilibili.sh`：仓库内的脚本副本，Actions 部署时会被 `cp` 到 `/var/www/` 并覆盖执行
- `deploy/bilibili-downloader.service`：systemd 单元模板
- `download_history.json`、`appdata/`：更早版本的遗留，见第八节清理清单
