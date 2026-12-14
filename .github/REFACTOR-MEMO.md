# 重构备忘录：server.py 与 blbl/bilibili.py

> 状态：**未开工，仅规划**。本文只记录分析与步骤，不代表任何代码已改动。
> 生成时间：2026-12-14。所有行号基于提交 `4f77777`。

---

## 一、现状（实测数据，非估算）

| 文件 | 总行数 | 最大类 | 类占行数 | 方法数 |
|---|---|---|---|---|
| `server.py` | 4086 | `Handler` | L1837–3872（**2036L**） | 72 |
| `blbl/bilibili.py` | 2992 | `BilibiliAPI` | L652–2923（**2272L**） | 46 |

两个类合计 **4308 行**，占全部 Python 代码（约 1.1 万行）的四成。

### server.py 内部分区（按现有注释分隔）

| 区段 | 行号 | 行数 | 内容 |
|---|---|---|---|
| 配置 | L48–423 | 376 | 端口/鉴权/密码哈希/令牌派生，17 个函数 |
| 日志系统 | L424–466 | 43 | 控制台 + 按天滚动文件 |
| 下载调度 | L467–516 | 50 | 线程池、并发信号量、重活信号量 |
| 扫码登录状态 | L517–603 | 87 | 二维码票据内存态 |
| 下载提交 | L604–762 | 159 | 提交/恢复/下载目录校验 |
| 动态分页缓冲 | L763–1015 | 253 | 按 UID 缓存已拉动态 |
| 自动化下载 | L1016–1535 | 520 | 定时监控、失败退避、webhook |
| 路由表 | L1536–1604 | 69 | `GET_ROUTES`(27) + `POST_ROUTES`(25) |
| **请求处理器** | **L1605–3874** | **2270** | **`Handler` 类** |
| 启动 | L3875–4086 | 212 | `main()` + 脱敏辅助 |

### Handler 的 72 个方法按职责分组

| 分组 | 方法数 | 行数 | 成员 |
|---|---|---|---|
| **bili-query（B站查询）** | 11 | **534** | `_api_search`(188L) `_api_dynamics`(100L) `_api_videos`(68L) `_api_up_card`(50L) 等 |
| **core/http（框架层）** | 20 | **380** | `do_GET` `do_POST` `_dispatch` `_guard` `_serve_static`(100L) `_json` `_read_body` `_client_ip` 等 |
| **config/backup** | 4 | **277** | `_api_backup_import`(96L) `_api_backup_export`(76L) `_api_save_config`(60L) `_api_get_config`(45L) |
| download/task | 6 | 173 | `_api_download_video` `_api_cancel_task` `_api_retry_task` |
| auth | 4 | 127 | `_api_change_password`(76L) `_api_login`(31L) |
| qr | 3 | 103 | `_api_qr_poll`(60L) `_api_qr_generate`(31L) |
| sync | 9 | 73 | `_api_sync_*`（都很小，7–23L） |
| auto | 3 | 70 | `_api_auto_check` `_api_auto_status` |
| misc | 4 | 69 | `_api_status`(41L) `_api_health` `_api_logs_download` |
| history | 3 | 61 | `_api_history`(35L) |
| live | 5 | 57 | `_api_live_*` |
| **合计** | **72** | **1924** | 其余 ~112 行为类文档、空行、常量 |

### BilibiliAPI 的 46 个方法按职责分组

| 分组 | 方法数 | 行数 | 备注 |
|---|---|---|---|
| **下载与合并** | 8 | **727** | `download_video`(211L) `_download_file_impl`(181L) `_merge_av`(85L) |
| **动态解析** | 9 | **467** | `_parse_dynamic`(192L) `fetch_dynamics_batch`(88L) |
| UP主与搜索 | 7 | 319 | `get_user_info`(105L) `search_users`(60L) |
| http 内核 | 7 | 175 | `_get_wbi_keys` `_sign_wbi` `_api_get` `__init__` |
| 登录/二维码 | 4 | 152 | `check_login` `qr_generate` `qr_poll` |
| 收藏/稍后再看 | 2 | 111 | `get_favorites`(79L) |
| 视频元信息 | 5 | 108 | `get_video_infos_batch` 等 |
| 直播/UP卡片 | 2 | 76 | |
| 取流地址 | 2 | 69 | `get_play_url` `_candidate_urls` |

类外还有 23 个函数共 523 行（`_classify_error` 108L、`render_template` 56L、任务状态访问层等）。

---

## 二、为什么难（必须知道的耦合点）

### 1. 模块级可变全局 —— 最大的坑

两个文件里有 **17 个名字被 `global` 声明并在函数里重新绑定**。Python 的 `global` 只作用于**当前模块**的 `__dict__`，一旦把函数搬到另一个文件，`global X` 就会指向新模块里不存在的 `X`，**运行时静默失效**（不报错，但状态不同步）。

`server.py` 中被重新绑定的全局（14 个）：

```
_HEAVY_IO_SEM  _download_executor  _concurrency_sem  _concurrency_sem_value
_auto_busy  _auto_schedule_timer  _auto_log_seq  _last_auto_check_ts
PORT  _AUTH_ENABLED  SYNC  LIVEREC  _EFFECTIVE_HOST  _EFFECTIVE_HOST_FROM_ENV
```

其中 `_auto_schedule_timer` 在 5 处被重新赋值（L1189/1200/1206/1239/1249），`_download_executor` 和 `_concurrency_sem` 各有 2 处。

`bilibili.py` 中被重新绑定的（3 个）：

```
FFMPEG_TIMEOUT  _wbi_keys  _wbi_keys_time
```

**结论：拆文件时，凡是需要跨模块共享且会被重新赋值的状态，必须先收进一个共享状态对象（如 `blbl/state.py` 里的 `class State`），改成 `state.xxx = ...` 的属性赋值，再动函数位置。** 只读的常量不受影响。

### 2. 直接按值导入的模块级对象

`server.py` 从 `blbl.bilibili` 导入了 15 个名字：

```
BilibiliAPI  download_tasks  update_task  sanitize_filename  dyn_folder_type_from_dynamic
DownloadCancelled  cancel_task  is_cancelled  clear_cancel  _classify_error
tasks_lock  get_task  snapshot_tasks  snapshot_tasks_incremental  TASK_ACTIVE_STATUS
```

`download_tasks`（dict）和 `tasks_lock`（Lock）是**按引用**导入的。只要保证它们是同一对象、且永远不重新赋值（目前确实只在定义处赋值一次），迁移后就没问题；但**绝不能**在新模块里重建一个同名 dict。

另外还有 4 处模块级属性访问，容易漏：

```
bilibili.VERIFY_SSL          （3 处）
bilibili.cleanup_finished_tasks
bilibili._redact_error_text
bilibili.set_ffmpeg_timeout
```

### 3. 路由靠字符串反射调用

`_dispatch` 用 `getattr(self, name)(payload)` 分发，路由表里存的是**方法名字符串**：

```python
GET_ROUTES = {"/api/search": "_api_search", ...}   # 27 条
POST_ROUTES = {"/api/download/video": "_api_download_video", ...}  # 25 条
```

72 个方法里有 **54 个**是纯路由入口（内部没有任何地方调用它们）。移动方法到 mixin 时，**方法名一个都不能改**，否则路由表要同步改。

### 4. Handler 内部调用很集中，适合做基类

实测内部调用频次：

```
self._json               被 56 个方法调用   ← 唯一的强依赖
self._require_sync_admin 被 10 个方法调用
self._live_guard         被  5 个方法调用
self._guard / _dispatch / _has_valid_token / _page_arg / _download_owner
self._preflight_check / _client_ip / _check_login_throttle / _login_result  各 2 次
```

**这说明拆分方案很明确：抽一个基类放 `_json`/`_guard`/`_read_body`/`_serve_static`/`_client_ip`/`do_GET`/`do_POST`/`_dispatch`，其余按业务做成 mixin。** 没有 `super()`、没有 `__class__`、没有元类技巧，多继承是安全的。

### 5. 入口路径被外部写死

- `start.bat` 与 README 都指向根目录 `server.py`，**这个文件不能改名、不能移走**
- README 里写了 `data/bili_history.db`、`python server.py` 等，改动要同步文档
- `blbl/__init__.py` 的 `__all__` 列了 5 个模块名，新增模块要补进去

### 6. `.gitignore` 是白名单模式

`/*` 忽略根目录一切，只放行显式列出的文件。**新建任何文件都必须先去 `.gitignore` 加 `!/路径`**，否则 `git status` 完全看不见它——这会导致「代码写了但提交时漏掉，服务器上 ImportError」。

新增模块时要加的行，例如：

```gitignore
!/blbl/state.py
!/blbl/web/
```

注意：`/blbl/*` 的放行规则是逐个列文件名的，**加目录要同时放行目录和其中文件**。

### 7. 发版打包会把新文件带给用户

`.github/workflows/release.yml` 用 `git archive` 打包，只剔除 `start.bat`、`ffmpeg`、`.gitattributes`、`.gitignore`、`.github`。

**所以：如果这份备忘录或任何开发文档提交到仓库根目录，它会被打进用户下载的 zip 里。** 要放文档，建议放在 `.github/` 下（两个包都会自动排除），或者改 workflow 的 `rm -rf` 列表。

---

## 三、目标结构

### 阶段 A：拆 server.py

```
server.py                    # 只留 main() + 组装，目标 ~250 行
blbl/state.py                # ★ 先做：所有可变全局收进来
blbl/web/__init__.py
blbl/web/base.py             # BaseHandler：_json/_guard/_read_body/_client_ip/
                             #   _serve_static/do_GET/do_POST/_dispatch/_preflight_check
blbl/web/routes.py           # GET_ROUTES / POST_ROUTES
blbl/web/auth.py             # 登录、改密、登出、节流（4 方法 127L）
blbl/web/bili_api.py         # 搜索/视频/动态/收藏/稍后再看/UP卡片（11 方法 534L）
blbl/web/download.py         # 下载提交/取消/重试/清空/状态（6 方法 173L）
blbl/web/history.py          # 历史（3 方法 61L）
blbl/web/config.py           # 配置读写 + 备份导入导出（含 2 个 172L 大方法）
blbl/web/live.py             # 直播（5 方法 57L）
blbl/web/sync.py             # 网盘同步（9 方法 73L）
blbl/web/auto.py             # 自动化（3 方法 70L）
blbl/web/qr.py               # 扫码登录（3 方法 103L）
blbl/dynbuf.py               # 动态分页缓冲（L763–1015，253L）
blbl/autodl.py               # 自动化下载后台线程（L1016–1535，520L）
```

`Handler` 最终变成：

```python
class Handler(AuthMixin, BiliQueryMixin, DownloadMixin, HistoryMixin,
              ConfigMixin, LiveMixin, SyncMixin, AutoMixin, QrMixin,
              BaseHandler):
    pass
```

### 阶段 B：拆 bilibili.py

建议**先拆成平级模块**（`blbl/bili_*.py`），把 `blbl/bilibili.py` 保留为**转发层**，这样 `server.py` 的 15 条 import 一行都不用改：

```
blbl/bilibili.py             # 保留：只做 re-export，~60 行
blbl/bili/client.py          # http 内核：__init__/cookies/wbi/_api_get（175L）
blbl/bili/user.py            # 搜索/UP主/空间（319L）
blbl/bili/dynamic.py         # 动态解析（467L）
blbl/bili/video.py           # 视频元信息（108L）
blbl/bili/login.py           # 登录/二维码（152L）
blbl/bili/favorite.py        # 收藏/稍后再看（111L）
blbl/bili/stream.py          # 取流地址（69L）
blbl/bili/downloader.py      # 下载与合并（727L）
blbl/bili/tasks.py           # 任务状态 + 取消（download_tasks/tasks_lock/_cancel_tasks）
blbl/bili/naming.py          # sanitize_filename / render_template
blbl/bili/errors.py          # _classify_error / _redact_error_text / _is_conn_error
blbl/bili/ffmpeg.py          # find_ffmpeg / set_ffmpeg_timeout / FFMPEG_TIMEOUT
```

转发层写法：

```python
# blbl/bilibili.py —— 兼容层，保持所有旧 import 路径可用
from .bili.tasks import (download_tasks, tasks_lock, update_task, get_task,
                         snapshot_tasks, snapshot_tasks_incremental,
                         cleanup_finished_tasks, cancel_task, is_cancelled,
                         clear_cancel, DownloadCancelled, TASK_ACTIVE_STATUS)
from .bili.naming import sanitize_filename, render_template
from .bili.errors import _classify_error, _redact_error_text
from .bili.client import BilibiliAPI
# ...
```

> **关键**：`download_tasks` / `tasks_lock` 必须是 `tasks.py` 里那个**同一个对象**，转发层只 import 不重建。

等阶段 B 稳定运行一段时间后，再决定要不要把 `blbl/bilibili.py` 换成 `blbl/bilibili/` 包（届时需删除旧文件，改动面更大，收益不高，**可以先不做**）。

---

## 四、安全网（没有测试，得自己造）

项目零测试，所以重构期间唯一能依靠的是**行为快照对比**。开工前必须先做这个，否则等于闭眼改。

### 4.1 建一个 API 快照脚本（一次性，约 80 行）

```
tools/api_snapshot.py
  1. 用临时目录做 BILI_DL_DATA_DIR（不碰真实 data/）
  2. 起服务，登录拿 token
  3. 依次请求所有 GET 路由 + 只读类 POST 路由
  4. 记录 (状态码, 响应体 JSON 的键集合, 关键字段类型)
  5. 输出 snapshot.json
```

改完代码再跑一次，`diff` 两份 snapshot。**字段结构变了就是破功**，值可以不同（时间戳、随机数要排除）。

注意：`/api/search`、`/api/dynamics` 这类要打真实 B 站接口的，无 SESSDATA 时会走错误分支——这恰好也能覆盖错误路径，**保留它，不要跳过**。

### 4.2 每次改动后的固定动作

```bash
cd /root/BLBLD

# 1) 语法与导入
./.venv/bin/python -m compileall -q server.py blbl/
./.venv/bin/python -c 'import server; print("import ok")'

# 2) 真实起服务 + 健康检查
BILI_DL_PORT=18001 BILI_DL_DATA_DIR=/tmp/blbl-test-data \
  ./.venv/bin/python -u server.py > /tmp/srv.log 2>&1 &
sleep 3 && curl -sS http://127.0.0.1:18001/api/health

# 3) 路由数量核对（GET 27 + POST 25 = 52，必须恒等于这个数）
./.venv/bin/python -c "import ast; t=ast.parse(open('server.py').read()); d={n.targets[0].id:n for n in t.body if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id in ('GET_ROUTES','POST_ROUTES')}; print(sum(len(n.value.keys) for n in d.values()))"

# 4) 快照对比
./.venv/bin/python tools/api_snapshot.py > /tmp/after.json && diff /tmp/before.json /tmp/after.json

# 5) 收尾
kill %1
```

### 4.3 每次提交的粒度

**一次提交只搬一组方法，且必须能独立回滚。** 建议提交信息格式：

```
refactor(web): 抽出 BaseHandler，路由表移入 web/routes.py
refactor(bili): 下载与合并拆入 bili/downloader.py
```

不要出现「重构 server.py」这种一次几千行的提交——出问题时无法二分定位。

---

## 五、执行顺序（每步都可独立停止）

### 阶段 0：准备（不动业务代码）

| # | 动作 | 产出 | 风险 |
|---|---|---|---|
| 0.1 | 写 `tools/api_snapshot.py`，跑出基线 `before.json` | 基线快照 | 无 |
| 0.2 | `.gitignore` 加放行规则 | 白名单更新 | 无 |
| 0.3 | 打 tag `refactor-baseline` 作为回滚锚点 | git tag | 无 |

### 阶段 A：拆 server.py（建议分 8 次提交）

| # | 动作 | 涉及行数 | 风险 |
|---|---|---|---|
| A.1 | 建 `blbl/state.py`，把 14 个可变全局收进 `State` 对象，**原地改赋值方式，不动位置** | 小 | **中**（全局语义，最易出错，单独提交验证） |
| A.2 | 抽出 `blbl/web/base.py` 的 `BaseHandler`，`Handler` 改为继承它。**只放真正全局共享的 11 个**：`do_GET` `do_POST` `_dispatch` `_json` `_guard` `_read_body` `_serve_static` `_client_ip` `_check_same_origin` `_preflight_check` `log_message` | ~230L | 低 |
| A.2b | 剩下 9 个归属明确的辅助方法跟着各自的 mixin 走：`_has_valid_token`/`_bili_login_ready`/`_login_result`/`_check_login_throttle`/`_prune_login_fails` → auth；`_live_guard` → live；`_require_sync_admin` → sync；`_page_arg`/`_download_owner` → base | ~150L | 低 |
| A.3 | 路由表移到 `blbl/web/routes.py` | 69L | 低 |
| A.4 | `_api_live_*`(5) + `_api_sync_*`(9) + `_api_qr_*`(3) 三个小 mixin 先试水 | 233L | 低 |
| A.5 | `_api_history_*`(3) + `_api_auto_*`(3) + 备份导出导入(2) 拆出 | 303L | 低 |
| A.6 | 下载/任务类 6 个方法（173L）+ 配置读写 2 个方法（105L）拆出 | 278L | 中 |
| A.7 | **bili-query 11 个方法（534L，最大块）**单独一次 | 534L | 中 |
| A.8 | 动态分页缓冲(253L) + 自动化线程(520L) 提到 `blbl/dynbuf.py` / `blbl/autodl.py` | 773L | **高**（大量全局状态交互） |

### 阶段 B：拆 bilibili.py（建议分 6 次提交）

| # | 动作 | 涉及行数 | 风险 |
|---|---|---|---|
| B.1 | 建 `blbl/bili/` 包，先搬**无状态纯函数**：`naming.py`(86L：`sanitize_filename`+`render_template`) + `errors.py`(131L：`_classify_error`+`_redact_error_text`+`_is_conn_error`) + `ffmpeg.py`(29L：`find_ffmpeg`+`set_ffmpeg_timeout`) | 246L | 低 |
| B.2 | `tasks.py`：任务状态与取消机制（`download_tasks`/`tasks_lock`/`_cancel_tasks` 三个全局一起搬） | 130L | **中**（对象同一性） |
| B.3 | `client.py`：`BilibiliAPI` 的 http 内核 7 个方法（`_wbi_keys` 全局跟着走） | 175L | **中**（wbi 缓存全局） |
| B.4 | 其余方法按组搬：user(319L) / dynamic(467L) / video(108L) / login(152L) / favorite(111L) / stream(69L) + 直播与UP卡片(76L) | 1302L | 低（都是实例方法，靠 mixin 拼回） |
| B.5 | `downloader.py`：下载与合并 8 个方法（727L，最大块） | 727L | 中 |
| B.6 | `blbl/bilibili.py` 收敛为纯转发层，验证 15 条 import 全部可用 | 60L | 低 |

`BilibiliAPI` 拆法同样用 mixin：

```python
class BilibiliAPI(DownloadMixin, DynamicMixin, UserMixin, VideoMixin,
                 LoginMixin, FavoriteMixin, StreamMixin, ClientBase):
    pass
```

---

## 六、红线（做的时候别碰）

1. **不改 `server.py` 的文件名和位置** —— `start.bat`、README、宝塔面板启动命令都指向它
2. **不改任何 `_api_*` 方法名** —— 路由表用字符串反射调用
3. **`download_tasks` / `tasks_lock` 必须是同一个对象** —— 不能在新模块里重建
4. **跨模块共享的可变状态一律走 `State` 对象** —— 不要靠 `global` 跨文件
5. **每加一个新文件，先改 `.gitignore` 白名单** —— 否则提交时静默丢失
6. **不要把开发文档放仓库根目录** —— 会被 `git archive` 打进用户下载的 zip
7. **一次提交只做一件事** —— 便于 `git bisect`
8. **改完必跑快照对比** —— 没测试，这是唯一的安全网

---

## 七、优先级建议

如果时间有限，**只做这几件，收益最大、风险最低**：

| 优先 | 动作 | 理由 |
|---|---|---|
| ★★★ | 0.1 快照脚本 | 没有它，后面每一步都是赌 |
| ★★★ | A.1 `state.py` | 不解掉全局耦合，A.8 和 B.2/B.3 根本做不了 |
| ★★★ | A.2 + A.3 基类 + 路由表 | 2000 行的类立刻降到 1600 行，且后续拆分才有容器 |
| ★★ | B.1 纯函数外移 | 零风险，`bilibili.py` 直接瘦身 220 行 |
| ★★ | A.4 三个小 mixin | 练手，验证 mixin 方案可行 |
| ★ | A.7 bili-query | 收益大但方法体大，放最后 |
| ★ | B.5 downloader | 727 行，但内部耦合低，纯搬 |

**A.8（动态缓冲 + 自动化线程）风险最高**，建议放到整个重构的最后一轮，且单独占一个完整的时间块。

---

## 八、回滚预案

```bash
# 单个提交回滚
git revert <sha>

# 整轮回滚到基线
git reset --hard refactor-baseline

# 确认线上没坏再删基线 tag
git tag -d refactor-baseline
```

重构期间**保持 main 随时可发布**：每个提交都应能通过阶段 4.2 的全部检查。做不到就说明这一步拆得太大了，继续拆。

---

## 九、本机资源约束（重要，直接影响怎么做）

这台开发机很小，重构时的工具和流程都必须按这个前提设计。

| 项 | 实际 |
|---|---|
| CPU | 2 vCPU（1 物理核 × 2 线程） |
| 内存 | 1.7 GiB 总量，**可用仅约 500 MiB** |
| Swap | 2.0 GiB（尽量别用上，一用就卡死） |
| 磁盘 | 40 GB，剩 25 GB |

### 对重构的直接影响

**1. 快照脚本必须单线程、串行请求**

`tools/api_snapshot.py` 里**不要用线程池并发打接口**。这台机器只有 1 个物理核，并发只会让上下文切换更慢，还会让被测服务自己（`ThreadingHTTPServer`）和测试脚本抢 CPU，导致超时误判。串行 + `timeout=10` 足够，52 个路由跑完约 30 秒。

**2. 不要同时跑多个 python 进程**

`compileall` + 起服务 + 跑快照，这三步**串行执行**，不要 `&` 并行。1.7 GiB 里已经常驻着面板（BT-Panel ~100 MB）和 node 进程（~480 MB），再叠几个 python 很容易触发 OOM Killer。

**3. 服务起停要干净**

每次验证完必须 `kill` 掉测试服务进程，别留在后台。检查残留：

```bash
pgrep -af 'python.*server.py'   # 应该没有输出
```

**4. 别在机器上装重东西**

- 不要装 `pytest` 全家桶（项目本来也不做测试）
- 不要装 IDE / LSP / 代码索引工具
- `curl_cffi` 的 wheel 已经是预编译的，不需要 gcc；**如果哪天 pip 开始编译源码，立刻停下**——2 vCPU 编译会跑满很久

**5. 大文件操作注意**

- `git clone` / `git fetch` 已经在最初卡过一次（TLS 中断），网络本身不稳；`fetch --unshallow` 要跑几十秒，**别和其他任务同时进行**
- 不要用 `grep -r` 扫整个项目，用 `rg`（已装）或按文件精确读

**6. 本次已实测的基线**

```
loadavg 0.38 / 4.27 / 4.05   ← 5 分钟负载曾到 4+，说明前面跑过重活
Mem used 1247 MiB / available 488 MiB
```

重构期间建议每做完一步看一眼 `cat /proc/loadavg`，**1 分钟负载持续 > 2 就先停手**，等它降下来。

