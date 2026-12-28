"""
cloudsync.py - 下载目录 → 百度网盘 自动同步
==============================================
背景：本项目部署在服务器上，下载完成的资源希望自动备份到百度网盘。

实现方式（刻意做得「笨」但可靠）：
  1. 后台线程定时【扫描】下载目录，找出新文件，而不是在下载代码里
     逐个埋钩子 —— 这样历史文件、手动放进目录的文件、同步失败重试都能覆盖到。
  2. 传输层用本项目自研的 blblbdy（见 blblbdy.py），失败不影响主服务。
  3. 每个文件的同步状态落 SQLite（sync_files 表）：已完成的不会重复上传，
     失败的按次数退避重试；服务重启后状态不丢。
  4. 只上传"稳定"的文件：mtime 距今不足 settle_seconds 的先跳过，避免把
     正在写入的文件传上去（下载本身有临时目录，这里只是双保险）。

传输层：本项目自研的 blblbdy（见 blblbdy.py），不依赖第三方网盘客户端。

路径语义：
  远端根目录是 /apps/<app_dir_name>，默认 app_dir_name="blblbdy"。
  配置里 remote_dir 存【相对路径】（如 bilibili），代码负责拼成
  /apps/blblbdy/bilibili/...。

授权：百度网盘 OAuth。
  - `auth_url()` 生成授权链接，用户在浏览器里打开、登录、复制授权码；
  - `authorize(code)` 用应用自己的 SecretKey 直接向百度官方 token 端点兑换。
"""

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import uuid

from . import db  # 同步配置读写全部走 db 存储层
from .bili import author_dir as _author_dir
from .core.util import _as_bool, BACKUP_CONFIG_KEYS

# blblbdy 是本项目自带的百度网盘客户端（见 blblbdy.py）。
try:
    from . import blblbdy as _blblbdy
except Exception:                                    # pragma: no cover
    _blblbdy = None

def _is_auth_error(exc):
    """百度授权失效（token 过期/被拒/刷新失败）：调用方应中止整轮同步。"""
    if _blblbdy is not None:
        try:
            if isinstance(exc, _blblbdy.AuthError):
                return True
        except Exception:
            pass
    msg = str(exc or "")
    low = msg.lower()
    if "请重新授权" in msg or "重新走设备码授权" in msg:
        return True
    if "access_token" in low and any(k in msg for k in ("失效", "过期", "无效")):
        return True
    return bool(re.search(r"errno\s*[=:]\s*(?:110|111)\b", msg))


# 页面里展示/校验用的常量
REMOTE_DEFAULT = "bilibili"

DEFAULT_CONFIG = {
    "enabled": False,               # 总开关：默认关闭，避免刚部署就刷网盘
    "remote_dir": REMOTE_DEFAULT,   # 相对应用根目录的目标目录
    "app_dir_name": "blblbdy",      # 应用目录名：远端路径为 /apps/<app_dir_name>
    "interval_seconds": 60,         # 扫描间隔
    "settle_seconds": 300,          # 文件最后修改后至少等这么久才上传
    "on_dup": "overwrite",           # 远端已存在同名文件时：overwrite（内容变了要覆盖）/ skip
    "delete_local": False,          # 上传成功后删除本地文件并清理变空的目录（默认保留）
    "local_retention_hours": 168,   # delete_local 生效时，上传完成后再保留几小时才删（0=传完立即删；默认 7 天）
    "record_retention_hours": 168,  # 录播文件上传后的保留小时数（共享 delete_local 开关，独立于普通文件）
    "exclude_suffixes": [".m4s", ".part", ".tmp", ".download", ".crdownload", ".log"],
    "upload_timeout": 600,          # 单个文件上传超时（秒，上限 600）
    "upload_speed_limit": 0,        # 上传限速（KB/s），0=不限速
    # 允许上传的时间窗：空 = 全天。格式 "HH:MM-HH:MM"，支持跨零点（如 "23:00-06:00"）。
    # 混合负载时（下载/录播同时跑）把上传安排到空闲时段，能显著降低 2 核机器的压力。
    "upload_window": "",
    # 设置与下载记录备份到网盘（自动 + 手动）：备份文件是可直接用「备份导入」恢复的 JSON。
    "meta_backup_enabled": True,
    "meta_backup_interval_hours": 24,
    "meta_backup_include_history": True,
    # 以下为内部状态（不通过配置接口编辑，不进入备份文件）
    "meta_backup_last_ts": 0,
    "meta_backup_last_try_ts": 0,
    "meta_backup_last_error": "",
    "meta_backup_last_file": "",
    "meta_backup_last_hash": "",
    "meta_backup_last_size": 0,
}

_INTERNAL_CONFIG_KEYS = frozenset({
    "meta_backup_last_ts", "meta_backup_last_try_ts", "meta_backup_last_error",
    "meta_backup_last_file", "meta_backup_last_hash", "meta_backup_last_size",
})
_USER_CONFIG_KEYS = frozenset(DEFAULT_CONFIG.keys()) - _INTERNAL_CONFIG_KEYS
_META_BACKUP_RETRY_SECONDS = 1800
_META_BACKUP_MAX_BYTES = 20 * 1024 * 1024   # 与下载恢复上限一致，超过则拒绝覆盖远端 latest
_META_BACKUP_FILE_NAME = "blbl-backup-latest.json"
_META_BACKUP_KEEP = 5
_META_BACKUP_ARCHIVE_RE = re.compile(r"^blbl-backup-\d{8}-\d{6}(?:-\d+)?\.json$")
_MAX_ATTEMPTS = 5                    # 失败次数上限（仅用于退避时长，不再永久封杀）
_FAIL_RETRY_BASE = 300               # 失败后基础退避 5 分钟，按次数指数增长
_FAIL_RETRY_MAX = 86400              # 退避上限 24 小时
_MAX_UPLOADS_PER_SCAN = 50           # 单轮最多上传多少个，避免一次卡太久
_MIN_INTERVAL = 15                   # 扫描间隔下限（与页面 min="15" 一致）
_MAX_UPLOAD_TIMEOUT = 600            # 单文件上传超时上限（原 7200s 会拖死一整轮）
_SCAN_TIME_BUDGET = 1800             # 单轮扫描总时限 30 分钟，超时余量下轮再传
_FRESH_TTL = 600                     # 下载完成后"刚落盘"标记的存活期，用于跳过 settle 等待
_MAX_RETENTION_HOURS = 365 * 24     # 保留小时上限（365 天）
_MAX_SPEED_LIMIT = 102400            # 上传限速上限（KB/s，即 100MB/s）
_MAX_CLEANUP_PER_SCAN = 200         # 单轮最多清理多少个本地文件，避免一轮删太久


def _normalize_window(raw):
    """校验并规整上传时间窗，返回 "HH:MM-HH:MM" 或 ""（空 = 全天）。

    只接受 24 小时制的两个时间点；顺序可跨零点（23:00-06:00 合法）。
    任何解析不出来的输入都退回 ""，避免一个手误把同步永久卡死。
    """
    txt = str(raw or "").strip()
    if not txt:
        return ""
    parts = txt.replace("～", "-").replace("~", "-").replace("—", "-").split("-")
    if len(parts) != 2:
        return ""
    try:
        def _hm(x):
            h, m = x.strip().split(":")
            h, m = int(h), int(m)
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError
            return h * 60 + m
        a, b = _hm(parts[0]), _hm(parts[1])
    except Exception:
        return ""
    if a == b:
        return ""          # 起止相同视为全天，避免"零长度窗口"永远不许传
    return "%02d:%02d-%02d:%02d" % (a // 60, a % 60, b // 60, b % 60)


def _upload_todo_priority(item):
    """上传排序：上次中断遗留的 pending 记录优先（越早写入越先重传），其余保持原顺序。

    state 为 sync_files 旧记录（无记录时为空 dict）。旧实现纯按目录遍历顺序上传，
    刚被重启打断的大视频会排在几十张图片后面，表现为“pending 一直不动”。
    """
    state = item[3] if len(item) > 3 and isinstance(item[3], dict) else {}
    if state.get("status") == "pending":
        return (0, float(state.get("ts") or 0))
    return (1, 0.0)


def in_upload_window(window, now=None):
    """当前时刻是否落在上传时间窗内。空窗口 = 始终允许。

    支持跨零点：a > b 时（如 23:00-06:00）表示 "a 到次日 b"。
    """
    if not window:
        return True
    try:
        parts = str(window).split("-")
        if len(parts) != 2:
            return True
        def _hm(x):
            h, m = x.strip().split(":")
            return int(h) * 60 + int(m)
        a, b = _hm(parts[0]), _hm(parts[1])
    except Exception:
        return True
    t = now if now is not None else time.localtime()
    cur = t.tm_hour * 60 + t.tm_min
    if a <= b:
        return a <= cur < b
    return cur >= a or cur < b     # 跨零点


def normalize_config(cfg):
    """把配置里的每个值收敛到合法范围，返回新 dict。

    必须同时用于「读」和「写」：只在写入时钳制的话，库里已有的老值
    （比如把上限从 7200 改成 600 之前的 7200）会原样生效 —— 之前
    upload_timeout=7200 就是这么绕过 600 上限的。
    """
    out = dict(DEFAULT_CONFIG)
    out.update({k: v for k, v in (cfg or {}).items() if k in DEFAULT_CONFIG and v is not None})
    for k in ("enabled", "delete_local", "meta_backup_enabled", "meta_backup_include_history"):
        out[k] = _as_bool(out.get(k))
    try:
        out["interval_seconds"] = max(_MIN_INTERVAL, int(out.get("interval_seconds") or 60))
    except Exception:
        out["interval_seconds"] = DEFAULT_CONFIG["interval_seconds"]
    _sv = out.get("settle_seconds")
    if _sv is None or (isinstance(_sv, str) and not _sv.strip()):
        out["settle_seconds"] = DEFAULT_CONFIG["settle_seconds"]
    else:
        try:
            out["settle_seconds"] = max(0, min(3600, int(_sv)))
        except Exception:
            out["settle_seconds"] = DEFAULT_CONFIG["settle_seconds"]
    try:
        out["upload_timeout"] = max(60, min(_MAX_UPLOAD_TIMEOUT, int(out.get("upload_timeout") or 600)))
    except Exception:
        out["upload_timeout"] = DEFAULT_CONFIG["upload_timeout"]
    for _rk in ("local_retention_hours", "record_retention_hours"):
        _rv = out.get(_rk)
        if _rv is None or (isinstance(_rv, str) and not _rv.strip()):
            out[_rk] = DEFAULT_CONFIG[_rk]
        else:
            try:
                out[_rk] = max(0, min(_MAX_RETENTION_HOURS, int(_rv)))
            except Exception:
                out[_rk] = DEFAULT_CONFIG[_rk]
    try:
        out["upload_speed_limit"] = max(0, min(_MAX_SPEED_LIMIT, int(out.get("upload_speed_limit") or 0)))
    except Exception:
        out["upload_speed_limit"] = DEFAULT_CONFIG["upload_speed_limit"]
    try:
        out["meta_backup_interval_hours"] = max(1, min(168, int(out.get("meta_backup_interval_hours") or 24)))
    except Exception:
        out["meta_backup_interval_hours"] = DEFAULT_CONFIG["meta_backup_interval_hours"]
    try:
        out["meta_backup_last_ts"] = max(0.0, float(out.get("meta_backup_last_ts") or 0))
    except Exception:
        out["meta_backup_last_ts"] = 0.0
    try:
        out["meta_backup_last_try_ts"] = max(0.0, float(out.get("meta_backup_last_try_ts") or 0))
    except Exception:
        out["meta_backup_last_try_ts"] = 0.0
    try:
        out["meta_backup_last_size"] = max(0, int(out.get("meta_backup_last_size") or 0))
    except Exception:
        out["meta_backup_last_size"] = 0
    out["meta_backup_last_error"] = str(out.get("meta_backup_last_error") or "")[:300]
    out["meta_backup_last_file"] = str(out.get("meta_backup_last_file") or "")[:300]
    out["meta_backup_last_hash"] = str(out.get("meta_backup_last_hash") or "")[:64]
    # 上传时间窗：只接受 "HH:MM-HH:MM" 形式，非法值一律清空（= 全天可传）
    try:
        out["upload_window"] = _normalize_window(out.get("upload_window"))
    except Exception:
        out["upload_window"] = ""
    if out.get("on_dup") not in ("skip", "overwrite"):
        out["on_dup"] = DEFAULT_CONFIG["on_dup"]
    sm = out.get("remote_dir")
    sm = str(sm or "").strip().strip("/")
    if any(p in (".", "..") for p in sm.split("/")):
        sm = ""
    # 应用目录名：只允许单层目录名，避免拼出 /apps/a/b 或 /apps/.. 这种越界路径
    ad = str(out.get("app_dir_name") or "").strip().strip("/")
    _ad0 = ad.split("/")[0] if ad else ""
    if _ad0 in (".", "..") or any(ord(c) < 32 for c in _ad0):
        _ad0 = ""
    out["app_dir_name"] = _ad0 or DEFAULT_CONFIG["app_dir_name"]
    # 用户若直接粘贴 /apps/<app_dir>/bilibili，只保留相对目录 bilibili
    _ad_low = str(out["app_dir_name"]).lower()
    _sm_low = sm.lower()
    _pref = "apps/" + _ad_low
    if _sm_low == _pref:
        sm = ""
    elif _sm_low.startswith(_pref + "/"):
        sm = sm[len(_pref) + 1:].strip("/")
    out["remote_dir"] = sm or REMOTE_DEFAULT
    out["exclude_suffixes"] = [str(x).strip().lower() for x in (out.get("exclude_suffixes") or [])
                               if str(x).strip()]
    return out


def _unique_roots(roots):
    """规范化 + 去重下载根目录（父目录已包含时丢弃子目录，避免同一文件扫两次）。"""
    norm = []
    for r in roots or []:
        if not r:
            continue
        try:
            p = os.path.realpath(os.path.abspath(os.path.expanduser(str(r))))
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


def sanitize_remote_rel(path):
    """把本地相对路径转换成百度网盘可接受的远端相对路径。

    与 DYD 同步修复保持一致：
    - 百度会裁掉目录/文件名末尾的空格，若本地目录以空格结尾，远端会变成另一个
      名称，mkdir 的存在性检查永远失败并反复创建带时间戳的重复目录；
    - 百度 create 接口不接受非 BMP Unicode（例如数学花体 𝓟），
      用 NFKC 归一化成普通字母后再兜底替换；
    - 不改变本地文件路径，只改变远端保存路径。
    """
    parts = []
    text = str(path or "").replace("\\", "/")
    for raw in text.split("/"):
        if not raw:
            continue
        seg = unicodedata.normalize("NFKC", raw)
        chars = []
        for ch in seg:
            code = ord(ch)
            if code > 0xFFFF or code < 32 or ch in '\\/:*?"<>|':
                chars.append("_")
            else:
                chars.append(ch)
        seg = "".join(chars).strip(" .")
        if not seg:
            seg = "_"
        parts.append(seg)
    return "/".join(parts)


class CloudSync:
    def __init__(self, base_dir, roots_getter, db_module, heavy_io_getter=None):
        self.base_dir = base_dir
        self._roots_getter = roots_getter
        self._db = db_module
        # 可选注入「重负载共享闸门」（server.get_heavy_io_semaphore）。
        # 下载与上传抢同一批 CPU 额度，避免两边同时把 2 核吃满，
        # 导致用户正在等的动态翻页/状态轮询没 CPU 用。
        self._heavy_io_getter = heavy_io_getter

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._busy = False
        self._last = {"ts": 0, "found": 0, "uploaded": 0, "failed": 0, "skipped": 0,
                      "error": ""}
        # 本轮实时进度（供前端状态指示器显示「同步中 3/9」）。
        # 与 _last 的区别：_last 是「上一轮跑完的结果」，这个是「正在进行到哪」。
        self._progress = {"done": 0, "total": 0, "name": "", "err": ""}
        self._logs = []              # [(id, ts, level, text)] 最近 50 条
        self._log_seq = 0            # 日志自增 id，供前端增量轮询
        # 持久化同步日志：之前只看内存 50 条，服务重启即丢，排查“为什么没同步”时没有历史证据。
        self._log_file = os.path.join(
            os.environ.get("BILI_DL_LOG_DIR") or os.path.join(base_dir, "logs"),
            "sync.log")
        self._fresh = {}             # path|dir -> 标记时间（下载完成后跳过 settle 等待）
        self._session_id = uuid.uuid4().hex[:8]  # 进程实例 ID，前端据此识别重启并重置日志游标
        self._force_scan = False     # 「立即扫描」一次性强制标志：即使 enabled=false 也扫一轮
        self._window_logged = False   # 「不在时间窗」日志是否已打过（避免每轮刷屏）
        self._delete_retry = set()   # 上传成功但删本地失败的文件，下一轮优先重试删除
        self._meta_lock = threading.Lock()  # 手动/自动备份设置与下载记录互斥，避免临时文件竞争

    # ---------------------------- 配置 ----------------------------
    def _load(self):
        with self._lock:
            # 数据库（sync_config 表）是唯一存储。
            stored = None
            try:
                stored = db.load_sync_config()
            except Exception as e:
                self._log("warn", "读取同步配置失败（数据库）：%s" % e)
        # 把整份 stored 交给 normalize_config：负责默认值补齐和范围收敛。
        return normalize_config(stored if isinstance(stored, dict) else {})

    def _save(self, cfg):
        with self._lock:
            return bool(db.save_sync_config(cfg or {}))

    def config(self):
        return self._load()

    def update_config(self, patch):
        """更新同步配置（只认已知键，做基本类型收敛）。

        读-改-写全程持本实例 RLock，避免与扫描线程的 _load 交错。
        """
        with self._lock:
            return self._update_config_locked(patch)

    def _update_config_locked(self, patch):
        """假设调用方已持有 self._lock。"""
        cfg = self._load()
        old_target = (str(cfg.get("remote_dir") or REMOTE_DEFAULT).strip("/"),
                      self.app_dir_name(cfg))
        for k, v in (patch or {}).items():
            if k in _USER_CONFIG_KEYS and v is not None:
                cfg[k] = v
        cfg = normalize_config(cfg)
        if not self._save(cfg):
            return {"ok": False, "error": "保存网盘同步设置失败：数据库写入异常"}
        new_target = (str(cfg.get("remote_dir") or REMOTE_DEFAULT).strip("/"),
                      self.app_dir_name(cfg))
        if new_target != old_target:
            try:
                # 目标路径变了，旧 done/skipped 不能继续当当前目标已同步，
                # 否则会跳过上传，甚至被 delete_local 按旧记录删除本地文件。
                self._db.sync_delete_paths(self._db.sync_all_paths())
            except Exception as e:
                self._log("warn", f"清理旧同步记录失败：{str(e)[:160]}")
        if cfg.get("enabled"):
            self.kick()
        return {"ok": True, "config": self._public_config(cfg)}

    def _public_config(self, cfg):
        out = dict(cfg)
        for k in _INTERNAL_CONFIG_KEYS:
            out.pop(k, None)
        out["token_file"] = self.token_file(cfg)
        out["remote_display"] = ("/apps/" + self.app_dir_name(cfg) + "/"
                                 + (cfg.get("remote_dir") or REMOTE_DEFAULT))
        return out

    def credential_dir(self):
        """凭据文件（应用凭据 + 授权 token）的存放目录。

        默认放 <数据目录>/，即与 bili_history.db 同一个 data/ 里：
          - data/ 本就是运行时产物的归处，权限 750，且已被 .gitignore 排除；
          - 部署时 data/ 通常单独备份，凭据跟着一起走，不会漏；
          - 程序目录保持干净，只放代码。
        数据目录可用 BILI_DL_DATA_DIR 指向别的分区，这里跟着走。
        """
        try:
            d = getattr(db, "_DATA_DIR", "") or ""
            if d:
                return d
        except Exception:
            pass
        return os.path.join(self.base_dir, "data")

    def credential_path(self, name):
        """按名字定位凭据文件：统一放在数据目录 <数据目录>/<name>。"""
        name = os.path.basename(name)
        return os.path.join(self.credential_dir(), name)

    def token_file(self, cfg=None):
        """授权 token 的落盘位置（blblbdy 管理，权限 600）。"""
        return self.credential_path(".blblbdy_token.json")

    # ---------------------------- 状态 ----------------------------
    def _log(self, level, text):
        with self._lock:
            self._log_seq += 1
            self._logs.append((self._log_seq, time.time(), level, str(text)[:500]))
            if len(self._logs) > 200:
                del self._logs[:-200]
            try:
                os.makedirs(os.path.dirname(self._log_file), exist_ok=True)
                try:
                    if os.path.getsize(self._log_file) > 2 * 1024 * 1024:
                        _bak = self._log_file + ".1"
                        try:
                            os.remove(_bak)
                        except OSError:
                            pass
                        os.replace(self._log_file, _bak)
                except OSError:
                    pass
                with open(self._log_file, "a", encoding="utf-8") as _f:
                    _f.write("%s [%s] %s\n" % (
                        time.strftime("%Y-%m-%d %H:%M:%S"),
                        str(level or "info").upper(), str(text)[:500]))
            except Exception:
                pass

    def _roots(self):
        try:
            return _unique_roots(self._roots_getter())
        except Exception:
            return []

    def installed(self):
        """是否具备同步能力。blblbdy 随代码分发，模块在即视为就绪。"""
        return _blblbdy is not None

    def authorized(self, cfg=None):
        """凭据文件里能取到 access_token 才算已授权。"""
        cfg = cfg or self._load()
        cli = self._client(cfg)
        return bool(cli is not None and cli.authorized)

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
            "meta_backup": {
                "enabled": bool(cfg.get("meta_backup_enabled")),
                "interval_hours": int(cfg.get("meta_backup_interval_hours") or 24),
                "include_history": bool(cfg.get("meta_backup_include_history")),
                "last_ts": float(cfg.get("meta_backup_last_ts") or 0),
                "last_error": str(cfg.get("meta_backup_last_error") or ""),
                "last_file": str(cfg.get("meta_backup_last_file") or ""),
                "last_size": int(cfg.get("meta_backup_last_size") or 0),
            },
            "token_file": self.token_file(cfg),
            # 同步引擎就绪状态（blblbdy 随代码分发，模块在即视为就绪）
            "engine": "blblbdy",
            "engine_ready": self.installed(),
            "authorized": self.authorized(cfg),
            "running": bool(self.is_running()),
            "busy": bool(self._busy),
            "roots": self._roots(),
            "counts": db_counts,
            "recent": recent,
            "last_scan": dict(self._last),
            # 状态指示器：实时进度 + 上一轮错误（凭据失效等）
            "progress": dict(self._progress),
            "last_error": (self._last.get("error") or "")[:200],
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
                # running = 同步线程还活着（只要启用了就一直 true），
                # busy = 本轮真的在扫描/上传。前端「同步中/空闲」必须用 busy，
                # 用 running 会永远显示「同步中」。
                "running": bool(self.is_running()),
                "busy": bool(self._busy),
                # 状态指示器所需：实时进度 + 上一轮错误（凭据失效等）
                "progress": dict(self._progress),
                "last_error": (self._last.get("error") or "")[:200]}

    def export_logs(self):
        """导出同步日志：优先读取落盘的 logs/sync.log（跨重启保留，最多 8MB）。"""
        lines = ["# bilibili-downloader 网盘同步日志",
                 "# session=%s  导出时间=%s" % (
                     self._session_id, time.strftime("%Y-%m-%d %H:%M:%S")), ""]
        body = ""
        try:
            if os.path.isfile(self._log_file):
                with open(self._log_file, "rb") as f:
                    size = os.path.getsize(self._log_file)
                    if size > 8 * 1024 * 1024:
                        f.seek(size - 8 * 1024 * 1024)
                    body = f.read().decode("utf-8", "replace")
        except OSError:
            body = ""
        if body:
            lines.append(body.rstrip("\n"))
        else:
            with self._lock:
                rows = list(self._logs)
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
        self._log("info", f"同步线程已启动，凭据 {self.token_file()}")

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
        """fresh 只认精确文件：下载通知传来的是每个具体文件，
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
            return {"ok": False, "error": "同步引擎不可用：缺少 blblbdy 模块"}
        if not self.authorized():
            return {"ok": False, "error": "尚未授权百度网盘，请先在弹窗里完成授权"}
        with self._lock:
            self._force_scan = True
        self._log("info", "手动触发扫描（本轮不受自动同步开关限制）")
        self.kick()
        return {"ok": True, "started": True,
                "hint": "已触发一次性扫描；自动同步开关未开启时只会跑这一轮"}

    # ---------------------------- 设置/记录备份 ----------------------------
    def _build_meta_backup(self, include_history=True):
        """构建与「备份导出」同格式的 JSON（可直接用备份导入恢复）。不含百度网盘凭据。"""
        cfg = self._load()
        app_cfg = {}
        try:
            full = self._db.load_user_config("default")
        except Exception:
            full = {}
        for k in BACKUP_CONFIG_KEYS:
            if k in full:
                app_cfg[k] = full.get(k)
        sync_cfg = dict(cfg)
        for k in _INTERNAL_CONFIG_KEYS:
            sync_cfg.pop(k, None)
        out = {
            "kind": "bili-downloader-backup",
            "version": 1,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": "cloud-auto-backup",
            "app_config": app_cfg,
            "sync_config": sync_cfg,
        }
        try:
            out["authors"] = _author_dir.export_authors()
        except Exception:
            out["authors"] = []
        if include_history:
            rows = []
            try:
                data = self._db.load_history(user="default", limit=None, offset=0, order="asc")
            except Exception as e:
                raise RuntimeError("读取下载历史失败，已中止备份：%s" % e)
            for r in (data or []):
                rows.append({
                    "data_dyid": str(r.get("data-dyid") or r.get("data_dyid") or ""),
                    "bvid": str(r.get("bvid") or ""),
                    "title": str(r.get("title") or ""),
                    "up_uid": str(r.get("up_uid") or ""),
                    "up_name": str(r.get("up_name") or ""),
                    "time": str(r.get("time") or ""),
                })
            out["history"] = rows
            out["history_count"] = len(rows)
        return out

    def _save_meta_state(self, **fields):
        with self._lock:
            cfg = self._load()
            cfg.update(fields)
            self._save(cfg)

    def _backup_meta(self, cfg, include_history=True, force_upload=False):
        with self._meta_lock:
            return self._backup_meta_locked(cfg, include_history=include_history,
                                            force_upload=force_upload)

    def _backup_meta_locked(self, cfg, include_history=True, force_upload=False):
        now = time.time()
        remote_dir, remote_file, remote_abs = self._meta_backup_remote(cfg)
        try:
            payload = self._build_meta_backup(include_history)
            raw = (json.dumps(payload, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
            if len(raw) > _META_BACKUP_MAX_BYTES:
                raise RuntimeError("备份数据超过 %dMB 上限（%.1fMB），请关闭“备份包含下载记录”或精简历史后重试"
                                   % (_META_BACKUP_MAX_BYTES // (1024 * 1024), len(raw) / 1048576.0))
            _hash_payload = dict(payload)
            _hash_payload.pop("exported_at", None)
            digest = hashlib.sha256((json.dumps(_hash_payload, ensure_ascii=False, indent=1) + "\n").encode("utf-8")).hexdigest()
            if (not force_upload and digest == str(cfg.get("meta_backup_last_hash") or "")
                    and cfg.get("meta_backup_last_ts")):
                # 内容没变才跳过上传；但要先确认远端 latest 还在。
                # 用户可能在网盘里删掉备份，若只信本地 hash 会永远不再上传。
                _still = False
                try:
                    _cli = self._client(cfg)
                    _still = bool(_cli is not None and _cli.exists(remote_abs))
                except Exception as e:
                    self._log("warn", "检查远端最新备份是否存在失败：%s" % str(e)[:160])
                if _still:
                    self._save_meta_state(meta_backup_last_ts=now, meta_backup_last_try_ts=now,
                                          meta_backup_last_error="")
                    return {"ok": True, "skipped": True, "ts": now, "file": remote_abs,
                            "size": len(raw),
                            "history_count": len(payload.get("history") or [])}
                self._log("info", "远端最新备份不存在或无法确认，重新上传")
            tmp_dir = os.path.join(self.credential_dir(), ".cache", "meta_backup")
            os.makedirs(tmp_dir, exist_ok=True)
            tmp_path = os.path.join(tmp_dir, _META_BACKUP_FILE_NAME)
            tmp = tmp_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, tmp_path)
            try:
                _rdir = (remote_dir + "/backup") if remote_dir else "backup"
                if not self._ensure_remote_dir(cfg, _rdir):
                    raise RuntimeError("创建备份远端目录失败")
                backup_abs_dir = "/apps/" + self.app_dir_name(cfg) + "/" + _rdir
                self._archive_meta_backup_before_overwrite(cfg, backup_abs_dir)
                _heavy = None
                try:
                    if self._heavy_io_getter is not None:
                        _heavy = self._heavy_io_getter()
                except Exception:
                    _heavy = None
                if _heavy is not None:
                    _heavy.acquire()
                try:
                    ok, err = self._upload_file(cfg, tmp_path, remote_file,
                                                timeout=int(cfg.get("upload_timeout") or 600))
                finally:
                    if _heavy is not None:
                        _heavy.release()
                if not ok:
                    raise RuntimeError(err or "上传失败")
                try:
                    self._prune_meta_backup_archives(cfg, backup_abs_dir)
                except Exception as e:
                    self._log("warn", "清理旧网盘备份异常：%s" % str(e)[:160])
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            self._save_meta_state(meta_backup_last_ts=now, meta_backup_last_try_ts=now,
                                  meta_backup_last_error="",
                                  meta_backup_last_file=remote_abs,
                                  meta_backup_last_hash=digest,
                                  meta_backup_last_size=len(raw))
            hist_note = ("含 %d 条下载记录" % len(payload.get("history") or [])) if include_history else "不含下载记录"
            self._log("info", "设置与下载记录备份已上传：%s（%s，%.0f KB）" % (
                remote_abs, hist_note, len(raw) / 1024.0))
            return {"ok": True, "skipped": False, "ts": now, "file": remote_abs,
                    "remote_file": remote_file, "size": len(raw),
                    "history_count": int(payload.get("history_count") or len(payload.get("history") or []))}
        except Exception as e:
            msg = str(e)[:300] or "备份失败"
            try:
                self._save_meta_state(meta_backup_last_try_ts=now, meta_backup_last_error=msg)
            except Exception:
                pass
            self._log("error", "设置与下载记录备份失败：%s" % msg)
            return {"ok": False, "error": msg, "ts": now, "file": remote_abs}

    def backup_meta_now(self):
        """手动立即备份设置与下载记录（不受自动开关/间隔限制）。"""
        if not self.installed():
            return {"ok": False, "error": "同步引擎不可用：缺少 blblbdy 模块"}
        cfg = self._load()
        if not self.authorized(cfg):
            return {"ok": False, "error": "尚未授权百度网盘，请先在弹窗里完成授权"}
        return self._backup_meta(cfg,
                                 include_history=bool(cfg.get("meta_backup_include_history", True)),
                                 force_upload=True)

    def _meta_backup_remote(self, cfg):
        remote_dir = str(cfg.get("remote_dir") or REMOTE_DEFAULT).strip("/")
        remote_file = (remote_dir + "/backup/" if remote_dir else "backup/") + _META_BACKUP_FILE_NAME
        remote_abs = "/apps/" + self.app_dir_name(cfg) + "/" + remote_file
        return remote_dir, remote_file, remote_abs

    def _archive_meta_backup_before_overwrite(self, cfg, backup_abs_dir):
        """上传新 latest 前把旧 latest 复制为时间戳归档文件，避免直接覆盖丢失旧版本。"""
        cli = self._client(cfg)
        if cli is None:
            return
        try:
            items = cli.list(backup_abs_dir, limit=1000)
        except Exception:
            return
        latest = _META_BACKUP_FILE_NAME
        ent = next((e for e in items if e.get("server_filename") == latest), None)
        if not ent or ent.get("isdir"):
            return
        base = time.strftime("%Y%m%d-%H%M%S")
        existing = {e.get("server_filename") for e in (items or []) if e.get("server_filename")}
        name = "blbl-backup-%s.json" % base
        i = 1
        while name in existing:
            name = "blbl-backup-%s-%d.json" % (base, i)
            i += 1
        try:
            cli.copy(backup_abs_dir.rstrip("/") + "/" + latest, backup_abs_dir,
                     newname=name, ondup="fail")
            self._log("info", "旧网盘备份已归档：%s" % name)
        except Exception as e:
            self._log("warn", "旧网盘备份归档失败（继续上传新备份）：%s" % str(e)[:160])

    def _prune_meta_backup_archives(self, cfg, backup_abs_dir, keep=None):
        """保留最近 keep 份备份（latest 占 1 份 + 时间戳归档 keep-1 份）。"""
        keep = int(keep or _META_BACKUP_KEEP)
        cli = self._client(cfg)
        if cli is None:
            return
        try:
            items = cli.list(backup_abs_dir, limit=1000)
        except Exception as e:
            self._log("warn", "读取网盘备份列表失败：%s" % str(e)[:160])
            return
        archives = sorted(
            [e.get("server_filename") for e in items
             if _META_BACKUP_ARCHIVE_RE.match(str(e.get("server_filename") or ""))],
            reverse=True)
        keep_arch = max(0, keep - 1)
        if len(archives) <= keep_arch:
            return
        old = archives[keep_arch:]
        try:
            cli.delete([backup_abs_dir.rstrip("/") + "/" + n for n in old])
            self._log("info", "清理旧网盘备份 %d 份：%s（共保留最近 %d 份）" % (
                len(old), ", ".join(old), keep))
        except Exception as e:
            self._log("warn", "清理旧网盘备份失败：%s" % str(e)[:160])

    def download_meta_backup(self):
        """从百度网盘下载最新设置/记录备份，校验 kind/版本后返回 payload（不直接应用）。"""
        if not self.installed():
            return {"ok": False, "error": "同步引擎不可用：缺少 blblbdy 模块"}
        cfg = self._load()
        if not self.authorized(cfg):
            return {"ok": False, "error": "尚未授权百度网盘，请先在弹窗里完成授权"}
        _rd, remote_file, remote_abs = self._meta_backup_remote(cfg)
        try:
            cli = self._client(cfg)
            if cli is None:
                raise RuntimeError("同步引擎不可用")
            raw = cli.download_bytes(remote_abs, max_bytes=_META_BACKUP_MAX_BYTES)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                raise RuntimeError("网盘备份不是合法 JSON")
            if not isinstance(payload, dict) or payload.get("kind") != "bili-downloader-backup":
                raise RuntimeError("网盘备份格式不匹配（kind 不符）")
            ver = payload.get("version", 1)
            if not isinstance(ver, int) or ver < 1 or ver > 1:
                raise RuntimeError("不支持的备份版本：%s" % ver)
            if "app_config" in payload and not isinstance(payload.get("app_config"), dict):
                raise RuntimeError("备份 app_config 格式不对")
            if "sync_config" in payload and not isinstance(payload.get("sync_config"), dict):
                raise RuntimeError("备份 sync_config 格式不对")
            if "history" in payload and not isinstance(payload.get("history"), list):
                raise RuntimeError("备份 history 格式不对")
            if "authors" in payload and not isinstance(payload.get("authors"), list):
                raise RuntimeError("备份 authors 格式不对")
            self._log("info", "已下载网盘备份：%s（%d 字节，导出时间 %s）" % (
                remote_abs, len(raw), payload.get("exported_at") or "未知"))
            return {"ok": True, "payload": payload, "size": len(raw),
                    "remote_file": remote_file, "remote_abs": remote_abs}
        except Exception as e:
            msg = str(e)[:300] or "下载备份失败"
            self._log("warn", "下载网盘备份失败：%s" % msg)
            return {"ok": False, "error": msg}

    def _maybe_backup_meta(self, cfg, force=False):
        if not cfg.get("meta_backup_enabled"):
            return
        now = time.time()
        last_ts = float(cfg.get("meta_backup_last_ts") or 0)
        last_try = float(cfg.get("meta_backup_last_try_ts") or 0)
        last_err = str(cfg.get("meta_backup_last_error") or "")
        interval = max(1, min(168, int(cfg.get("meta_backup_interval_hours") or 24))) * 3600
        if not force:
            if last_err and (now - last_try) < _META_BACKUP_RETRY_SECONDS:
                return
            if last_ts and (now - last_ts) < interval:
                return
        self._backup_meta(cfg, include_history=bool(cfg.get("meta_backup_include_history", True)))

    def _loop(self):
        while not self._stop.is_set():
            cfg = self._load()
            interval = max(_MIN_INTERVAL, int(cfg.get("interval_seconds") or 60))
            self._wake.wait(interval)
            if self._stop.is_set():
                break
            # 在同一把锁内完成 busy 检查、清 wake、取 force：
            # 否则检查完 busy 到 clear 之间 kick() 设置的唤醒会被清掉，白等一个 interval。
            # 若上一轮仍在跑，保留 wake（上传期间新下载的通知），下一轮立即再扫。
            with self._lock:
                if self._busy:
                    continue
                self._wake.clear()
                force = self._force_scan
                self._force_scan = False
            try:
                _cfg_now = self._load()
                if not (_cfg_now.get("enabled") or force):
                    continue
                # 上传时间窗：不在窗内就跳过本轮（自动同步、手动「立即扫描」都受限）。
                # 混合负载场景下把上传安排到空闲时段（如深夜），避免与下载/录播抢 CPU。
                if not in_upload_window(_cfg_now.get("upload_window")):
                    # 只记一次日志，避免每轮间隔都刷屏
                    if not self._window_logged:
                        self._window_logged = True
                        self._log("info", f"当前不在上传时间窗（{_cfg_now.get('upload_window')}）内，暂停自动上传")
                    continue
                self._window_logged = False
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
        processed = 0   # 本轮已处理（上传/跳过/失败）的文件数，用于进度条
        try:
            cfg = self._load()
            if not cfg.get("enabled") and not force:
                return
            if not self.installed():
                stat["error"] = "同步引擎不可用：缺少 blblbdy 模块"
                return
            if not self.authorized(cfg):
                stat["error"] = "尚未授权百度网盘（先在设置里完成授权）"
                return

            roots = self._roots()
            if not roots:
                stat["error"] = "没有可扫描的下载目录"
                try:
                    self._maybe_backup_meta(cfg)
                except Exception as e:
                    self._log("warn", "设置备份检查失败：%s" % str(e)[:160])
                return

            try:
                settle = max(0, int(cfg.get("settle_seconds", 300)))
            except Exception:
                settle = 300
            exts = set(cfg.get("exclude_suffixes") or [])
            now = time.time()
            t0 = now

            # 上轮"上传成功但删本地失败"的文件：先单独重试删除，避免谎报完成。
            for _retry_path in list(self._delete_retry):
                try:
                    if not os.path.exists(_retry_path):
                        self._delete_retry.discard(_retry_path)
                        continue
                    os.remove(_retry_path)
                    self._delete_retry.discard(_retry_path)
                    self._log("info", "重试删除本地文件成功：%s" % os.path.basename(_retry_path))
                except OSError as e:
                    self._log("warn", "重试删除本地文件仍失败：%s" % str(e)[:200])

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
                _rel, _expected_remote = self._remote_rel(cfg, root, path)
                if (state.get("status") in ("done", "skipped")
                        and str(state.get("remote") or "") == _expected_remote
                        and int(state.get("size") or -1) == st.st_size
                        and abs(float(state.get("mtime") or 0) - st.st_mtime) < 1.0):
                    stat["skipped"] += 1
                    continue
                if state.get("status") == "failed" and self._failed_waiting(state, st, now):
                    stat["skipped"] += 1
                    continue
                todo.append((root, path, st, state))
            # 上次被中断的 pending 文件优先续传，避免大文件排在许多小图之后干等
            todo.sort(key=_upload_todo_priority)
            stat["found"] = len(todo)

            _todo_slice = todo[:_MAX_UPLOADS_PER_SCAN]
            # 同一轮扫描内，同一远端目录只确认/创建一次（否则每个文件都做一次远端 mkdir 检查）
            ensured_dirs = set()
            remote_list_cache = {}
            for _idx, (root, path, st, state) in enumerate(_todo_slice):
                if self._stop.is_set():
                    break
                # 单轮总时限：一个 2GB 文件卡满 upload_timeout 也不能拖死整轮扫描。
                if time.time() - t0 > _SCAN_TIME_BUDGET:
                    _left = max(0, len(_todo_slice) - _idx)
                    self._log("info", "本轮同步达到 %ds 时限，剩余 %d 个文件下轮继续"
                              % (_SCAN_TIME_BUDGET, _left))
                    break
                # 实时进度：前端据此显示「同步中 3/9 · 文件名」
                todo_len = len(_todo_slice)
                self._progress = {"done": processed,
                                  "total": todo_len,
                                  "name": os.path.basename(path)[:60], "err": ""}
                try:
                    _ur = self._upload_one(cfg, root, path, st, state, ensured_dirs, remote_list_cache)
                    if _ur == "skipped":
                        stat["skipped"] += 1
                    elif _ur:
                        stat["uploaded"] += 1
                    else:
                        stat["failed"] += 1
                except RuntimeError as e:
                    # 凭据在扫描途中失效：立即中止本轮，不再逐个文件重复失败。
                    msg = str(e) or "上传异常"
                    if _is_auth_error(e) or "重新授权" in msg:
                        if "重新授权" not in msg:
                            msg = ("授权已失效，请重新授权：" + msg)[:260]
                        stat["error"] = msg
                        self._log("error", f"同步中止：{msg}")
                        break
                    stat["failed"] += 1
                    self._log("warn", f"上传失败：{msg}")
                processed += 1

            # 按「保留小时」清理已上传的本地文件（delete_local=true 且保留小时>0 时才做）
            try:
                self._cleanup_expired_local(cfg, roots)
            except Exception as e:
                self._log("warn", "按保留小时清理失败：%s" % str(e)[:200])

            # 清理「本地文件已消失」的孤儿同步记录（pending/done 残留）
            try:
                self._prune_missing_records()
            except Exception as e:
                self._log("warn", "清理孤儿同步记录失败：%s" % str(e)[:200])

            # 设置与下载记录备份：按间隔/内容变化自动上传，不受下载文件数量影响
            if not _is_auth_error(stat.get("error") or ""):
                try:
                    self._maybe_backup_meta(cfg)
                except Exception as e:
                    self._log("warn", "设置备份检查失败：%s" % str(e)[:160])

        except Exception as e:
            stat["error"] = str(e)[:300]
            self._log("error", f"同步失败：{e}")
        finally:
            with self._lock:
                self._busy = False
                self._last = stat
                # 本轮结束：保留最终计数，name 清空；err 留上一轮的错误供指示器显示
                self._progress = {"done": processed,
                                  "total": stat["found"],
                                  "name": "", "err": stat.get("error") or ""}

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

    def _remote_rel(self, cfg, root, path):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        remote_dir = (cfg.get("remote_dir") or REMOTE_DEFAULT).strip("/")
        return rel, sanitize_remote_rel(f"{remote_dir}/{rel}")

    def _upload_one(self, cfg, root, path, st, state, ensured_dirs=None, remote_list_cache=None):
        prev_state = dict(state or {})  # 调用方传入的旧状态（写 pending 之前），用于判断内容是否变化
        rel, remote_file = self._remote_rel(cfg, root, path)
        attempts = int(state.get("attempts") or 0) + 1
        self._db.sync_upsert(path, st.st_size, st.st_mtime, "pending",
                             remote_file, "", attempts)
        try:
            _rdir = os.path.dirname(remote_file)
            if ensured_dirs is None or _rdir not in ensured_dirs:
                if not self._ensure_remote_dir(cfg, _rdir):
                    raise RuntimeError("创建远端目录失败")
                if ensured_dirs is not None:
                    ensured_dirs.add(_rdir)
            # on_dup=skip：保留云端旧版本，不覆盖；skipped 不计入 done，
            # 因此 delete_local 清理阶段也不会误删本地文件。
            if str(cfg.get("on_dup") or "") == "skip":
                try:
                    cli = self._client(cfg)
                    if cli is not None:
                        _dir_abs = cli.app_root.rstrip("/") + ("/" + _rdir.strip("/") if _rdir else "")
                        _names = None if remote_list_cache is None else remote_list_cache.get(_dir_abs)
                        if _names is None:
                            _names = {str(e.get("server_filename") or "") for e in cli.list_all(_dir_abs)
                                      if isinstance(e, dict) and not e.get("isdir")}
                            if remote_list_cache is not None:
                                remote_list_cache[_dir_abs] = _names
                        if os.path.basename(remote_file) in _names:
                            self._db.sync_upsert(path, st.st_size, st.st_mtime, "skipped",
                                                 remote_file, "同名文件已跳过（保留云端旧版本）", 0)
                            self._log("info", f"远端已存在同名文件，跳过 {rel}（保留云端旧版本）")
                            return "skipped"
                except Exception as e:
                    if _is_auth_error(e):
                        raise
                    self._log("warn", f"检查远端同名文件失败，按覆盖上传：{str(e)[:160]}")
            # 拿重负载闸门后再真正上传（含 MD5 计算 + 网络传输）。
            # 与下载任务共享额度：下载在跑时上传会让行，反之亦然。
            _heavy = None
            try:
                if self._heavy_io_getter is not None:
                    _heavy = self._heavy_io_getter()
            except Exception:
                _heavy = None
            if _heavy is not None:
                _heavy.acquire()
            try:
                ok, err = self._upload_file(
                    cfg, path, remote_file,
                    timeout=int(cfg.get("upload_timeout") or 600))
            finally:
                if _heavy is not None:
                    _heavy.release()
            if not ok:
                raise RuntimeError(err or "上传失败")
            self._db.sync_upsert(path, st.st_size, st.st_mtime, "done",
                                 remote_file, "", 0)  # 成功后清零失败计数
            self._log("info", f"已上传 {rel} → /apps/{self.app_dir_name(cfg)}/{remote_file}")
            # 保留 0 小时 = 传完立即删；>0 交给本轮末尾的清理阶段按时间裁。
            # 录播文件按 record_retention_hours 判断是否立即删。
            if cfg.get("delete_local"):
                _is_rec = self._is_record_path(path)
                _limit = int((cfg.get("record_retention_hours") if _is_rec
                              else cfg.get("local_retention_hours")) or 0)
                if _limit <= 0:
                    self._try_delete_local(cfg, [root], path, st, rel)
            return True
        except Exception as e:
            if _is_auth_error(e):
                # 授权失效不是单个文件的问题：保留 pending 记录，中止整轮，
                # 避免把同一失效错误给几百个文件逐个记失败。
                self._log("error", f"上传因授权失效中止 {rel}：{str(e)[:200]}")
                raise
            msg = str(e)[:300]
            self._db.sync_upsert(path, st.st_size, st.st_mtime, "failed",
                                 remote_file, msg, attempts)
            self._log("error", f"上传失败 {rel}（第 {attempts} 次）：{msg}")
            return False

    def _try_delete_local(self, cfg, roots, path, st, rel, why=""):
        """删除一个已上传成功的本地文件，返回是否真的删了。

        三条保护：①二次 stat，上传期间内容变过就不删；②只删下载子目录里的文件
        （根目录顶层文件不动）；③删失败记进 _delete_retry，下一轮优先重试。
        """
        try:
            now_st = os.stat(path)
            if (now_st.st_size != st.st_size
                    or abs(now_st.st_mtime - st.st_mtime) >= 1.0):
                self._log("warn", "跳过删除本地文件（上传期间文件变化）：%s" % rel)
                return False
        except OSError:
            return False

        _roots = [os.path.abspath(r) for r in self._roots()]
        for r in (roots or []):
            try:
                _roots.append(os.path.abspath(r))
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
            return False

        try:
            os.remove(path)
        except OSError as e:
            self._delete_retry.add(path)
            self._log("warn", f"删除本地文件失败 {rel}（下一轮重试）：{e}")
            return False
        # 本地文件已删除：同步记录一并清掉。否则下一轮清理仍会拿到这些「文件不存在」
        # 的旧记录占满单轮 200 条名额，导致后面的文件永远轮不到删除（且「已同步」计数虚高）。
        try:
            self._db.sync_delete_paths([path])
        except Exception:
            pass
        _why = f"（{why}）" if why else ""
        self._log("info", f"已删除本地文件 {rel}{_why}")
        # 清理变空的父目录，但只清到「B站昵称」这一层（相对 _base 的第一段）为止：
        #   结构 <下载根>/<昵称>/<UP主或收藏夹>/<dynType>/<日期-标题>/<文件>
        #   删文件后向上清空目录，删掉 UP主 及其下所有空目录，保留 <下载根>/<昵称>/。
        # keep_last=False：连文件所在的最内层「日期-标题」空目录也一起删。
        _stop_base = _base
        try:
            _base_rel = os.path.relpath(path, _base).replace("\\", "/")
            _nick = _base_rel.split("/")[0]
            if _nick and _nick not in (".", ".."):
                _stop_base = os.path.join(_base, _nick)
        except ValueError:
            pass
        self._prune_empty_dirs(os.path.dirname(path), _stop_base, keep_last=False)
        return True

    def _is_record_path(self, path):
        """判断路径是否属于「录播」目录（<下载根>/<昵称>/录播/...）。"""
        try:
            norm = (path or "").replace("\\", "/")
            return "/录播/" in norm
        except Exception:
            return False

    def _cleanup_expired_local(self, cfg, roots):
        """按保留小时清理「上传完成已满 N 小时」的本地文件，返回删除个数。

        以 sync_files.ts（最后一次成功上传的时间戳）为准，不用文件 mtime ——
        文件可能是很久以前创建的、今天才传上去，按 mtime 会立刻被删。

        录播文件（路径含 /录播/）用 record_retention_hours，其余用 local_retention_hours。
        两者共享 delete_local 开关。

        0 小时 = 上传完成即可删（包括配置变更前已 done 的存量文件）；
        旧逻辑把 <=0 当成「不启用清理」跳过，并且查询截止时间取了两个保留期的
        最大值，导致「普通 0 小时 + 录播 1 天」时新上传的普通文件既不在查询范围、
        又因 0 小时被跳过，永远不会删。
        """
        if not cfg.get("delete_local"):
            return 0
        retention = int(cfg.get("local_retention_hours") or 0)
        rec_retention = int(cfg.get("record_retention_hours") or 0)
        now = time.time()
        if retention <= 0 or rec_retention <= 0:
            # 只要有一种类型是 0 小时，就需要把全部 done 记录纳入候选（按行再细分）
            cutoff = now
        else:
            # 取较早到期的天数查询，再按路径细分；用 min 而不是 max，
            # 否则短保留期的文件会被长保留期的截止时间漏掉
            cutoff = now - min(retention, rec_retention) * 3600
        try:
            rows = self._db.sync_done_before(cutoff)
        except Exception as e:
            self._log("warn", "查询待清理记录失败：%s" % str(e)[:200])
            return 0
        removed = 0
        for r in rows[:_MAX_CLEANUP_PER_SCAN]:
            path = r.get("path") or ""
            if not path or not os.path.isfile(path):
                continue          # 本地已经没了，无需处理
            is_record = self._is_record_path(path)
            hour_limit = rec_retention if is_record else retention
            # 该文件的实际上传时间是否已满它对应类型的小时数
            ts = float(r.get("ts") or 0)
            # 0 小时：已上传完成（done）即可删；>0 小时：必须满对应小时数
            if hour_limit > 0 and ts > time.time() - hour_limit * 3600:
                continue          # 还没满对应类型的小时数
            try:
                st = os.stat(path)
            except OSError:
                continue
            # 内容与记录不符说明后来又改过，等它重新上传后再按新时间算
            if (int(st.st_size) != int(r.get("size") or 0)
                    or abs(st.st_mtime - float(r.get("mtime") or 0)) >= 1.0):
                continue
            kind = "录播" if is_record else "普通"
            if self._try_delete_local(cfg, roots, path, st, os.path.basename(path),
                                      why=f"{kind}上传完成已满 {hour_limit} 小时"):
                removed += 1
        if removed:
            self._log("info", "按保留小时清理本地文件 %d 个（普通 %d 小时 / 录播 %d 小时）"
                      % (removed, retention, rec_retention))
        return removed

    def _prune_missing_records(self):
        """清理 sync_files 里的「孤儿记录」：本地文件已不存在，记录却还留着。

        典型场景：用户手动删了下载目录里的文件（比如录播），sync_files 里
        仍是 pending/done，导致前端「同步中」指示器永远不熄灭、表越积越脏。
        同步扫描只遍历本地存在的文件，永远碰不到这些孤儿，所以必须主动全表
        核对。每轮限量，避免表很大时拖慢扫描。
        """
        try:
            # 全量核对：以前只取最新 200 条（ORDER BY ts DESC），较早被手动删除的文件
            # 永远轮不到检查，残留记录越积越多。
            paths = self._db.sync_all_paths(limit=0)
        except Exception as e:
            self._log("warn", "查询同步记录失败：%s" % str(e)[:200])
            return 0
        missing = []
        for p in paths:
            if not p:
                continue
            if not os.path.isfile(p):
                missing.append(p)
        if not missing:
            return 0
        try:
            removed = self._db.sync_delete_paths(missing)
        except Exception as e:
            self._log("warn", "清理孤儿同步记录失败：%s" % str(e)[:200])
            return 0
        if removed:
            self._log("info", "清理已消失的本地文件同步记录 %d 条" % removed)
        return removed

    # ---------------- 上传（经 blblbdy）----------------
    # blblbdy 按百度现行 xpan 协议实现分片上传，实测 4–6MB/s，任意大小都支持。

    def _app_credentials(self):
        """读取百度应用凭据（使用用户自己的应用 key/secret）。

        优先级：环境变量 > 数据目录 <数据目录>/.baidu_app.json。
        """
        key = os.environ.get("BILI_DL_BAIDU_KEY") or ""
        sec = os.environ.get("BILI_DL_BAIDU_SECRET") or ""
        if key and sec:
            return key, sec
        try:
            p = self.credential_path(".baidu_app.json")
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return str(d.get("api_key") or ""), str(d.get("secret_key") or "")
        except Exception:
            return "", ""

    def _client_block_reason(self):
        """_client() 返回 None 的**具体**原因；可用时返回空串。

        以前「模块缺失」与「凭据缺失」共用一句「blblbdy 模块不可用」，
        实际排查时极具误导性：模块明明 import 成功，用户却被告知模块不可用，
        真正缺的是 .baidu_app.json 里的 AppKey/SecretKey。现在把两者分开，
        报错即原因。
        """
        if _blblbdy is None:
            return ("同步引擎模块 blbl/blblbdy.py 未能加载，"
                    "请确认文件存在且可被 Python 导入")
        key, sec = self._app_credentials()
        if not key or not sec:
            return ("未配置百度网盘应用凭据：请在 data/ 目录下创建 .baidu_app.json "
                    "（JSON 内含 api_key 与 secret_key 两个字段，文件权限 600），"
                    "或设置环境变量 BILI_DL_BAIDU_KEY 与 BILI_DL_BAIDU_SECRET")
        return ""

    def _client(self, cfg=None):
        """构造（并缓存）blblbdy 客户端。凭据未配置时返回 None。"""
        if _blblbdy is None:
            return None
        cfg = cfg or self._load()
        _timeout = int(cfg.get("upload_timeout") or 120)
        def _file_sig(p):
            try:
                _st = os.stat(p)
                return (int(_st.st_mtime_ns), int(_st.st_size))
            except OSError:
                return (0, 0)
        # 缓存键必须包含超时与凭据文件签名：否则改 upload_timeout / 备份导入新 token
        # 后仍复用旧客户端（旧超时或旧 token），表现为设置没生效/同步失败。
        _token_file = self.credential_path(".blblbdy_token.json")
        _app_file = self.credential_path(".baidu_app.json")
        ck = (self.base_dir, self.app_dir_name(cfg),
              int(cfg.get("upload_speed_limit") or 0), _timeout,
              _file_sig(_token_file), _file_sig(_app_file))
        cached = getattr(self, "_client_cache", None)
        if cached and cached[0] == ck and cached[1] is not None:
            return cached[1]
        key, sec = self._app_credentials()
        cli = None
        if key and sec:
            try:
                cli = _blblbdy.Blblbdy(
                    key, sec, token_file=_token_file,
                    app_dir_name=self.app_dir_name(cfg),
                    timeout=_timeout,
                    speed_limit=int(cfg.get("upload_speed_limit") or 0),
                    log=lambda lv, m: self._log(lv if lv in ("info", "warn", "error") else "info", m))
            except Exception as e:
                self._log("warn", f"blblbdy 初始化失败：{e}")
                cli = None
        self._client_cache = (ck, cli)
        return cli

    def app_dir_name(self, cfg=None):
        """应用目录名（远端路径为 /apps/<name>），默认 blblbdy。"""
        cfg = cfg or self._load()
        v = str(cfg.get("app_dir_name") or "").strip().strip("/")
        return v or DEFAULT_CONFIG["app_dir_name"]

    def _ensure_remote_dir(self, cfg, remote_dir):
        """创建远端目录（相对应用根目录，如 bilibili/<UP主>）。

        交给 blblbdy：它内部逐级检查存在性后再 create。
        百度对已存在目录不会报错而是自动改名加时间戳，不检查会堆垃圾目录。
        """
        cli = self._client(cfg)
        if cli is None:
            self._log("error", "无法创建远端目录：" + (self._client_block_reason() or "同步客户端不可用"))
            return False
        try:
            cli.mkdir(cli.app_root.rstrip("/") + "/" + (remote_dir or "").strip("/"))
            return True
        except Exception as e:
            if _is_auth_error(e):
                raise
            self._log("warn", f"mkdir {remote_dir} 失败：{e}")
            return False

    def _upload_file(self, cfg, local_path, remote_file, timeout=600):
        """上传单个文件到远端 <应用根>/<remote_file>，返回 (ok, 错误信息)。

        全部交给 blblbdy：它按百度现行 xpan 协议分片上传
        （precreate → superfile2 → create），自动处理分片域名故障切换与秒传。
        """
        cli = self._client(cfg)
        if cli is None:
            return False, (self._client_block_reason() or "同步客户端不可用，无法上传")

        def _progress(done, total, name):
            # 前端的 done/total 是「文件数」；单文件字节进度放到 bytes_* 里，
            # 不能覆盖成字节数，否则指示器会显示成 1048576/5000000。
            cur = dict(self._progress or {})
            cur["name"] = name
            cur["bytes_done"] = done
            cur["bytes_total"] = total
            cur["err"] = ""
            self._progress = cur

        # 续传状态文件：按远端路径固定命名放在 data/.cache/upload_resume/，
        # 进程重启/网络失败后同一文件可跳过已传分片（uploadid 失效时自动回退全新上传）。
        resume_path = None
        try:
            data_dir = getattr(db, "_DATA_DIR", "") or ""
            if data_dir and remote_file:
                resume_path = os.path.join(
                    data_dir, ".cache", "upload_resume",
                    hashlib.sha1(str(remote_file).encode("utf-8")).hexdigest()[:24] + ".json")
        except Exception:
            resume_path = None
        try:
            cli.upload(local_path, remote_file, timeout=timeout,
                       on_progress=_progress, resume_path=resume_path)
            return True, ""
        except Exception as e:
            if _is_auth_error(e):
                raise
            return False, str(e)[:300] or "上传失败"

    # ---------------------------- 授权 ----------------------------
    def auth_url(self):
        """授权页地址（用本项目自己的应用凭据生成）。"""
        cli = self._client()
        if cli is None:
            # 抛带具体原因的错误：HTTP 层会把它转成 500，但日志里能直接看到根因
            raise RuntimeError(self._client_block_reason() or "同步客户端不可用，无法生成授权链接")
        return cli.authorize_url()

    def authorize(self, code):
        """用用户粘贴的授权码换取 token。

        blblbdy 直接用应用自己的 SecretKey 向百度官方 token 端点兑换，
        不依赖任何第三方中转服务器。
        """
        code = (code or "").strip()
        if len(code) < 16:
            return {"ok": False, "error": "授权码看起来不完整，请重新复制"}
        cfg = self._load()
        cli = self._client(cfg)
        if cli is None:
            return {"ok": False, "error": self._client_block_reason() or "同步客户端不可用，无法授权"}
        try:
            cli.authorize_code(code)
        except Exception as e:
            self._log("error", f"授权失败：{e}")
            return {"ok": False, "error": str(e) or "授权失败，请检查授权码是否过期"}
        self._log("info", "百度网盘授权成功")
        # 授权成功即清掉上一轮「需要授权」的错误，否则指示器会一直红着。
        with self._lock:
            if self._last.get("error"):
                self._last["error"] = ""
                self._progress["err"] = ""
        self.kick()
        return {"ok": True, "message": "授权成功，已保存凭据"}

    def reset_auth(self):
        """取消百度网盘授权（删除本地 token 文件），用于更换账号。"""
        cli = self._client()
        removed = False
        for token in (self.token_file(),):
            try:
                if os.path.exists(token):
                    os.remove(token)
                    removed = True
            except OSError as e:
                self._log("error", f"删除网盘凭据失败：{e}")
                return {"ok": False, "error": f"删除凭据失败：{e}"}
        if cli is not None:
            cli._token = None
            cli._token_loaded = True
        self._client_cache = (None, None)   # 让下次重新读 token
        try:
            # 换账号后旧远端记录不属于当前账号，清掉以免误跳过/误删本地。
            self._db.sync_delete_paths(self._db.sync_all_paths())
        except Exception as e:
            self._log("warn", f"清理旧同步记录失败：{str(e)[:160]}")
        self._log("info", "已取消百度网盘授权" + ("（凭据已删除）" if removed else "（原本就未授权）"))
        return {"ok": True, "removed": removed}
