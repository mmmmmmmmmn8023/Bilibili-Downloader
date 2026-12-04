"""
cloudsync.py - 下载目录 → 百度网盘 自动同步
==============================================
背景：本项目部署在服务器上，下载完成的资源希望自动备份到百度网盘。

实现方式（刻意做得「笨」但可靠）：
  1. 后台线程定时【扫描】下载目录，找出新文件，而不是在下载代码里
     逐个埋钩子 —— 这样历史文件、手动放进目录的文件、同步失败重试都能覆盖到。
  2. 用 bypy（百度网盘的第三方命令行客户端）上传，子进程调用，失败不影响主服务。
  3. 每个文件的同步状态落 SQLite（sync_files 表）：已完成的不会重复上传，
     失败的按次数退避重试；服务重启后状态不丢。
  4. 只上传"稳定"的文件：mtime 距今不足 settle_seconds 的先跳过，避免把
     正在写入的文件传上去（下载本身有临时目录，这里只是双保险）。

bypy 的路径语义（容易踩坑，务必注意）：
  bypy 只能操作 /apps/bypy 这一个应用目录，命令行里写 `bilibili` 实际就是
  /apps/bypy/bilibili；写 `/apps/bypy/bilibili` 会变成
  /apps/bypy/apps/bypy/bilibili。所以配置里 remote_dir 一律存【相对路径】。

授权：百度网盘走 OAuth 设备码（redirect_uri=oob）。
  - `auth_url()` 生成授权链接，用户在浏览器里打开、登录、复制授权码；
  - `authorize(code)` 把授权码喂给 `bypy info`，成功后 token 落在
    <config_dir>/bypy.json，之后所有命令都免授权。
"""

import json
import os
import subprocess
import sys
import threading
import time
import uuid

import db  # 复用 write_json_file（兼容 Docker 单文件 bind mount）

# 页面里展示/校验用的常量
APPS_ROOT = "/apps/bypy"
REMOTE_DEFAULT = "bilibili"

# bypy 内嵌的应用 key（1.8.9）。可用环境变量覆盖，便于换成自己的应用。
_DEFAULT_API_KEY = "q8WE4EpCsau1oS0MplgMKNBn"
AUTH_URL = ("https://openapi.baidu.com/oauth/2.0/authorize"
            "?client_id={key}&response_type=code&redirect_uri=oob&scope=basic+netdisk")

DEFAULT_CONFIG = {
    "enabled": False,               # 总开关：默认关闭，避免刚部署就刷网盘
    "remote_dir": REMOTE_DEFAULT,   # 相对 /apps/bypy 的目标目录
    "bypy_config_dir": "",          # 空 = <程序目录>/.bypy
    "interval_seconds": 60,         # 扫描间隔
    "settle_seconds": 300,          # 文件最后修改后至少等这么久才上传
    "on_dup": "overwrite",           # 远端已存在同名文件时：overwrite（内容变了要覆盖）/ skip
    "delete_local": False,          # 上传成功后删除本地文件并清理变空的目录（默认保留）
    "exclude_suffixes": [".m4s", ".part", ".tmp", ".download", ".crdownload", ".log"],
    "upload_timeout": 600,          # 单个文件上传超时（秒，上限 600）
}

_MAX_ATTEMPTS = 5                    # 失败次数上限（仅用于退避时长，不再永久封杀）
_FAIL_RETRY_BASE = 300               # 失败后基础退避 5 分钟，按次数指数增长
_FAIL_RETRY_MAX = 86400              # 退避上限 24 小时
_MAX_UPLOADS_PER_SCAN = 50           # 单轮最多上传多少个，避免一次卡太久
_MIN_INTERVAL = 15                   # 扫描间隔下限（与页面 min="15" 一致）
_MAX_UPLOAD_TIMEOUT = 600            # 单文件上传超时上限（原 7200s 会拖死一整轮）
_SCAN_TIME_BUDGET = 1800             # 单轮扫描总时限 30 分钟，超时余量下轮再传
_FRESH_TTL = 600                     # 下载完成后"刚落盘"标记的存活期，用于跳过 settle 等待


def _as_bool(v):
    """正确转换前端/手改配置里的字符串布尔值（bool("false") 是 True 的陷阱）。"""
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("false", "0", "no", "off", "", "none", "null"):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
    return bool(v)


def _unique_roots(roots):
    """规范化 + 去重下载根目录（父目录已包含时丢弃子目录，避免同一文件扫两次）。"""
    norm = []
    for r in roots or []:
        if not r:
            continue
        try:
            p = os.path.abspath(os.path.expanduser(str(r)))
        except Exception:
            continue
        if os.path.isdir(p):
            norm.append(p)
    out = []
    for p in sorted(set(norm), key=len):
        if any(p == q or p.startswith(q.rstrip(os.sep) + os.sep) for q in out):
            continue
        out.append(p)
    return out


class CloudSync:
    def __init__(self, base_dir, roots_getter, db_module):
        self.base_dir = base_dir
        self._roots_getter = roots_getter
        self._db = db_module
        self._config_path = (os.environ.get("SYNC_CONFIG_PATH")
                             or os.path.join(base_dir, "sync.json"))

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._busy = False
        self._made_dirs = set()      # 本轮已 mkdir 过的远端目录
        self._last = {"ts": 0, "found": 0, "uploaded": 0, "failed": 0, "skipped": 0,
                      "error": ""}
        self._logs = []              # [(id, ts, level, text)] 最近 50 条
        self._log_seq = 0            # 日志自增 id，供前端增量轮询
        self._fresh = {}             # path|dir -> 标记时间（下载完成后跳过 settle 等待）
        self._session_id = uuid.uuid4().hex[:8]  # 进程实例 ID，前端据此识别重启并重置日志游标
        self._force_scan = False     # 「立即扫描」一次性强制标志：即使 enabled=false 也扫一轮

    # ---------------------------- 配置 ----------------------------
    def _load(self):
        cfg = dict(DEFAULT_CONFIG)
        with self._lock:
            try:
                # utf-8-sig：容忍 Windows 记事本/PowerShell 写入的 BOM
                with open(self._config_path, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    for k, v in data.items():
                        if k in DEFAULT_CONFIG and v is not None:
                            cfg[k] = v
            except Exception as e:
                # 以前静默 pass：坏配置被"修好"后一保存就把用户设置全抹掉。
                # 现在备份坏文件、写日志、回落默认值，让用户有机会人工恢复。
                try:
                    self._log("warn", "读取同步配置失败：%s，已回落默认值" % e)
                    if os.path.exists(self._config_path):
                        with open(self._config_path, "rb") as f:
                            raw = f.read()
                        with open(self._config_path + ".corrupt", "wb") as f:
                            f.write(raw)
                except Exception:
                    pass
        return cfg

    def _save(self, cfg):
        with self._lock:
            db.write_json_file(self._config_path, cfg)

    def config(self):
        return self._load()

    def update_config(self, patch):
        """更新同步配置（只认已知键，做基本类型收敛）。

        读-改-写全程持本实例 RLock（P1-13），避免与扫描线程的 _load 交错。
        """
        with self._lock:
            return self._update_config_locked(patch)

    def _update_config_locked(self, patch):
        """假设调用方已持有 self._lock。"""
        cfg = self._load()
        for k, v in (patch or {}).items():
            if k not in DEFAULT_CONFIG or v is None:
                continue
            try:
                if k == "interval_seconds":
                    v = max(_MIN_INTERVAL, int(v))
                elif k == "settle_seconds":
                    v = max(0, int(v))
                elif k == "upload_timeout":
                    v = max(60, min(_MAX_UPLOAD_TIMEOUT, int(v)))
                elif k in ("enabled", "delete_local"):
                    v = _as_bool(v)
                elif k == "remote_dir":
                    v = str(v).strip().strip("/")
                    # 用户可能误填完整路径，这里容错：/apps/bypy/xxx → xxx
                    if v.lower().startswith(APPS_ROOT.strip("/")):
                        v = v[len(APPS_ROOT.strip("/")):].strip("/")
                elif k == "on_dup":
                    v = v if v in ("skip", "overwrite") else "overwrite"
                elif k == "exclude_suffixes":
                    v = [str(x).strip().lower() for x in (v or []) if str(x).strip()]
                elif k == "bypy_config_dir":
                    v = str(v).strip()
            except Exception:
                continue
            cfg[k] = v
        if not cfg.get("remote_dir"):
            cfg["remote_dir"] = REMOTE_DEFAULT
        self._save(cfg)
        if cfg.get("enabled"):
            self.kick()
        return {"ok": True, "config": self._public_config(cfg)}

    def _public_config(self, cfg):
        out = dict(cfg)
        out["config_dir"] = self.config_dir(cfg)
        out["remote_display"] = APPS_ROOT + "/" + (cfg.get("remote_dir") or REMOTE_DEFAULT)
        return out

    def config_dir(self, cfg=None):
        cfg = cfg or self._load()
        d = (cfg.get("bypy_config_dir") or "").strip()
        return os.path.abspath(d) if d else os.path.join(self.base_dir, ".bypy")

    # ---------------------------- 状态 ----------------------------
    def _log(self, level, text):
        with self._lock:
            self._log_seq += 1
            self._logs.append((self._log_seq, time.time(), level, str(text)[:500]))
            if len(self._logs) > 50:
                del self._logs[:-50]

    def _roots(self):
        try:
            return _unique_roots(self._roots_getter())
        except Exception:
            return []

    def installed(self):
        try:
            import importlib.util
            return importlib.util.find_spec("bypy") is not None
        except Exception:
            return False

    def authorized(self, cfg=None):
        return os.path.exists(os.path.join(self.config_dir(cfg), "bypy.json"))

    def status(self):
        cfg = self._load()
        db_counts = {}
        recent = []
        try:
            db_counts = self._db.sync_counts()
        except Exception:
            db_counts = {}
        try:
            recent = self._db.sync_recent(20)
        except Exception:
            recent = []
        return {
            "ok": True,
            "enabled": bool(cfg.get("enabled")),
            "config": self._public_config(cfg),
            "config_dir": self.config_dir(cfg),
            "bypy_installed": self.installed(),
            "authorized": self.authorized(cfg),
            "running": bool(self.is_running()),
            "busy": bool(self._busy),
            "roots": self._roots(),
            "counts": db_counts,
            "recent": recent,
            "last_scan": dict(self._last),
            "logs": [{"id": i, "ts": int(t), "level": lv, "text": tx} for i, t, lv, tx in self._logs[-20:]],
        }

    def log_after(self, after=0):
        """供前端实时轮询：返回 after 之后的新日志（含自增 id 与运行状态）。

        after 大于当前最大 id 时全量返回：服务重启后 _log_seq 从 0 重来，
        前端旧游标会一直空转，这里直接兜底，配合 session_id 让前端重置游标。
        """
        with self._lock:
            last_id = self._logs[-1][0] if self._logs else 0
            if after > last_id:
                rows = list(self._logs)
            else:
                rows = [r for r in self._logs if r[0] > after]
            logs = [{"id": i, "ts": int(t), "level": lv, "text": tx}
                    for i, t, lv, tx in rows]
        return {"ok": True, "logs": logs, "last_id": last_id,
                "session_id": self._session_id,
                "running": bool(self.is_running())}

    def export_logs(self):
        """导出内存环形缓冲中的全部日志（不是当前 DOM 的 300 行）。"""
        with self._lock:
            rows = list(self._logs)
        lines = ["# bilibili-downloader 网盘同步日志",
                 "# session=%s  导出时间=%s" % (
                     self._session_id, time.strftime("%Y-%m-%d %H:%M:%S")), ""]
        for i, t, lv, tx in rows:
            lines.append("[%s] [%-5s] %s" % (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                str(lv).upper(), tx))
        return "\n".join(lines) + "\n"

    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    # ---------------------------- 生命周期 ----------------------------
    def start(self):
        if self.is_running():
            return
        self._stop.clear()
        t = threading.Thread(target=self._loop, name="cloudsync", daemon=True)
        t.start()
        self._thread = t
        self._log("info", f"同步线程已启动，配置目录 {self.config_dir()}")

    def stop(self):
        self._stop.set()
        self._wake.set()

    def kick(self, paths=None):
        """下载完成后调用：立即唤醒扫描，并把落盘路径/目录标记为 fresh。

        fresh 路径在 _iter_files 里跳过 settle 等待 —— 否则默认 300 秒的稳定期会把
        刚下载完的文件挡掉，用户要等 5 分钟才看到云端副本。标记只活 _FRESH_TTL 秒。
        """
        now = time.time()
        with self._lock:
            for p in (paths or []):
                try:
                    q = os.path.abspath(os.path.expanduser(str(p)))
                    if q:
                        self._fresh[q] = now
                except Exception:
                    pass
            for q in list(self._fresh):
                if now - self._fresh[q] > _FRESH_TTL:
                    self._fresh.pop(q, None)
            self._wake.set()

    def _is_fresh(self, path, now):
        """fresh 只认精确文件（P1-14）：下载通知传来的是每个具体文件，
        不再用目录前缀让整棵子树跳过 settle——否则刚开写的文件会被误判稳定。"""
        with self._lock:
            ts = self._fresh.get(os.path.abspath(path))
        return ts is not None and (now - ts) < _FRESH_TTL

    def reset_failed(self):
        """重置所有失败记录（attempts 清零），让它们立刻重新进入同步队列。"""
        n = self._db.sync_reset_failed()
        self._log("info", f"已重置 {n} 条失败同步记录")
        with self._lock:
            self._force_scan = True   # 即使自动同步关闭，也让「下一轮立即重试」名副其实
        self.kick()
        return {"ok": True, "reset": int(n or 0)}

    def scan_now(self):
        """「立即扫描」：强制跑一轮，不受 enabled 总开关影响（一次性）。"""
        if not self.installed():
            return {"ok": False, "error": "服务器未安装 bypy，先执行 pip install bypy"}
        if not self.authorized():
            return {"ok": False, "error": "尚未授权百度网盘，请先在弹窗里完成授权"}
        with self._lock:
            self._force_scan = True
        self._log("info", "手动触发扫描（本轮不受自动同步开关限制）")
        self.kick()
        return {"ok": True, "started": True,
                "hint": "已触发一次性扫描；自动同步开关未开启时只会跑这一轮"}

    def _loop(self):
        while not self._stop.is_set():
            cfg = self._load()
            interval = max(_MIN_INTERVAL, int(cfg.get("interval_seconds") or 60))
            self._wake.wait(interval)
            if self._stop.is_set():
                break
            # 若上一轮仍在跑，别清掉 wake：那是上传期间新下载文件发来的通知，
            # 清掉会让它白等一个 interval（竞态吞噬唤醒）。
            with self._lock:
                if self._busy:
                    continue
            self._wake.clear()
            with self._lock:
                force = self._force_scan
                self._force_scan = False
            try:
                if self._load().get("enabled") or force:
                    self._scan_and_upload(force=force)
            except Exception as e:      # 线程不能死
                self._log("error", f"扫描异常：{e}")

    # ---------------------------- 扫描 + 上传 ----------------------------
    def _failed_waiting(self, state, st, now):
        """失败记录是否仍在退避期内。

        旧逻辑 attempts>=5 就永久跳过 —— 一次断网/授权过期耗尽 5 次后，
        文件再也不会同步，且没有任何自助恢复入口。改为按时间指数退避：
        文件变了立即重试；否则等 5min/10min/20min...（上限 24h）再试。
        """
        attempts = int(state.get("attempts") or 0)
        if attempts <= 0:
            return False
        # 文件 size/mtime 变了：视为新内容，立刻重试并重置计数
        if (int(state.get("size") or -1) != st.st_size
                or abs(float(state.get("mtime") or 0) - st.st_mtime) >= 1.0):
            return False
        backoff = min(_FAIL_RETRY_BASE * (2 ** min(attempts - 1, 8)), _FAIL_RETRY_MAX)
        return (now - float(state.get("ts") or 0)) < backoff

    def _scan_and_upload(self, force=False):
        with self._lock:
            if self._busy:
                return
            self._busy = True
        stat = {"ts": int(time.time()), "found": 0, "uploaded": 0,
                "failed": 0, "skipped": 0, "error": ""}
        try:
            cfg = self._load()
            if not cfg.get("enabled") and not force:
                return
            if not self.installed():
                stat["error"] = "未安装 bypy"
                return
            if not self.authorized(cfg):
                stat["error"] = "尚未授权百度网盘（先在设置里完成授权）"
                return

            roots = self._roots()
            if not roots:
                stat["error"] = "没有可扫描的下载目录"
                return

            try:
                settle = max(0, int(cfg.get("settle_seconds", 300)))
            except Exception:
                settle = 300
            exts = set(cfg.get("exclude_suffixes") or [])
            now = time.time()
            t0 = now

            # 先把候选收齐，再一次性取回所有同步状态（原来每文件一次 DB 连接）。
            candidates = []
            for root in roots:
                for path, st in self._iter_files(root, exts, now, settle):
                    candidates.append((root, path, st))
            try:
                states = self._db.sync_get_many([c[1] for c in candidates])
            except Exception:
                states = {}
            todo = []
            for root, path, st in candidates:
                state = states.get(path) or {}
                if (state.get("status") == "done"
                        and int(state.get("size") or -1) == st.st_size
                        and abs(float(state.get("mtime") or 0) - st.st_mtime) < 1.0):
                    stat["skipped"] += 1
                    continue
                if state.get("status") == "failed" and self._failed_waiting(state, st, now):
                    stat["skipped"] += 1
                    continue
                todo.append((root, path, st, state))
            stat["found"] = len(todo)

            for root, path, st, state in todo[:_MAX_UPLOADS_PER_SCAN]:
                if self._stop.is_set():
                    break
                # 单轮总时限：一个 2GB 文件卡满 upload_timeout 也不能拖死整轮扫描。
                if time.time() - t0 > _SCAN_TIME_BUDGET:
                    self._log("info", "本轮同步达到 %ds 时限，剩余 %d 个文件下轮继续"
                              % (_SCAN_TIME_BUDGET, _MAX_UPLOADS_PER_SCAN))
                    break
                if self._upload_one(cfg, root, path, st, state):
                    stat["uploaded"] += 1
                else:
                    stat["failed"] += 1

        except Exception as e:
            stat["error"] = str(e)[:300]
            self._log("error", f"同步失败：{e}")
        finally:
            with self._lock:
                self._busy = False
                self._last = stat

    @staticmethod
    def _prune_empty_dirs(start, base, keep_last=False):
        """删文件后向上逐级清理变空的目录，但不删除 base（下载根目录）本身。

        keep_last=True 时保留 start 这一层（文件所在的“标题/分类”文件夹）不清，
        只从它的父目录开始向上清理——避免删掉下载任务正在使用的目标目录。
        """
        try:
            d = os.path.abspath(start)
            b = os.path.abspath(base) if base else None
            if keep_last:
                parent = os.path.dirname(d)
                if parent and parent != d:
                    d = parent
        except Exception:
            return
        while True:
            if not d or (b and d == b):
                break
            if b:
                try:
                    if os.path.commonpath([d, b]) != b:
                        break
                except ValueError:
                    break
            try:
                if os.listdir(d):
                    break  # 非空即停，绝不误删还有内容的结果目录
                os.rmdir(d)
            except OSError:
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent

    def _iter_files(self, root, exts, now, settle):
        """扫描可上传文件。fresh 路径（刚下载完成）跳过 settle 稳定期。"""
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames
                                 if not d.startswith(".") and d != "__pycache__")
            for fn in filenames:
                if fn.startswith("."):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext in exts:
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                if not self._is_fresh(path, now) and (now - st.st_mtime) < settle:
                    continue
                yield path, st

    def _upload_one(self, cfg, root, path, st, state):
        prev_state = dict(state or {})  # 调用方传入的旧状态（写 pending 之前），用于判断内容是否变化
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        remote_dir = (cfg.get("remote_dir") or REMOTE_DEFAULT).strip("/")
        remote_file = f"{remote_dir}/{rel}"
        attempts = int(state.get("attempts") or 0) + 1
        self._db.sync_upsert(path, st.st_size, st.st_mtime, "pending",
                             remote_file, "", attempts)
        try:
            if not self._ensure_remote_dir(cfg, os.path.dirname(remote_file)):
                raise RuntimeError("创建远端目录失败")
            # 文件 previously 上传过且内容变了（size/mtime 与记录不符）时强制覆盖，
            # 否则 on_dup=skip 会让 bypy 跳过实际传输却返回成功 → 云端永远停在旧版本。
            changed = (prev_state.get("status") in ("done", "failed", "pending")
                       and (int(prev_state.get("size") or -1) != st.st_size
                            or abs(float(prev_state.get("mtime") or 0) - st.st_mtime) >= 1.0))
            on_dup = "overwrite" if changed else (cfg.get("on_dup") or "overwrite")
            rc, out = self._run_bypy(cfg, ["--on-dup", on_dup,
                                           "upload", path, remote_file],
                                     timeout=int(cfg.get("upload_timeout") or 600))
            if rc != 0:
                raise RuntimeError(_tail(out) or f"bypy 退出码 {rc}")
            self._db.sync_upsert(path, st.st_size, st.st_mtime, "done",
                                 remote_file, "", 0)  # 成功后清零失败计数
            self._log("info", f"已上传 {rel} → {APPS_ROOT}/{remote_file}")
            if cfg.get("delete_local"):
                # 二次 stat（P1-14）：上传期间文件可能仍在写入/被替换，
                # 只有大小与修改时间都和扫描时一致才删除，避免删掉后来改过的文件。
                try:
                    now_st = os.stat(path)
                    if (now_st.st_size != st.st_size
                            or abs(now_st.st_mtime - st.st_mtime) >= 1.0):
                        self._log("warn", "跳过删除本地文件（上传期间文件变化）：%s" % rel)
                        return True
                except OSError:
                    return True  # 文件已不在，无需再删
                # 本次上传成功即可删本地（含首次上传，不再要求之前上传过）。
                # 只删位于明确下载子目录内的文件，保护共享根目录与 download_dir 顶层。
                _roots = []
                try:
                    _d = str((self._config or {}).get("download_dir") or "").strip()
                    if _d and os.path.isdir(_d):
                        _roots.append(os.path.abspath(_d))
                except Exception:
                    pass
                # 本次扫描的 root 也作为基准，覆盖 DOWNLOAD_DIR 作为 root 的情况
                try:
                    _roots.append(os.path.abspath(root))
                except Exception:
                    pass
                _under_user_dir = False
                _base = None
                for _b in _roots:
                    try:
                        _rel = os.path.relpath(path, _b)
                    except ValueError:
                        continue
                    if _rel and not _rel.startswith("..") and os.sep in _rel:
                        _under_user_dir = True
                        _base = _b
                        break
                if not _under_user_dir:
                    self._log("warn", f"跳过删除根目录文件 {rel}（delete_local 仅作用于下载子目录）")
                else:
                    try:
                        os.remove(path)
                        self._log("info", f"已删除本地文件 {rel}")
                        # 清理变空的父目录（逐级向上，保留下载根目录本身）
                        # 保留“标题/分类”文件夹这一层不清，防止误删下载目标目录
                        self._prune_empty_dirs(os.path.dirname(path), _base, keep_last=True)
                    except OSError as e:
                        self._log("warn", f"删除本地文件失败 {rel}：{e}")
            return True
        except Exception as e:
            msg = str(e)[:300]
            self._db.sync_upsert(path, st.st_size, st.st_mtime, "failed",
                                 remote_file, msg, attempts)
            self._log("error", f"上传失败 {rel}（第 {attempts} 次）：{msg}")
            return False

    def _ensure_remote_dir(self, cfg, remote_dir):
        """递归创建远端目录（bypy mkdir 只建一级），进程内缓存已建过的。"""
        parts = [p for p in (remote_dir or "").split("/") if p]
        cur = ""
        for p in parts:
            cur = f"{cur}/{p}" if cur else p
            key = (self.config_dir(cfg), cur)
            if key in self._made_dirs:
                continue
            rc, out = self._run_bypy(cfg, ["mkdir", cur], timeout=120)
            # 目录已存在时 bypy 返回非 0，视为成功
            if rc != 0 and "exist" not in (out or "").lower():
                self._log("warn", f"mkdir {cur} 失败：{_tail(out)}")
                return False
            self._made_dirs.add(key)
        return True

    # ---------------------------- bypy 调用 ----------------------------
    def _bypy_cmd(self):
        return [sys.executable, "-m", "bypy"]

    def _prepare_config_dir(self, cfg):
        cdir = self.config_dir(cfg)
        os.makedirs(cdir, exist_ok=True)
        # 预置 lastUpdateCheck，跳过 bypy 联网检查更新（国内会卡住很久）
        path = os.path.join(cdir, "bypy.setting.json")
        data = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}
        if not data.get("lastUpdateCheck"):
            data["lastUpdateCheck"] = int(time.time())
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f)
            except OSError:
                pass
        return cdir

    def _run_bypy(self, cfg, args, timeout=600, stdin_text=None):
        cdir = self._prepare_config_dir(cfg)
        cmd = [*self._bypy_cmd(), "--config-dir", cdir, *args]
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUNBUFFERED", "1")
        try:
            proc = subprocess.run(cmd, input=stdin_text, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout, env=env, cwd=self.base_dir)
            out = (proc.stdout or "") + (proc.stderr or "")
            return proc.returncode, out
        except subprocess.TimeoutExpired:
            return 124, f"bypy 超时（{timeout}s）：{' '.join(args[:3])}"
        except FileNotFoundError:
            return 127, "找不到 Python 解释器或 bypy 模块"
        except Exception as e:
            return 1, str(e)

    # ---------------------------- 授权 ----------------------------
    def auth_url(self):
        key = os.environ.get("BAIDU_API_KEY") or _DEFAULT_API_KEY
        return AUTH_URL.format(key=key)

    def authorize(self, code):
        """用用户粘贴的授权码换取 token。授权码长度约 32 字符。"""
        code = (code or "").strip()
        if len(code) < 16:
            return {"ok": False, "error": "授权码看起来不完整，请重新复制"}
        cfg = self._load()
        if not self.installed():
            return {"ok": False, "error": "服务器未安装 bypy"}
        rc, out = self._run_bypy(cfg, ["info"], timeout=120, stdin_text=code + "\n")
        ok = self.authorized(cfg)
        if not ok:
            self._log("error", f"授权失败：{_tail(out)}")
            return {"ok": False, "error": _tail(out) or "授权失败，请检查授权码是否过期"}
        self._log("info", "百度网盘授权成功")
        self.kick()
        return {"ok": True, "message": "授权成功，已保存凭据"}

    def reset_auth(self):
        cfg = self._load()
        token = os.path.join(self.config_dir(cfg), "bypy.json")
        try:
            if os.path.exists(token):
                os.remove(token)
        except OSError:
            pass
        return {"ok": True}


def _tail(text, limit=400):
    """取输出最后一段有效内容，用于错误提示。"""
    if not text:
        return ""
    lines = [ln.strip() for ln in str(text).replace("\r", "\n").split("\n") if ln.strip()]
    if not lines:
        return ""
    return " | ".join(lines[-3:])[:limit]
