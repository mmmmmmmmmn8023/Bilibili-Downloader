# server.py 拆分备忘录

> 专项文档，只讲 `server.py` 怎么拆。
> 数据实测于 `198f9a6`（2026-12-15），与旧版 `REFACTOR-MEMO.md` 的行号有偏移。

---

## 一、当前体量

| 指标 | 数值 |
|---|---|
| 总行数 | **4123** |
| `Handler` 类 | L1847–3909，**2063 行**，**73 个方法**（合计 1950 行） |
| 顶层函数 | 60 个（`Handler` 之外） |
| 路由 | GET 27 条 + POST 25 条 = **52** |
| 模块级可变状态 | 60+ 个赋值，其中 **14 个被 `global` 重新绑定** |

**一个类占了全文件的一半。** 这就是要拆的核心原因。

---

## 二、文件结构（实测区段）

| 区段 | 行号范围 | 行数 | 顶层项 |
|---|---|---|---|
| 配置与鉴权 | L48–423 | 376 | 17 个函数（端口/鉴权/密码哈希/令牌） |
| 日志系统 | L424–466 | 43 | — |
| 下载调度 | L467–516 | 50 | `get_heavy_io_semaphore` 等 |
| 扫码登录状态 | L517–603 | 87 | 5 个函数（并发控制） |
| 下载提交 | L604–762 | 159 | 8 个函数（提交/恢复/目录校验） |
| 动态分页缓冲 | L763–1015 | 253 | 10 个函数 |
| 自动化下载 | L1016–1535 | 520 | 11 个函数（含 195L 的 `_auto_download_up`） |
| 路由表 | L1536–1604 | 69 | `GET_ROUTES` / `POST_ROUTES` |
| **`Handler`** | **L1605–3911** | **2307** | **73 个方法** |
| 启动 | L3912–4123 | 212 | `main()`(144L) + 脱敏辅助 3 个 |

---

## 三、Handler 的 73 个方法按职责分组（实测）

| 分组 | 方法数 | 行数 | 行号范围 | 建议去处 |
|---|---|---|---|---|
| **bili-query** | 11 | **534** | L2177–3779 | `web/bili_api.py` |
| **core/http** | 14 | **317** | L1862–3909 | `web/base.py`（基类） |
| **config/backup** | 4 | **283** | L2995–3280 | `web/config.py` |
| auth | 9 | 187 | L1960–3572 | `web/auth.py` |
| download/task | 6 | 173 | L2536–2823 | `web/download.py` |
| qr | 3 | 103 | L3783–3887 | `web/qr.py` |
| sync | 10 | 90 | L2965–3662 | `web/sync.py` |
| auto | 3 | 70 | L3282–3353 | `web/auto.py` |
| misc | 4 | 69 | L2697–3381 | `web/misc.py` |
| live | 6 | 63 | L2896–2963 | `web/live.py` |
| history | 3 | 61 | L2825–2893 | `web/history.py` |
| **合计** | **73** | **1950** | | |

### 各分组的成员（照抄用）

**bili-query（534L）**
```
_api_search  _api_videos  _api_dynamics  _api_video_pages  _api_video_infos
_api_video_page_counts  _api_up_card  _api_self  _api_watchlater  _api_favorites
_api_check_cookie
```

**core/http（317L）→ 基类**
```
do_GET  do_POST  _dispatch  _json  _guard  _read_body  _serve_static
_client_ip  _check_same_origin  _preflight_check  log_message
_page_arg  _download_owner  _task_bvid
```

**config/backup（283L）**
```
_api_backup_import(96L)  _api_backup_export(76L)  _api_save_config(60L)  _api_get_config(45L)
```

**auth（187L）**
```
_api_change_password(76L)  _api_login(31L)  _api_logout  _api_me
_has_valid_token  _bili_login_ready  _login_result  _check_login_throttle  _prune_login_fails
```

**sync（90L）**
```
_api_sync_status  _api_sync_log  _api_sync_log_export  _api_sync_config  _api_sync_scan
_api_sync_auth_url  _api_sync_auth_code  _api_sync_reset_failed  _api_sync_reset_auth
_require_sync_admin
```

**live（63L）**
```
_api_live_status  _api_live_log  _api_live_start  _api_live_stop  _api_live_config  _live_guard
```

**download/task（173L）**
```
_api_download_video  _api_download_dynamic  _api_cancel_task  _api_retry_task  _api_clear_tasks  _task_bvid
```

**history（61L）**
```
_api_history  _api_history_keys  _api_history_remove  _api_clear_history
```

**auto（70L）/ misc（69L）/ qr（103L）**
```
auto : _api_auto_check  _api_auto_status  _api_auto_log
misc : _api_status(41L)  _api_health  _api_logs_download  _api_clear_history
qr   : _api_qr_generate  _api_qr_poll  _api_qr_status
```

---

## 四、最关键的约束（决定能不能拆）

### 1. 14 个 `global` 变量 —— 头号障碍

这些名字在函数里被 `global` 声明后重新赋值。**Python 的 `global` 只作用于当前模块的 `__dict__`**，函数一旦搬到别的文件，`global X` 会指向新模块里不存在的 `X`，**静默失效**（不报错，但状态不同步）。

| 变量 | `global` 所在行 | 说明 |
|---|---|---|
| `_auto_schedule_timer` | 1182, 1229, 1246 | 3 处，定时器句柄 |
| `_HEAVY_IO_SEM` | 495 | 重 IO 信号量 |
| `_download_executor` | 547 | 线程池 |
| `_concurrency_sem` | 566 | 并发信号量 |
| `_concurrency_sem_value` | 566 | 并发数缓存 |
| `_auto_busy` | 1116 | 自动检查忙标志 |
| `_auto_log_seq` | 1256 | 日志序号 |
| `_last_auto_check_ts` | 3288 | 节流时间戳 |
| `PORT` | 3980 | 端口 |
| `_AUTH_ENABLED` | 3980 | 鉴权开关 |
| `SYNC` | 3980 | 网盘同步实例 |
| `LIVEREC` | 3980 | 录播实例 |
| `_EFFECTIVE_HOST` | 3980 | 实际监听地址 |
| `_EFFECTIVE_HOST_FROM_ENV` | 3980 | 监听来源 |

**解法**：先建 `blbl/state.py`，把这 14 个收进一个对象：

```python
class ServerState:
    def __init__(self):
        self.auto_schedule_timer = None
        self.heavy_io_sem = None
        self.download_executor = None
        self.concurrency_sem = None
        ...
STATE = ServerState()
```

改成 `STATE.xxx = ...` 属性赋值。**属性赋值不受 `global` 限制**，跨模块自然共享。

### 2. 路由表靠字符串反射

```python
def _dispatch(self, routes, payload):
    name = routes.get(urlparse(self.path).path)
    getattr(self, name)(payload)
```

**73 个方法里有 54 个是纯路由入口**（内部没有任何地方调用它们）。方法名一改，路由表就得同步改。**拆分时名字一个都不能动。**

### 3. 基类依赖只有 `_json`

实测内部调用频次：

```
self._json                被 56 个方法调用   ← 唯一强依赖
self._require_sync_admin  被 10 个方法调用
self._live_guard          被  5 个方法调用
self._guard               被  2 个
self._dispatch            被  2 个
self._has_valid_token     被  2 个
self._page_arg            被  2 个
self._download_owner      被  2 个
self._preflight_check     被  2 个
self._client_ip           被  2 个
self._check_login_throttle 被 2 个
self._login_result        被  2 个
```

**结论：mixin 方案可行**。没有 `super()`、没有 `__class__`、没有元类技巧，多继承安全。

### 4. 入口路径被外部写死

- `start.bat` → `python server.py`
- README → `python server.py`
- 宝塔面板启动命令 → `python server.py`

**`server.py` 不能改名、不能移走**，只能让它变薄。

### 5. 新文件必须先改 `.gitignore`

`/*` 白名单模式，新建文件不加 `!/路径` 就**完全隐身**（`git status` 看不见）。

```gitignore
!/blbl/state.py
!/blbl/web/
!/blbl/web/__init__.py
!/blbl/web/base.py
!/blbl/web/routes.py
```

注意 `/blbl/*` 是逐个文件放行，**加目录要同时放行目录和其中每个文件**。

---

## 五、目标结构

```
server.py                 # 只留 main() + 组装，目标 ~250 行
blbl/state.py             # ★ 第一步：14 个可变全局收进来
blbl/web/__init__.py
blbl/web/base.py          # BaseHandler: do_GET/do_POST/_dispatch/_json/_guard/
                          #   _read_body/_serve_static/_client_ip/
                          #   _check_same_origin/_preflight_check/log_message
blbl/web/routes.py        # GET_ROUTES / POST_ROUTES
blbl/web/auth.py          # 9 方法 187L
blbl/web/bili_api.py      # 11 方法 534L
blbl/web/download.py      # 6 方法 173L
blbl/web/history.py       # 3 方法 61L
blbl/web/config.py        # 4 方法 283L
blbl/web/live.py          # 6 方法 63L
blbl/web/sync.py          # 10 方法 90L
blbl/web/auto.py          # 3 方法 70L
blbl/web/qr.py            # 3 方法 103L
blbl/web/misc.py          # 4 方法 69L
blbl/dynbuf.py            # 动态分页缓冲 L763-1015 (253L)
blbl/autodl.py            # 自动化下载 L1016-1535 (520L)
```

最终 `Handler`：

```python
class Handler(AuthMixin, BiliQueryMixin, DownloadMixin, HistoryMixin,
              ConfigMixin, LiveMixin, SyncMixin, AutoMixin, QrMixin, MiscMixin,
              BaseHandler):
    pass
```

---

## 六、执行顺序（9 步，每步可独立停止）

| # | 动作 | 涉及 | 风险 |
|---|---|---|---|
| **0.1** | 写 `tools/api_snapshot.py`，跑出基线 | 新增 | 无 |
| **0.2** | `.gitignore` 加放行 | 配置 | 无 |
| **0.3** | 打 tag `refactor-baseline` | 无 | 无 |
| **A.1** | `blbl/state.py` 收 14 个全局，**原地改赋值方式，不动函数位置** | 全文件 | **中** |
| **A.2** | `web/base.py` 抽 BaseHandler（14 个 core/http 方法） | 317L | 低 |
| **A.3** | `web/routes.py` 移路由表 | 69L | 低 |
| **A.4** | live(63L) + sync(90L) + qr(103L) + auto(70L) + misc(69L) 五个小 mixin | 395L | 低 |
| **A.5** | history(61L) + config(283L) | 344L | 低 |
| **A.6** | download(173L) + auth(187L) | 360L | 中 |
| **A.7** | **bili-query（534L，最大块）** 单独一次 | 534L | 中 |
| **A.8** | 动态缓冲(253L) + 自动化(520L) → `dynbuf.py` / `autodl.py` | 773L | **高** |

### 每步完成的标准

```bash
# 1) 语法
./.venv/bin/python -m compileall -q server.py blbl/
./.venv/bin/python -c 'import server; print("import ok")'

# 2) 路由数必须恒为 52
./.venv/bin/python -c "import ast; t=ast.parse(open('server.py').read()); d={n.targets[0].id:n for n in t.body if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id in ('GET_ROUTES','POST_ROUTES')}; print(sum(len(n.value.keys) for n in d.values()))"

# 3) 起服务 + 健康检查（串行，别并行）
BILI_DL_PORT=18001 BILI_DL_DATA_DIR=/tmp/blbl-test \
  ./.venv/bin/python -u server.py > /tmp/srv.log 2>&1 &
sleep 3 && curl -sS http://127.0.0.1:18001/api/health

# 4) 快照对比
./.venv/bin/python tools/api_snapshot.py > /tmp/after.json
diff /tmp/before.json /tmp/after.json

# 5) 收尾
kill %1
```

---

## 七、红线（8 条）

1. **`server.py` 不改名、不移动** —— `start.bat`/README/面板都指向它
2. **`_api_*` 方法名一个不改** —— 路由表字符串反射
3. **跨模块共享的可变状态一律走 `STATE` 对象** —— 不靠 `global` 跨文件
4. **一次提交只搬一组方法** —— 便于 `git bisect`
5. **每加新文件先改 `.gitignore` 白名单** —— 否则静默丢失
6. **改完必跑快照对比** —— 项目零测试，这是唯一安全网
7. **不并发跑多个 python** —— 本机仅 1 物理核、可用内存约 500MiB
8. **做完一步看一眼 `cat /proc/loadavg`** —— 1 分钟负载持续 > 2 就停手

---

## 八、优先级（时间有限时只做这几件）

| 优先 | 动作 | 理由 |
|---|---|---|
| ★★★ | 0.1 快照脚本 | 没它，后面每步都是赌 |
| ★★★ | A.1 `state.py` | 不解掉全局耦合，A.8 做不了 |
| ★★★ | A.2 + A.3 基类 + 路由表 | 2063 行的类立刻降到 1746 行 |
| ★★ | A.4 五个小 mixin | 练手，验证方案 |
| ★ | A.5 + A.6 | 中等块，收益稳定 |
| ★ | A.7 bili-query | 最大块，放后面 |

**A.8 风险最高**（773L，大量全局交互），建议最后一轮单独做。

---

## 九、回滚

```bash
git revert <sha>                    # 单步回滚
git reset --hard refactor-baseline  # 整轮回滚
```

**每个提交都必须能通过第六节的全部检查，做不到就说明拆得太大了，继续拆。**
