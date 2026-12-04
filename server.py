"""
server.py - HTTP 服务器（程序入口）
=====================================
用 Python 自带的 http.server 模块搭建一个 Web 服务器。
  - 提供前端网页（static/index.html）
  - 处理前端的 API 请求（搜索UP主、下载视频、下载动态、自动化下载等）

运行方式：python server.py
然后浏览器打开 http://localhost:8000
"""

import os
import json
import hmac
import secrets
import uuid
import time
import base64
import threading
import logging
from logging.handlers import TimedRotatingFileHandler
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import urllib.request

import bilibili
import db
import cloudsync
from bilibili import (
    BilibiliAPI, download_tasks, update_task, sanitize_filename, dyn_folder_type_from_dynamic,
    DownloadCancelled, cancel_task, is_cancelled, clear_cancel, clear_all_cancels, _classify_error, tasks_lock,
    get_task, snapshot_tasks, TASK_ACTIVE_STATUS,
)

try:
    import qrcode
    from io import BytesIO
    _QR_AVAILABLE = True
except Exception:
    _QR_AVAILABLE = False

# ========================================================
# 配置
# ========================================================

DEFAULT_PORT = 8000
# 实际监听端口：main() 里按 env BILI_DL_PORT → config["port"] → 8000 解析后覆盖。
# 以前这里是硬编码 8000，而自动下载又通过 http://127.0.0.1:8000 自调用复用队列，
# 改端口就静默全挂；现在两处都走 _server_base_url()，只有这一个来源。
# 未登录也允许访问的接口：只放「不需要任何数据、只为让前端判断要不要弹登录框」的那几个。
# 其余全部要求登录——尤其是 /api/config、/api/history、/api/status 这类会碰到用户数据或
# 写操作数据的接口（haoch1.me 实测：匿名 POST /api/history/clear 能清空默认用户历史）。
_ANON_ALLOWED = frozenset({
    "/api/health",  # Docker 健康探针：无用户数据、只读存活状态
    "/api/me",
    "/api/login",
    "/api/register",
    "/api/logout",
    # 扫码登录是认证入口本身，必须在登录前可访问（否则新部署拿不到二维码）。
    "/api/qr/generate",
    "/api/qr/poll",
    "/api/qr/status",
})

# 需要 B站 SESSDATA 才能工作的接口（搜索/看动态/看个人数据/提交下载等）。
# 用户明确要求：不填 SESSDATA 或不扫码登录，就不能用这些功能。
# 注意只包含「真的会打 B站接口」的路径；本地任务管理、历史、配置、扫码闭环
# 都不在此列——否则用户连设置 Cookie 的地方都进不来。
# 只拦「确实没填」这一种情况（后端判空）；「填了但已失效」由前端 verifyCookie
# 确认后拦截（仅 reason=expired 才拦，风控 blocked / 网络 error 放行+警告），
# 这样后端不必每个请求都打 B站 nav 接口，避免把临时风控刷成硬封。
_BILI_ROUTES = frozenset({
    "/api/search",
    "/api/videos",
    "/api/dynamics",
    "/api/video_pages",
    "/api/video_page_counts",
    "/api/self",
    "/api/watchlater",
    "/api/favorites",
    "/api/download/video",
    "/api/download/dynamic",
    "/api/auto/status",
})

# _has_users() 的缓存：users 表极小，但每个请求都查一次没必要。
_HAS_USERS_CACHE = None
_HAS_USERS_AT = 0.0
_HAS_USERS_TTL = 5.0

# 允许在没有访问令牌的情况下访问的接口（比 _ANON_ALLOWED 更窄，只有登录闭环本身）。
# 为什么要单独一个集合：令牌门禁（ACCESS_TOKEN）和登录门禁是两道独立的门。
# 服务器形态下 ACCESS_TOKEN 一定非空，如果登录接口也要令牌，那「令牌从哪来」就成了
# 死循环——以前是靠「打开首页无条件下发 cookie」来解开这个循环的，
# 而那等于把令牌发给任何一个匿名访客。
# 现在改成：登录闭环这 4 个接口免令牌，令牌只作为脚本/CLI 的独立入口，
# 浏览器侧则完全走账号密码，两条路互不依赖。
_TOKEN_EXEMPT = frozenset({
    "/api/health",  # 同上：令牌门禁也不能挡健康探针
    "/api/me",
    "/api/login",
    "/api/register",
    "/api/logout",
    # 同 _ANON_ALLOWED：浏览器扫码登录不能依赖令牌（首页已不再下发令牌 cookie）。
    "/api/qr/generate",
    "/api/qr/poll",
    "/api/qr/status",
})

# 库里已有账号时，是否允许陌生人自助注册。
# 服务器形态下应该关掉——否则谁都能注册一个账号进来（哪怕只能看到自己的数据，
# 也白白开了账号体系的口子）。默认关闭；需要开就在 config.json 里设
# "allow_register": true，或启动前设环境变量 BILI_DL_ALLOW_REGISTER=1。
_ALLOW_REGISTER_DEFAULT = False
_ALLOW_REGISTER_CACHE = None
_ALLOW_REGISTER_AT = 0.0
_ALLOW_REGISTER_TTL = 5.0

# /api/config 的写入白名单：前端「设置」页真正会改的键。
#
# 以前是 config.update(data) 全盘合并，任何键都能写进去，于是 host / port /
# access_token / insecure_tls 这些「能改变服务行为」的键也变成了可写——
# 跨站一个 text/plain 请求就能把 download_dir 指到任意路径、把 host 改成 0.0.0.0。
# 现在只放行这张表里的键，其余一律丢弃并在响应里回报 dropped_keys（便于排查）。
#
# 注意：sessdata 单独处理（脱敏值回传要拦），access_token / host / port /
# allow_register 只允许服务端或环境决定，因此都不在表里。
_CONFIG_WRITABLE_KEYS = frozenset({
    # 下载设置
    "download_dir", "folder_template", "file_template", "qn",
    "max_duration", "download_threads", "max_concurrent", "max_pages",
    "speed_limit", "proxy", "download_types",
    # 自动监控
    "auto_uids", "auto_cutoff_date", "auto_schedule_enabled", "auto_interval",
    "auto_cooldown_minutes",
    # 常用 UP 主
    "fav_ups",
    # 登录态
    "sessdata",
    # 通知 URL 属于自动监控通知，仍由 /api/config 写入；
    # 网盘同步的 enabled/remote_dir/delete_local/... 只走 /api/sync/config，
    # 以免两个入口互相覆盖（这里曾混入 5 个网盘键）。
    "notify_urls",
})

# 进程内自调用密钥：自动下载通过内部 HTTP 提交任务，但它既没有会话 cookie，
# 也不该为了内网调用去伪造登录。用一次性随机串认「自己人」。
# 只在内存里存在，不落盘、不进日志，重启即换。
_INTERNAL_TOKEN = secrets.token_urlsafe(24)
_INTERNAL_HEADER = "X-Internal-Token"

PORT = DEFAULT_PORT
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 云端同步（百度网盘）：main() 里创建并启动；测试或未启动状态下为 None
SYNC = None


def _is_internal_call(handler):
    """是否本进程发起的内部调用（自动下载提交任务用）。\n\n    用一次性随机串比对，且只在内存中，外部请求不可能猜到；\n    也不依赖会话，避免自动下载在内网自调用时被登录门禁挡住。\n    """
    tok = handler.headers.get(_INTERNAL_HEADER) or ""
    return bool(tok) and hmac.compare_digest(tok, _INTERNAL_TOKEN)


def _reset_has_users_cache():
    """账号表发生变化（注册）后立刻让门禁缓存失效。"""
    global _HAS_USERS_CACHE, _HAS_USERS_AT
    _HAS_USERS_CACHE = None
    _HAS_USERS_AT = 0.0


def _register_allowed():
    """库里已有账号时，是否还允许自助注册。

    解析顺序：环境变量 BILI_DL_ALLOW_REGISTER（1/true/yes 视为真）> config.json 的
    allow_register > 默认 False。缓存几秒，避免每个注册请求都读一次配置文件。
    """
    global _ALLOW_REGISTER_CACHE, _ALLOW_REGISTER_AT
    now = time.time()
    if (_ALLOW_REGISTER_CACHE is not None
            and now - _ALLOW_REGISTER_AT < _ALLOW_REGISTER_TTL):
        return _ALLOW_REGISTER_CACHE
    env = (os.environ.get("BILI_DL_ALLOW_REGISTER") or "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        val = True
    elif env in ("0", "false", "no", "off"):
        val = False
    else:
        try:
            val = bool(load_config().get("allow_register", _ALLOW_REGISTER_DEFAULT))
        except Exception:
            val = _ALLOW_REGISTER_DEFAULT
    _ALLOW_REGISTER_CACHE = val
    _ALLOW_REGISTER_AT = now
    return val


def _log_internal_error(method, path, exc):
    """记录 5xx 的真实原因到 stderr（服务器日志里能查），但不回吐给客户端。"""
    try:
        print(f"[500] {method} {path} -> {type(exc).__name__}: {exc}")
    except Exception:
        pass


def _kick_sync(paths=None):
    """通知同步线程有新文件（下载成功后调用，绝不抛异常影响下载）。

    paths 传入本次新落盘的目录/文件：同步线程会对这些路径跳过 settle 静默期，
    否则默认 300 秒内新文件永远不算「稳定」，下载完成通知等于白打。
    """
    if SYNC is not None:
        try:
            SYNC.kick(paths)
        except Exception:
            pass


STATIC_DIR = os.path.join(BASE_DIR, "static")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
LOGS_DIR = os.path.join(BASE_DIR, "logs")


def _sync_download_roots():
    """收集所有可能用到的下载目录：默认目录 + 各用户自定义 download_dir。

    网盘同步是全局的，扫描要覆盖全部用户，否则别人的下载不会被备份。
    """
    roots = [DOWNLOAD_DIR]
    try:
        for _name, cfg in (db.all_user_configs() or {}).items():
            d = str((cfg or {}).get("download_dir") or "").strip()
            if d:
                roots.append(d)
    except Exception:
        pass
    return roots


def _server_base_url():
    """本进程 HTTP 服务的自调用基址（自动下载的内部 HTTP 提交用）。"""
    return f"http://127.0.0.1:{PORT}"


def _is_loopback_host(host):
    """监听地址是否只对本机开放。非回环（0.0.0.0 / 局域网 IP）需要 token 鉴权。"""
    h = (host or "").strip().lower()
    return h in ("127.0.0.1", "localhost", "::1", "")


def _resolve_port(cfg=None):
    """端口解析优先级：环境变量 BILI_DL_PORT > config.json 的 port > 8000。"""
    env = (os.environ.get("BILI_DL_PORT") or "").strip()
    if env:
        try:
            return int(env), "env BILI_DL_PORT"
        except ValueError:
            pass
    try:
        raw = (cfg or {}).get("port")
        if raw:
            return int(raw), "config.port"
    except Exception:
        pass
    return DEFAULT_PORT, "default"


# 非回环监听时的访问令牌。None = 不需要鉴权（默认 127.0.0.1）。
# 由 main() 在 host 非回环时生成/读取 config["access_token"]，并注入 index.html，
# 同时以 SameSite=Strict 的 cookie 下发，浏览器后续请求自动携带。
ACCESS_TOKEN = None
_COOKIE_TOKEN = "bili_token"


def _get_access_token(cfg=None):
    """读取/生成访问令牌（持久化到 config.json，避免每次重启换令牌）。"""
    try:
        cfg = dict(cfg if cfg is not None else load_config())
        tok = (cfg or {}).get("access_token") or ""
        if tok:
            return tok
        tok = secrets.token_urlsafe(24)
        cfg["access_token"] = tok
        save_config(cfg)   # 注意 save_config 是整文件覆盖，必须先合并再写
        return tok
    except Exception:
        return ""


# ========================================================
# 日志系统（控制台 + 按天滚动文件）
# ========================================================

os.makedirs(LOGS_DIR, exist_ok=True)
_logger = logging.getLogger("bili-dl")
_logger.setLevel(logging.DEBUG)

# 控制台 handler
_console = logging.StreamHandler()
_console.setLevel(logging.INFO)
_console.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
_logger.addHandler(_console)

# 文件 handler（每天滚动，保留 7 天）
_file_handler = TimedRotatingFileHandler(
    os.path.join(LOGS_DIR, "server.log"),
    when="midnight", interval=1, backupCount=7, encoding="utf-8",
)
_file_handler.setLevel(logging.DEBUG)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))
_logger.addHandler(_file_handler)

# 静默 urllib / urllib3 的调试输出
logging.getLogger("urllib3").setLevel(logging.WARNING)

# 下载历史和配置的读写锁
_file_lock = threading.RLock()  # 可重入锁，允许 add_to_history 在读-改-写全程持锁

# 默认画质：1080P
_DEFAULT_QN = 80

# ========================================================
# 下载调度（并发队列）
#   用线程池限制同时下载数量：先下载一部分，完成的槽位腾出再派下一批，
#   避免批量下载时几十个任务同时堆出、界面卡顿、轮询 payload 暴涨。
# ========================================================
_download_executor = None
_executor_workers = 0
_executor_lock = threading.Lock()
MAX_CONCURRENT_CAP = 8              # 与 get_max_concurrent() 的上限一致
_concurrency_sem = None
_concurrency_sem_value = 0
DEFAULT_MAX_CONCURRENT = 2          # 默认同时下载数量（用户可在设置里调）
TASK_KEEP_DONE = 50                 # 自动清理后保留的已完成任务上限
TASK_AUTO_CLEANUP_THRESHOLD = 150   # 任务总数超过此值时触发自动清理

# ========================================================
# 扫码登录状态（内存态，重启即丢，符合「本地临时票据」语义）
#   _qr_state: {qrcode_key, image, expires_at, last_status, last_message}
#   expires_at 用于前端倒计时与后端过期判定（B站 默认 180 秒）
# ========================================================
_qr_lock = threading.Lock()
_qr_states = {}   # 按用户隔离：{user: state}，避免 A 扫码结果写到 B 的配置

def _get_qr_state(user=None):
    with _qr_lock:
        return _qr_states.setdefault(user or DEFAULT_USER,
                                     {"qrcode_key": None, "image": None, "expires_at": 0,
                                      "last_status": None, "last_message": ""})
QR_TTL = 180  # 秒，B站 二维码有效期



def get_max_concurrent():
    try:
        return max(1, min(8, int(load_config().get("max_concurrent", DEFAULT_MAX_CONCURRENT) or DEFAULT_MAX_CONCURRENT)))
    except Exception:
        return DEFAULT_MAX_CONCURRENT


def get_download_executor():
    """获取下载线程池（只建一次）。

    以前 max_concurrent 一变就 shutdown(wait=False) 再建新池：旧池里已排队/正在
    运行的任务无人接管，新旧两个池同时下载，实际并发能到 2×n，还会把任务卡死。
    现在固定池大小取上限 8，并发数交给 get_concurrency_semaphore() 的闸门控制。
    """
    global _download_executor
    with _executor_lock:
        if _download_executor is None:
            _download_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_CAP)
        return _download_executor


def get_concurrency_semaphore():
    """返回唯一的并发闸门；max_concurrent 变更时原地调整容量，不换对象。

    换信号量对象会让持有旧信号量的在途任务与新人任务各算各的额度，
    同样会突破并发上限。这里复用同一个 BoundedSemaphore，只增/减许可数。
    """
    global _concurrency_sem, _concurrency_sem_value
    n = get_max_concurrent()
    with _executor_lock:
        if _concurrency_sem is None:
            sem = threading.BoundedSemaphore(MAX_CONCURRENT_CAP)
            for _ in range(MAX_CONCURRENT_CAP - n):
                sem.acquire(blocking=False)
            _concurrency_sem, _concurrency_sem_value = sem, n
            return sem
        delta = n - _concurrency_sem_value
        applied = 0
        if delta > 0:
            for _ in range(delta):
                try:
                    _concurrency_sem.release()
                    applied += 1
                except ValueError:
                    break  # 已到初始上限
        elif delta < 0:
            for _ in range(-delta):
                if not _concurrency_sem.acquire(blocking=False):
                    break  # 许可都在途，下次再收
                applied += 1
        _concurrency_sem_value += applied
        return _concurrency_sem


def _autoclean_tasks():
    """任务总数过多时清理最旧的已结束任务（实现收敛到 bilibili.cleanup_finished_tasks）。"""
    return bilibili.cleanup_finished_tasks(
        max_total=TASK_AUTO_CLEANUP_THRESHOLD, keep=TASK_KEEP_DONE)


# ========================================================
# 多用户会话（内存态，TTL，重启失效；与 _qr_state 风格一致，零依赖）
# ========================================================

SESSION_TTL = 7 * 24 * 3600
_session_lock = threading.Lock()  # 保留以兼容旧引用；会话主体已持久化到 db.sessions
_sessions = {}  # 仅作兼容占位，真实会话以 SQLite 的 sessions 表为准


def _new_session(username):
    sid = secrets.token_hex(16)
    db.create_session(sid, username, time.time() + SESSION_TTL)
    return sid


def _get_session_user(sid):
    if not sid:
        return None
    try:
        return db.get_session(sid)
    except Exception:
        return None


def _del_sessions_for_user(username):
    """使指定用户的全部会话立即失效（改密/改角色/删号后调用）。"""
    if not username:
        return 0
    try:
        return db.delete_sessions_for_user(username)
    except Exception:
        return 0


def _del_session(sid):
    if sid:
        try:
            db.delete_session(sid)
        except Exception:
            pass


def _candidate_sids(handler):
    """按优先级返回请求携带的全部会话 ID（高优先级在前）。

    优先 __Host-sid（HTTPS 下的主 cookie），其次 sid（纯 HTTP 直连的降级写法）。
    早期版本不区分协议、在 http 下也下发 sid=；用户站点切到 HTTPS 后，浏览器会
    同时保留旧 sid 与新的 __Host-sid，且同一个 Cookie 头里较老的那个可能排在前面。
    过去只看第一个匹配项，一旦先撞上那条已失效的旧 sid，就会一直判成未登录 ——
    表现为「登录接口返回 ok、刷新页面又要重登」。所以这里返回候选列表，由
    _resolve_session 依次校验，能解析出用户的那条才算数。
    """
    c = handler.headers.get("Cookie", "")
    host_sids, plain_sids = [], []
    for p in c.split(";"):
        p = p.strip()
        if p.startswith("__Host-sid="):
            host_sids.append(p[len("__Host-sid="):])
        elif p.startswith("sid="):
            plain_sids.append(p[4:])
    return [s for s in (host_sids + plain_sids) if s]


def _current_sid(handler):
    sids = _candidate_sids(handler)
    return sids[0] if sids else None


def _resolve_session(handler):
    """返回 (sid, username)：取第一个能解析出有效会话的 Cookie，都没有则 (None, None)。"""
    for sid in _candidate_sids(handler):
        user = _get_session_user(sid)
        if user:
            return sid, user
    return None, None


def _del_session_all(handler):
    """登出时把所有候选会话都删掉，避免其它同名 cookie 残留继续有效。"""
    for sid in _candidate_sids(handler):
        _del_session(sid)


DEFAULT_USER = "default"


_req_user_local = threading.local()  # 自动携带"当前请求用户"，供 load_config/save_config 无参时取用


def _req_user(handler):
    """当前请求归属用户：已登录取会话用户，否则回落 default（游客兜底）。"""
    return getattr(handler, "current_user", None) or DEFAULT_USER


def load_config(user=None):
    """读取配置。user 为空 → 沿用当前请求用户（TLS），否则该用户独立配置。"""
    if user is None:
        user = getattr(_req_user_local, "user", None) or DEFAULT_USER
    return db.load_user_config(user or DEFAULT_USER)


def get_download_base(user=None):
    """下载根目录：优先用配置里的 download_dir，否则用默认 DOWNLOAD_DIR。

    user 必须显式传入的场景：executor 线程（_run_download）里没有 handler，
    _req_user_local 取不到当前用户，会退回 default 的下载目录 —— 多用户部署下
    别人的文件会落到 default 用户目录里。
    """
    d = (load_config(user).get("download_dir") or "").strip()
    return d or DOWNLOAD_DIR


def save_config(config, user=None):
    if user is None:
        user = getattr(_req_user_local, "user", None) or DEFAULT_USER
    db.save_user_config(user or DEFAULT_USER, config)


# ========================================================
# 动态分页缓冲（按 UID 缓存已拉取的动态，避免翻页重复请求 & 一次性狂拉触发风控）
# ========================================================
# ThreadingHTTPServer 每个请求新建 Handler 实例，分页状态必须放在模块级全局，
# 不能放在实例属性里。
_DYN_STATE = {}   # uid -> {"items":[parsed...], "offset":"", "has_more":bool, "cached_at":float}
_dyn_lock = threading.Lock()
_DYN_TTL = 300    # 缓冲 TTL（秒）：5 分钟，超时自动失效重新拉取
_DYN_MAX_UIDS = 64  # 缓冲最多保留多少个 UID 的动态；超出按最久未用淘汰（防内存无限增长）


def _evict_dyn_state_locked():
    """淘汰最久未用的 UID 缓冲（调用方必须已持 _dyn_lock）。

    以前只有「再次访问该 uid」时才会 pop 过期项 —— 多用户部署下
    每个被访问过的 uid 都留一份缓冲，内存随历史访问量线性增长且永不释放。
    """
    if len(_DYN_STATE) <= _DYN_MAX_UIDS:
        return
    # 先按 TTL 清过期项，仍超限再按 cached_at 从旧到新踢掉多余的
    now = time.time()
    for k in [k for k, v in _DYN_STATE.items() if v.get("cached_at") and now - v["cached_at"] > _DYN_TTL]:
        _DYN_STATE.pop(k, None)
    if len(_DYN_STATE) > _DYN_MAX_UIDS:
        overflow = len(_DYN_STATE) - _DYN_MAX_UIDS
        for k, _ in sorted(_DYN_STATE.items(), key=lambda kv: kv[1].get("cached_at", 0))[:overflow]:
            _DYN_STATE.pop(k, None)


def _reset_dyn_state(uid):
    """新搜索时清空该 UID 的动态缓冲，拿到最新数据"""
    with _dyn_lock:
        _DYN_STATE.pop(uid, None)


def _drop_expired_dyn_state(uid):
    """TTL 过期就丢弃该 UID 的缓冲（必须在补缓冲之前调用）。

    以前只在 _dyn_buffer_snapshot 里做过期判定，而 _api_dynamics 是
    「先 _ensure_dyn_buffer、再 snapshot」：
      ensure 看到旧缓冲还够（cached_at 里没到期判据）就直接 return，
      snapshot 随即发现过期、pop 掉并返回空 →
      结果页返回 0 条 + has_more=False，前端显示「没有更多动态了」，
      而这次翻页真正发的那个 B 站请求结果被整个丢弃。
    把过期判定前移，让 ensure 从空缓冲重新开始拉。
    """
    with _dyn_lock:
        st = _DYN_STATE.get(uid)
        if not st:
            return
        cached_at = st.get("cached_at", 0)
        if cached_at and time.time() - cached_at > _DYN_TTL:
            _DYN_STATE.pop(uid, None)


def _ensure_dyn_buffer(uid, api, target_count, max_batches=1):
    """确保缓冲里至少有 target_count 条动态；不够就按游标继续翻页拉取。
    网络 IO 在锁外进行，每批之间 sleep 0.3s 限流，避免连续请求触发 B站 -412/-799。
    按 id 去重，防止游标分页批间重叠导致重复。

    max_batches: 本次调用最多补几批（防止单个 HTTP 请求内连环打 B 站）。
    批量补拉后必须续期 cached_at，否则 TTL 从「首次创建」起算，
    活跃用户翻到第 N 页时缓冲照样整体过期，又撞上前面那种空页。
    返回本次实际补了几批，供调用方判断是否还要继续。
    """
    fetched = 0
    while fetched < max_batches:
        with _dyn_lock:
            st = _DYN_STATE.setdefault(uid, {"items": [], "offset": "", "has_more": True, "cached_at": time.time()})
            if len(st["items"]) >= target_count or not st["has_more"]:
                return fetched
            offset = st["offset"]
        # —— 在锁外做网络请求，避免持锁阻塞其他请求 ——
        try:
            batch, next_offset, has_more = api.fetch_dynamics_batch(uid, offset)
        except Exception:
            # 网络异常不置 has_more=False（下次调用仍可重试），仅回退本次翻页。
            # 但如果这是本轮的第一批、缓冲还是空的，就把异常抛出去：否则前端拿到
            # 0 条 + has_more=True 的空页，看起来像「这个 UP 没动态」，比报错更难排查。
            if fetched == 0:
                with _dyn_lock:
                    empty = not _DYN_STATE.get(uid, {}).get("items")
                if empty:
                    raise
            return fetched
        with _dyn_lock:
            st = _DYN_STATE.setdefault(uid, {"items": [], "offset": "", "has_more": True, "cached_at": time.time()})
            # 去重键：动态 id 唯一；同 bvid 仅对同类标签去重（投稿视频/动态视频），
            # 不互相过滤转发（type_label="转发"）与投稿视频（type_label="视频"）。
            existing = {d.get("id") for d in st["items"]}
            existing_bvid_labels = {}
            for d in st["items"]:
                if d.get("type") == "video" and d.get("bvid"):
                    lbl = d.get("type_label", "")
                    existing_bvid_labels.setdefault(d["bvid"], set()).add(lbl)
            for p in batch:
                pid = p.get("id")
                if not pid:
                    continue
                if pid in existing:
                    continue
                pbv = p.get("bvid") if (p.get("type") == "video" and p.get("bvid")) else None
                if pbv and pbv in existing_bvid_labels:
                    plbl = p.get("type_label", "")
                    if plbl in existing_bvid_labels[pbv]:
                        continue
                st["items"].append(p)
                existing.add(pid)
                if pbv:
                    existing_bvid_labels.setdefault(pbv, set()).add(p.get("type_label", ""))
            if not has_more or not next_offset:
                st["has_more"] = False
            else:
                st["offset"] = next_offset
            st["cached_at"] = time.time()  # 每次补批次续期，避免活跃用户被 TTL 误伤
            _evict_dyn_state_locked()
        fetched += 1
        if not batch:
            # 空批次（B 站返回空列表或全被去重）→ 视为到底，停止继续翻
            with _dyn_lock:
                _DYN_STATE.setdefault(uid, {"items": [], "offset": "", "has_more": True, "cached_at": time.time()})["has_more"] = False
            return fetched
        time.sleep(0.3)  # 限流保护
    return fetched


def _dyn_buffer_snapshot(uid):
    """读取缓冲快照：已解析列表、是否还有更多、累计条数、图文(type==image)条数。
    如果缓冲已超过 TTL，视为失效并清空，让调用方重新拉取。

    返回的 items 是浅拷贝：调用方会往元素上写 downloaded 等按用户不同的字段，
    直接返回 st["items"] 会让这些字段留在共享缓冲里，导致 A 用户的已下载标记被 B 用户看到。
    """
    with _dyn_lock:
        st = _DYN_STATE.get(uid, {"items": [], "offset": "", "has_more": False})
        cached_at = st.get("cached_at", 0)
        if cached_at and time.time() - cached_at > _DYN_TTL:
            _DYN_STATE.pop(uid, None)
            st = {"items": [], "offset": "", "has_more": False}
        # 元素也要拷贝：只复制列表的话，元素仍是共享引用，
        # 调用方写 d["downloaded"] 依然会留在缓冲里被别的用户看到。
        items = [dict(d) for d in st["items"]]
        return (
            items,
            st["has_more"],
            len(items),
            sum(1 for d in items if d.get("type") == "image"),
        )


def _dyn_type_label(d):
    """计算动态的类型标签（与前端 dy-type 徽章、筛选标签一致）：
    充电专属 > 联合投稿 > 动态视频/投稿视频 > 图文/文字/转发等默认标签。
    联合投稿是基于内容关键词的「互斥」分类，优先级与前端 getDynTypeLabel 对齐，
    保证计数互斥、徽章与筛选分类一致（不再既计入真实类型又计入联合投稿）。"""
    if d.get("charge_only"):
        return "充电专属"
    if _is_joint_submission(d):
        return "联合投稿"
    if d.get("type_label") == "视频" and d.get("dyn_video_type"):
        return d["dyn_video_type"]
    return d.get("type_label") or "其他"


# 联合投稿分类的抓取关键词（标题/正文含其一即归为联合投稿）
JOINT_SUBMISSION_KEYWORDS = ("合作视频", "联合投稿")

def _is_joint_submission(d):
    """联合投稿分类：动态标题或正文含关键词「合作视频」或「联合投稿」。
    与类型标签（投稿视频/动态视频/图文…）正交——联合投稿可以是其中任意一种类型。"""
    blob = f"{d.get('title') or ''}\n{d.get('text') or ''}"
    return any(kw in blob for kw in JOINT_SUBMISSION_KEYWORDS)

def _dyn_type_counts(items):
    """统计整个缓冲里各类型标签的数量（TAB 级筛选栏的计数来源）"""
    counts = {}
    for d in items:
        label = _dyn_type_label(d)
        counts[label] = counts.get(label, 0) + 1
    # 联合投稿：基于内容关键词的「正交」分类，与上面类型独立统计
    joint = sum(1 for d in items if _is_joint_submission(d))
    if joint:
        counts["联合投稿"] = joint
    return counts


def _fallback_videos_from_dynamics(uid, api, page, per_page=12):
    """视频列表接口(arc/search)受限时的降级数据源：从动态缓冲提取视频类动态。
    动态缓冲按需翻页拉取（_ensure_dyn_buffer 自带限流），过滤 type=="video"
    且 type_label=="视频" 的条目（投稿视频/动态视频，不含转发），转成视频卡
    结构返回。返回 (videos, total, has_more)。
    """
    _ensure_dyn_buffer(uid, api, max(page * per_page, 12), max_batches=3)
    items, has_more, loaded, _ = _dyn_buffer_snapshot(uid)
    dyn_videos = [
        d for d in items
        if d.get("type") == "video" and d.get("type_label") == "视频"
    ]
    total = len(dyn_videos)
    start = (page - 1) * per_page
    page_items = dyn_videos[start:start + per_page]
    videos = []
    for d in page_items:
        videos.append({
            "bvid": d.get("bvid", ""),
            "title": d.get("title", ""),
            "cover": d.get("cover", ""),
            "duration": d.get("duration", ""),
            "play": 0,  # 动态流不提供播放量，前端显示 ▶ 0
            "created": d.get("timestamp", 0),
            "description": "",
            "charge_only": d.get("charge_only", False),
            "dyid": d.get("id", ""),  # 动态id，供已下载判断（动态历史按 data-dyid）
            "fallback": True,
        })
    return videos, total, has_more

# ========================================================
# 自动化下载后台线程
# ========================================================

_auto_busy = False  # 检查是否进行中（用于前端"运行中"指示器）

# 自动化下载实时日志缓冲（前端轮询拉取）
_auto_log = []            # 最近日志，元素 {"id","ts","msg","level","user"}
_auto_log_seq = 0
_auto_log_lock = threading.Lock()
_auto_log_user = threading.local()  # 后台任务把所属用户写入这里，auto_log 自动带上
# 串行化所有"检查"操作（手动检查 / 立即检查 / 定期检查），避免并发线程同时下载同一UP
# 导致重复下载、历史误判和 part 文件/视频流竞争（[Errno 2] / "视频流文件不存在"）。
_auto_check_lock = threading.Lock()

# 后台定时调度器：每个启用自动监控的用户各一条 Timer（user -> Timer）。
# 后台 Timer 线程没有请求上下文，若只按 default 建一条，登录账号（非 default）
# 打开开关后实际跑的却是 default 的空监控列表 —— 因此改为按账号各一条。
_auto_schedule_timers = {}      # user -> threading.Timer（或 True 占位）
_auto_schedule_lock = threading.Lock()

DEFAULT_AUTO_INTERVAL = 1800    # 默认 30 分钟
MIN_AUTO_INTERVAL = 300         # 最短 5 分钟，防止误设过短触发风控


def _safe_auto_interval(cfg):
    """安全解析自动检查间隔：非法值回落到默认值，不让一次手滑毁掉整条调度链。"""
    try:
        v = int(cfg.get("auto_interval", DEFAULT_AUTO_INTERVAL) or DEFAULT_AUTO_INTERVAL)
        return max(MIN_AUTO_INTERVAL, v)
    except Exception:
        try:
            auto_log(f"auto_interval 配置非法（{cfg.get('auto_interval')!r}），已回落到 {DEFAULT_AUTO_INTERVAL} 秒", "warn")
        except Exception:
            pass
        return DEFAULT_AUTO_INTERVAL


def _sanitize_auto_uids(uids):
    """清洗监控列表：只保留数字 UID、去重保序、忽略空项/畸形结构。

    前端虽已做正则校验，但 /api/config 可被脚本直接调用，
    后端必须自己把关，否则 "abc" / {"uid": "../x"} 会打进 B站接口。
    """
    out, seen = [], set()
    for u in uids or []:
        v = u.get("uid") if isinstance(u, dict) else u
        v = str(v or "").strip()
        if not v.isdigit() or v in seen:
            continue
        seen.add(v)
        if isinstance(u, dict):
            item = dict(u)
            item["uid"] = v
            out.append(item)
        else:
            out.append(v)
    return out


def _auto_notify(cfg, label, total_new):
    """自动检查结束后推送通知（webhook / Server酱 / 企业微信等）。

    配置 notify_urls（逗号分隔的 URL 列表，支持 query 占位）：
      - 普通 webhook：POST JSON {event, label, total_new, time}
      - Server酱(https://sctapi.ftqq.com/SCTxxxx.send)：GET ?title=...&desp=...
    未配置 notify_urls 则静默跳过。任意单条推送失败不影响其余。
    """
    raw = (cfg.get("notify_urls") or "").strip()
    if not raw:
        return
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    urls = [u.strip() for u in raw.split(",") if u.strip()]
    payload = {"event": "auto_check_done", "label": label, "total_new": total_new, "time": now}
    for u in urls:
        try:
            if "sctapi.ftqq.com" in u or "sc.ftqq.com" in u:
                # Server酱：GET，title/desp 做 URL 编码
                title = urllib.parse.quote(f"[{label}] 自动下载完成")
                desp = urllib.parse.quote(f"时间：{now}\n本次新增：{total_new} 条")
                url = u + (f"&title={title}&desp={desp}" if "?" in u else f"?title={title}&desp={desp}")
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=10) as resp:
                    auto_log(f"通知已发送(Server酱) 状态={resp.status}")
            else:
                # 普通 webhook：POST JSON
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    u, data=data,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    auto_log(f"通知已发送(webhook {_mask_url(u)}) 状态={resp.status}")
        except Exception as e:
            # 异常信息里也常带完整 URL（urllib 会把地址写进报错文本），一并打码
            auto_log(f"通知发送失败({_mask_url(u)}): {e}", "error")


def _do_auto_check(label="定时检查", user=None):
    """执行一次完整的自动化检查（所有启用 UP 主）。
    供手动触发和定时调度共用，内部加锁保证串行。
    label: 日志前缀（"手动检查"/"定时检查"）。
    user: 归属用户。后台线程没有 handler，_req_user_local 取不到当前用户，
          不显式传就会读 default 的配置、把下载记到 default 名下。
    """
    _user = user or DEFAULT_USER
    _auto_log_user.user = _user
    global _auto_busy
    _auto_busy = True
    if not _auto_check_lock.acquire(timeout=300):
        auto_log("上一次自动化检查仍在执行（超过 5 分钟），跳过本次", "warn")
        _auto_busy = False
        return
    try:
        cfg = load_config(_user)
        uids = _sanitize_auto_uids(cfg.get("auto_uids") or [])
        if not uids:
            auto_log("监控列表为空或全部无效，跳过检查")
            return
        cookie = cfg.get("sessdata", "")
        proxy = cfg.get("proxy", "")
        # 注：拉动态列表不下载，speed_limit 对 fetch_dynamics_batch 无意义，故不传（下载由 _run_download 内部另行读取）。
        api = BilibiliAPI(cookie, proxy=proxy) if cookie else BilibiliAPI(proxy=proxy)
        seen = set()
        total_new = 0
        for u in uids:
            if not isinstance(u, dict):
                uid = str(u) if u else ""
                uname = uid
            else:
                if not u.get("enabled", True):
                    continue
                uid = u.get("uid", "")
                uname = u.get("name", uid)
            if uid:
                auto_log(f"{label} {uname}({uid})")
                total_new += _auto_download_up(api, uid, uname, seen, user=_user)
        auto_log(f"{label}完成，本次新增 {total_new} 条")
    except Exception as e:
        auto_log(f"{label}异常: {e}", "error")
    finally:
        _auto_check_lock.release()
        _auto_busy = False
    # 完成通知必须放在检查锁外：每条 webhook 可能同步等待 10 秒，
    # 放在锁内会把后续所有定时/手动检查一起堵住。
    try:
        _auto_notify(cfg, label, total_new)
    except Exception:
        pass


def _schedule_next_check(user=None):
    """安排下一次定时检查（由前一次检查完成时调用，形成闭环）。
    user 必须显式落到具体账号：后台 Timer 线程没有请求上下文，
    load_config() 不传 user 会回落到 default，导致登录账号的监控永远不跑。
    """
    _u = user or DEFAULT_USER
    try:
        cfg = load_config(_u)
        if not cfg.get("auto_schedule_enabled", False):
            auto_log("定时检查已关闭，停止调度")
            with _auto_schedule_lock:
                t = _auto_schedule_timers.pop(_u, None)
                if t and t is not True:
                    t.cancel()
            return
        interval = _safe_auto_interval(cfg)
        with _auto_schedule_lock:
            old = _auto_schedule_timers.get(_u)
            if old and old is not True:
                old.cancel()  # 换掉旧 Timer，避免重入时出现两条链
            t = threading.Timer(interval, lambda: _run_scheduled_check(_u))
            t.daemon = True
            _auto_schedule_timers[_u] = t
            t.start()
        auto_log(f"下一次定时检查: {interval // 60} 分钟后（账号 {_u}）")
    except Exception as e:
        with _auto_schedule_lock:
            old = _auto_schedule_timers.pop(_u, None)
            if old and old is not True:
                old.cancel()
        auto_log(f"安排定时检查失败（账号 {_u}）：{e}", "error")
        # 不 raise：调度链即便出错也要能自愈，见 _run_scheduled_check 的 finally 保底


def _run_scheduled_check(user=None):
    """定时器回调：执行检查，无论成功失败都安排下一次（异常不终结调度链）。"""
    _u = user or DEFAULT_USER
    try:
        _do_auto_check(label="定时检查", user=_u)
    except Exception as e:
        auto_log(f"定时检查异常（账号 {_u}）：{e}", "error")
    finally:
        # 关键：即便本次检查抛异常，也要重新排下一次，否则整条链永久静默停摆
        try:
            _schedule_next_check(user=_u)
        except Exception as e:
            auto_log(f"重建定时检查失败（账号 {_u}）：{e}", "error")


def start_auto_scheduler():
    """启动定时检查调度器（由 main() 调用）。
    遍历所有用户配置，为每个打开 auto_schedule_enabled 的账号各起一条 Timer；
    已启动的账号幂等跳过。这样登录账号不叫 default 时也能正常自动下载。
    """
    users = [DEFAULT_USER]
    try:
        users.extend(u["username"] for u in db.list_users())
    except Exception:
        pass
    for _u in dict.fromkeys(users):
        cfg = load_config(_u)
        if not cfg.get("auto_schedule_enabled", False):
            continue
        with _auto_schedule_lock:
            if _u in _auto_schedule_timers:
                continue
            _auto_schedule_timers[_u] = True  # 占位，防重入
        # 首次不立即检查，等一个间隔后再开始（避免启动时立即消耗请求额度）
        _schedule_next_check(user=_u)


def stop_auto_scheduler(user=None):
    """停止定时检查调度器。user=None 停全部；传用户名只停该账号那条。"""
    global _auto_schedule_timers
    with _auto_schedule_lock:
        targets = list(_auto_schedule_timers.keys()) if user is None else [user]
        for _u in targets:
            t = _auto_schedule_timers.pop(_u, None)
            if t and t is not True:
                t.cancel()


def auto_log(msg, level="info"):
    """记录一条自动化日志：同时输出到控制台/文件、存入环形缓冲供前端轮询展示"""
    global _auto_log_seq
    with _auto_log_lock:
        _auto_log_seq += 1
        _auto_log.append({
            "id": _auto_log_seq,
            "ts": time.strftime("%H:%M:%S"),
            "msg": msg,
            "level": level,
            "user": getattr(_auto_log_user, "user", DEFAULT_USER),
        })
        # 仅保留最近 1000 条，避免内存无限增长
        if len(_auto_log) > 1000:
            del _auto_log[:len(_auto_log) - 1000]
    if level == "error":
        _logger.error(msg)
    else:
        _logger.info(msg)


# 单 UP 主自动检查连续失败计数（用于风控冷却退避，见 _auto_download_up）
_auto_fail_count = {}
_auto_fail_time = {}


def _auto_submit(kind, params, retry_on_full=True):
    """通过内部 HTTP 复用统一下载队列（与前端点击下载走完全相同的代码路径）。

    这样自动下载也能：进「下载任务」面板（可见 / 可取消 / 重试）、使用全局画质 / 文件夹 /
    文件设置、独立缓存目录、与手动下载行为完全一致。
    kind: 'video' | 'dynamic'。server 是 ThreadingHTTPServer，内部 HTTP 自调用会开新线程处理，
    不会死锁。

    地址不再写死 127.0.0.1:8000，而是走 _server_base_url()（PORT 由 env/config 解析，
    绑定后以真实端口回填），因此改端口不会再让自动下载静默全挂。
    """
    url = f"{_server_base_url()}/api/download/{kind}"
    data = json.dumps(params, ensure_ascii=False).encode("utf-8")

    def _do_post():
        # 自带 X-Access-Token：非回环监听时 _guard 只认令牌，
        # 而自调用没有会话 cookie，不带令牌会被 401 挡住（自动下载静默全挂）。
        headers = {"Content-Type": "application/json", _INTERNAL_HEADER: _INTERNAL_TOKEN}
        if ACCESS_TOKEN:
            headers["X-Access-Token"] = ACCESS_TOKEN
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw) if raw else {}
            except Exception:
                payload = {}
            if payload.get("error"):
                auto_log(f"自动提交被拒绝({kind}): {payload['error']}", "error")
                return False
            if payload.get("already_downloaded"):
                # 已存在（多因历史归错 default）——不是失败，但不该记成「本次新增」
                return False
            if not payload.get("task_id"):
                auto_log(f"自动提交未获得任务ID({kind}): {raw[:200]}", "error")
                return False
            return True

    try:
        return _do_post()
    except urllib.error.HTTPError as e:
        # 队列满：做 1 次轻量延迟重试（其他错误直接失败）
        if retry_on_full and getattr(e, "code", 0) == 429:
            auto_log(f"自动提交队列已满({kind})，2 秒后重试 1 次")
            time.sleep(2)
            try:
                return _do_post()
            except Exception as e2:
                auto_log(f"自动提交下载重试失败({kind}): {e2}", "error")
                return False
        auto_log(f"自动提交下载失败({kind}): {e}", "error")
        return False
    except Exception as e:
        auto_log(f"自动提交下载失败({kind}): {e}（服务地址 {_server_base_url()}）", "error")
        return False


def _auto_download_up(api, uid, uname, seen=None, user=None):
    """自动下载UP主的最新内容（遵循下载类型设置）。
    逐批检查，遇到全部已下载的批就停止，不继续向后翻。
    seen: 本次检查的去重集合（跨UP主共享）。
    user: 归属用户。自动检查跑在后台线程里，没有 handler，
          _req_user_local 取不到当前用户，必须显式传下来，
          否则去重查询和提交的下载都会落到 default 用户名下。
    """
    if seen is None:
        seen = set()
    _user = user or DEFAULT_USER
    try:
        cfg = load_config(_user)
        types = cfg.get("download_types") if "download_types" in cfg else ["投稿视频", "动态视频", "图文", "文字", "转发", "联合投稿"]
        cookie = cfg.get("sessdata", "")
        # 风控冷却：连续失败达到阈值则该 UP 冷却 N 分钟，本次跳过（避免被风控时全量狂打）
        cooldown_min = int(cfg.get("auto_cooldown_minutes", 30) or 0)
        # 多 P 集数上限：0 表示不限（仅视频类生效）
        max_pages = int(cfg.get("max_pages", 0) or 0)

        # 起始日期过滤
        cutoff_end = None
        cd = cfg.get("auto_cutoff_date", "")
        if cd:
            try:
                from datetime import datetime
                cutoff_end = datetime.strptime(cd, "%Y-%m-%d").timestamp() + 86400
            except Exception:
                pass

        # —— 风控冷却检查 ——
        if cooldown_min > 0 and uid in _auto_fail_time:
            last_fail = _auto_fail_time[uid]
            fails = _auto_fail_count.get(uid, 0)
            if fails >= 3 and (time.time() - last_fail) < cooldown_min * 60:
                auto_log(f"{uname}({uid}): 近期连续失败 {fails} 次，冷却中（{cooldown_min} 分钟），本次跳过")
                return 0
            elif fails >= 3 and (time.time() - last_fail) >= cooldown_min * 60:
                # 冷却结束，重置计数再试
                _auto_fail_count[uid] = 0
                _auto_fail_time.pop(uid, None)

        offset = ""
        total_new = 0
        empty_batch_count = 0  # 连续空批计数，稳定后停止

        for batch_no in range(1, 51):  # 安全上限 50 批
            dyns, next_offset, has_more = api.fetch_dynamics_batch(uid, offset)
            if not dyns:
                empty_batch_count += 1
                if empty_batch_count >= 3:
                    break
                if not has_more:
                    break
                offset = next_offset or ""
                if not offset:
                    break
                continue

            empty_batch_count = 0
            # cutoff_date 早停：整批动态都比截止日期还老时，后续批次只会更老，
            # 直接停。否则这些批全被日期过滤 → passed_filter=False → 一路翻满 50 批，
            # 每轮每 UP 空打 50 次接口，既费额度又极易触发风控。
            all_older_than_cutoff = False
            if cutoff_end is not None and dyns:
                _times = [int(d.get("timestamp") or 0) for d in dyns]
                if _times and max(_times) <= cutoff_end:
                    all_older_than_cutoff = True
            # passed_filter：本批是否有「通过类型+日期过滤」的动态。
            # 与旧版 batch_all_old（是否有提交下载）不同 —— 即便本批全因类型/日期被跳过，
            # 只要确实扫到了「该类型/日期范围内」的动态，就不应误判整批已下载而 break，
            # 否则可能漏掉排在批后面、真正通过过滤的新内容。
            passed_filter = False
            sub_new = 0

            for d in dyns:
                dtype = d.get("type", "")
                # 类型标签映射
                if d.get("charge_only"):
                    label = "充电专属"
                elif _is_joint_submission(d):
                    label = "联合投稿"
                elif dtype == "video":
                    label = "动态视频"
                elif dtype == "image":
                    label = "图文"
                elif dtype == "text":
                    label = "文字"
                elif dtype == "forward":
                    label = "转发"
                else:
                    label = "未知"

                # 日期过滤
                if cutoff_end is not None:
                    pub_ts = d.get("timestamp") or 0
                    if not pub_ts or int(pub_ts) <= cutoff_end:
                        continue
                # 类型过滤
                if label not in types:
                    continue

                # 已通过类型+日期过滤，标记本批确有相关内容（用于「提前停」判据）
                passed_filter = True

                # 去重检查（按归属用户）
                is_old = False
                if dtype == "video" and d.get("bvid"):
                    is_old = db.is_downloaded(data_dyid=str(d.get("id", "")), bvid=str(d.get("bvid", "")), user=_user)
                elif dtype == "forward" and d.get("bvid"):
                    is_old = db.is_downloaded(data_dyid=str(d.get("id", "")), bvid=str(d.get("bvid", "")), user=_user)
                else:
                    did = d.get("id", "")
                    is_old = bool(did) and db.is_downloaded(data_dyid=did, user=_user)

                if is_old:
                    continue

                sub_new += 1

                # --- 提交下载 ---
                if dtype == "video" and d.get("bvid"):
                    bvid = d["bvid"]
                    # 原创视频与转发视频用不同 key 区分，避免互相“吃掉”下载
                    key = ("video", bvid)
                    if key in seen:
                        continue
                    seen.add(key)
                    params = {
                        "dynamic": d,
                        "title": (d.get("title") or d.get("text") or "")[:30],
                        "username": uname, "uid": uid, "cookie": cookie,
                        "task_type": "dynamic", "max_pages": max_pages,
                        "user": _user,
                    }
                    if _auto_submit("dynamic", params):
                        auto_log(f"{label} 已提交下载: {bvid} {d.get('title','')}")
                        total_new += 1
                    else:
                        auto_log(f"{label} 提交失败: {bvid}", "error")
                elif dtype == "forward" and d.get("bvid"):
                    bvid = d["bvid"]
                    key = ("forward", bvid)
                    if key in seen:
                        continue
                    seen.add(key)
                    params = {
                        "bvid": bvid,
                        "title": d.get("title", ""),
                        "username": uname, "uid": uid,
                        "dynType": dyn_folder_type_from_dynamic(d),
                        "cookie": cookie, "task_type": "video", "max_pages": max_pages,
                        "user": _user,
                    }
                    if _auto_submit("video", params):
                        auto_log(f"{label} 已提交下载: {bvid} {d.get('title','')}")
                        total_new += 1
                    else:
                        auto_log(f"{label} 提交失败: {bvid}", "error")
                else:
                    did = d.get("id", "")
                    key = ("dyn", str(did))
                    if not did or key in seen:
                        continue
                    seen.add(key)
                    params = {
                        "dynamic": d,
                        "title": (d.get("title") or d.get("text") or "")[:30],
                        "username": uname, "uid": uid, "cookie": cookie,
                        "task_type": "dynamic", "max_pages": max_pages,
                        "user": _user,
                    }
                    if _auto_submit("dynamic", params):
                        auto_log(f"{label} 已提交下载: {did}")
                        total_new += 1
                    else:
                        auto_log(f"{label} 提交失败: {did}", "error")

            # 整批扫完：若本批「有通过过滤的动态、且全部已下载」，则后续批次更老 -> 提前停止。
            # 注意判据是 passed_filter（而非“有提交下载”）—— 即便本批全因去重/已下载被跳过，
            # 只要它确属该类型+日期范围，就说明已扫到历史边界；反之若整批都被类型/日期过滤掉
            # （passed_filter=False），则不提前停，继续翻页找真正的目标内容。
            if all_older_than_cutoff:
                auto_log(f"{uname}({uid}): 第 {batch_no} 批均早于截止日期，停止继续扫描")
                break
            if passed_filter and sub_new == 0 and dyns:
                auto_log(f"{uname}({uid}): 第 {batch_no} 批均为已下载内容，停止继续扫描")
                break

            if not has_more or not next_offset:
                auto_log(f"{uname}({uid}): 已翻到底，共 {total_new} 条新内容")
                break

            offset = next_offset
            time.sleep(0.3)

        # 成功扫完（无论是否有新内容都算本次成功），清除该 UP 失败计数
        _auto_fail_count[uid] = 0
        _auto_fail_time.pop(uid, None)

        if total_new == 0:
            auto_log(f"{uname}({uid}): 无新内容")

        return total_new

    except Exception as e:
        auto_log(f"获取动态失败 uid={uid}: {e}", "error")
        # 记录风控/接口失败，用于冷却退避
        _auto_fail_count[uid] = _auto_fail_count.get(uid, 0) + 1
        _auto_fail_time[uid] = time.time()
        return 0




# ========================================================
# 路由表
#   以前是 do_GET / do_POST 里两条 if-elif 长链，新增接口要在几百行里找位置、改完
#   还容易漏（例如 GET/POST 同名不同处理）。现在集中成两张表：
#   路径 → Handler 方法名。新增接口 = 加一行；测试会校验每个名字在 Handler 上存在。
# ========================================================
GET_ROUTES = {
    "/api/health": "_api_health",
    "/api/me": "_api_me",
    "/api/admin/users": "_api_admin_list_users",
    "/api/search": "_api_search",
    "/api/videos": "_api_videos",
    "/api/dynamics": "_api_dynamics",
    "/api/status": "_api_status",
    "/api/history": "_api_history",
    "/api/config": "_api_get_config",
    "/api/check_cookie": "_api_check_cookie",
    "/api/up_card": "_api_up_card",
    "/api/self": "_api_self",
    "/api/watchlater": "_api_watchlater",
    "/api/favorites": "_api_favorites",
    "/api/video_pages": "_api_video_pages",
    "/api/video_page_counts": "_api_video_page_counts",
    "/api/auto/log": "_api_auto_log",
    "/api/logs/download": "_api_logs_download",
    "/api/qr/status": "_api_qr_status",
    "/api/sync/status": "_api_sync_status",
    "/api/sync/log": "_api_sync_log",
    "/api/sync/auth_url": "_api_sync_auth_url",
}

POST_ROUTES = {
    "/api/download/video": "_api_download_video",
    "/api/download/dynamic": "_api_download_dynamic",
    "/api/register": "_api_register",
    "/api/login": "_api_login",
    "/api/logout": "_api_logout",
    "/api/admin/users/create": "_api_admin_create_user",
    "/api/admin/reset_password": "_api_admin_reset_password",
    "/api/admin/set_role": "_api_admin_set_role",
    "/api/admin/delete_user": "_api_admin_delete_user",
    "/api/config": "_api_save_config",
    "/api/check_cookie": "_api_check_cookie",
    "/api/history/clear": "_api_clear_history",
    "/api/history/remove": "_api_history_remove",
    "/api/auto/check": "_api_auto_check",
    "/api/auto/status": "_api_auto_status",
    "/api/download/cancel": "_api_cancel_task",
    "/api/download/retry": "_api_retry_task",
    "/api/tasks/clear": "_api_clear_tasks",
    "/api/qr/generate": "_api_qr_generate",
    "/api/qr/poll": "_api_qr_poll",
    "/api/sync/config": "_api_sync_config",
    "/api/sync/scan": "_api_sync_scan",
    "/api/sync/auth_code": "_api_sync_auth_code",
    "/api/sync/reset_failed": "_api_sync_reset_failed",
}


# 手动检查节流时间戳（避免连点起一堆排队线程）
_last_auto_check_ts = 0


# ========================================================
# 请求处理器
# ========================================================

class Handler(BaseHTTPRequestHandler):

    # ---- 静态文件 ----

    def do_GET(self):
        """处理 GET 请求（网页访问 + API 查询）"""
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        _sid, self.current_user = _resolve_session(self)
        _req_user_local.user = self.current_user

        try:
            if not self._guard(path):
                return
            if path in ("/", "/index.html"):
                self._serve_static("index.html", "text/html")
            elif path.startswith("/static/"):
                self._serve_static(path[8:])
            else:
                self._dispatch(GET_ROUTES, parse_qs(parsed.query))
        except Exception as e:
            _log_internal_error("GET", path, e)
            self._json({"error": "服务器内部错误"}, 500)

    def do_POST(self):
        """处理 POST 请求（设置cookie、发起下载）"""
        parsed = urlparse(self.path)
        path = parsed.path
        _sid, self.current_user = _resolve_session(self)
        _req_user_local.user = self.current_user
        try:
            if not self._guard(path):
                return
            # 跨站请求伪造防护：浏览器对「跨源 + 非简单请求」会先发预检，
            # 但 text/plain 这种简单请求不预检、直接发出，且响应头里没有 CORS 头时
            # 攻击者读不到回包——可它照样「生效」了（写配置、清历史都是副作用）。
            # 所以必须自己校验来源：带 Origin/Referer 的，主机必须和请求的 Host 一致。
            if not self._check_same_origin():
                self._json({"error": "拒绝跨站请求"}, 403)
                return
            body = self._read_body()
            try:
                data = json.loads(body) if body else {}
            except json.JSONDecodeError:
                self._json({"error": "请求体不是合法 JSON"}, 400)
                return
            if not isinstance(data, dict):
                self._json({"error": "请求体必须是 JSON 对象"}, 400)
                return
            self._dispatch(POST_ROUTES, data)
        except ValueError as e:
            # 可预期的输入错误（如请求体过大）：给出明确文案，但不回吐 traceback
            self._json({"error": str(e)}, 400)
        except Exception as e:
            # 内部异常不再把原始文本回吐给客户端：以前 ?page=abc 会返回
            # {"error": "invalid literal for int() with base 10: 'abc'"}，
            # 这类文本会泄露实现细节（函数名、变量名、路径）。
            _log_internal_error("POST", path, e)
            self._json({"error": "服务器内部错误"}, 500)

    # ---- 路由辅助 ----

    def _dispatch(self, routes, payload):
        """按路由表分发；未命中返回 404（与旧行为一致）。"""
        name = routes.get(urlparse(self.path).path)
        if not name:
            self._json({"error": "Not found"}, 404)
            return
        getattr(self, name)(payload)

    def _download_owner(self, data):
        """下载归属用户：内部自调用信任 data.user，浏览器请求只认会话。

        后台自动检查跑在 Timer/线程里，没有请求上下文（current_user=None），
        只能靠 params.user 把归属账号带过来。若这里仍回落到 default，
        去重就会拿 default 的历史去拦当前账号的新任务——表现为日志打了
        「已提交下载」、HTTP 200，但任务面板里根本没有任务（假成功）。
        浏览器请求则一律用会话用户，绝不信任前端传来的 user，防止越权污染他人去重。
        """
        if _is_internal_call(self) and data.get("user"):
            return data.get("user")
        return self.current_user or DEFAULT_USER

    def _has_users(self):
        """库里是否已有账号（带小缓存，避免每个请求都查一次 users 表）。"""
        global _HAS_USERS_CACHE, _HAS_USERS_AT
        now = time.time()
        if _HAS_USERS_CACHE is not None and now - _HAS_USERS_AT < _HAS_USERS_TTL:
            return _HAS_USERS_CACHE
        try:
            val = bool(db.count_users())
        except Exception:
            val = False
        _HAS_USERS_CACHE, _HAS_USERS_AT = val, now
        return val

    def _guard(self, path):
        """访问控制：仅当监听地址非回环时才要求 token（默认 127.0.0.1 无需鉴权）。

        返回 False 表示已拒绝并已写出 401 响应。
        """
        if not path.startswith("/api/"):
            return True
        # 第 0 道：本进程内部自调用（自动下载提交任务）直接放行。
        if _is_internal_call(self):
            return True
        # 第一道：登录门禁。
        # 库里一旦有账号，就说明这是「服务器部署」形态，未登录的请求一律拒绝。
        # 不这么做的后果是：匿名访客会回落到 DEFAULT_USER，从而用 default 身份
        # 读到 /api/config、/api/history，并写入 /api/history/clear、/api/config 等——
        # 等于没有鉴权（这正是 haoch1.me 上线后被实测出来的问题）。
        # 单机版库里没有账号，_has_users() 为 False，保持「双击即可用」。
        if self._has_users() and not self.current_user:
            # 有效 access_token 也视作已授权（脚本/CLI 场景）；管理端点另有
            # _require_admin/_require_sync_admin 校验真实登录身份，不受此影响。
            if path not in _ANON_ALLOWED and not self._has_valid_token():
                self._json({"error": "未登录", "hint": "请先登录"}, 401)
                return False
        # 第二道：令牌门禁（仅在非回环监听时启用，用于脚本/CLI 直连）。
        #
        # 关键：已经用账号密码登录过的浏览器不能再被令牌拦。否则服务器形态下
        # 会出现「登录成功了但每个接口都 401」——因为会话 cookie 和 access_token
        # 是两套互不相干的东西。这里让已登录会话直接通过。
        #
        # 登录闭环这 4 个接口也免令牌：否则「令牌从哪来」是死循环，以前只能靠
        # 「打开首页无条件下发 cookie」来解锁，那等于把令牌发给任何匿名访客。
        # 现在浏览器侧走账号密码、脚本侧走令牌，两条入口互不依赖。
        if ACCESS_TOKEN is not None:
            if self.current_user or path in _TOKEN_EXEMPT:
                pass  # 已登录会话 / 登录闭环接口，跳过令牌检查
            elif self._has_valid_token():
                pass
            else:
                self._json({"error": "unauthorized", "hint": "需要访问令牌（见 config.json 的 access_token）"}, 401)
                return False
        # 第三道：B站登录门禁。
        # 只检查「当前用户是否配置了 SESSDATA」，不做网络校验——网络校验放在前端
        # verifyCookie()，且只在确认 expired 时才拦；风控/网络异常一律放行+警告。
        # 这样既满足「没填就不能搜索/看动态」，又不会因为后端频繁打 nav 触发风控。
        # 内部自调用（自动下载）在第 0 道已放行，不受影响。
        if path in _BILI_ROUTES and not self._bili_login_ready():
            self._json({
                "error": "未设置 B站 SESSDATA，请先设置 Cookie 或扫码登录",
                "code": -101,
                "need_bili_login": True,
            }, 412)
            return False
        return True

    def _bili_login_ready(self):
        """当前用户是否已配置 SESSDATA（仅判空，不发起网络请求）。"""
        try:
            cfg = load_config(self.current_user or DEFAULT_USER)
        except Exception:
            return False
        return bool((cfg.get("sessdata") or "").strip())

    def _check_same_origin(self):
        """POST 的同源校验（防 CSRF）。

        规则：请求带了 Origin 或 Referer 时，其主机名必须与本次请求的 Host 一致；
        两者都没带（curl、脚本、部分老客户端）则放行——这些客户端本来就不受
        浏览器同源策略约束，拦了没有安全收益，只会把 CLI 弄坏。

        为什么不能只靠「没有 CORS 头就安全」：攻击页可以用 text/plain
        发简单请求，不触发预检；攻击者读不到回包，但请求已经执行了。
        """
        raw = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if not raw:
            return True
        try:
            src = urlparse(raw).netloc.lower()
        except Exception:
            return False
        if not src:
            return False
        # Host 头可能带端口；比较时把端口也算进去，避免 a.com:8080 冒充 a.com
        mine = (self.headers.get("Host") or "").lower()
        if not mine:
            return True
        if src == mine:
            return True
        # 反代场景：Host 可能是内网地址，而 Origin 是公网域名。
        # 这时靠 X-Forwarded-Host 兜底（Caddy 会带）。
        fwd = (self.headers.get("X-Forwarded-Host") or "").lower()
        if fwd and src == fwd:
            return True
        # 不再放行「同主机不同端口」：服务器部署下任意本地进程都能借这条绕过同源校验。
        return False

    def _has_valid_token(self):
        # 1) 请求头（curl / 脚本）
        tok = self.headers.get("X-Access-Token") or ""
        # 2) 查询串 ?token=...
        if not tok:
            tok = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
        # 3) cookie（浏览器访问首页时由服务端下发，自动携带）
        if not tok:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == _COOKIE_TOKEN and v:
                    tok = v
                    break
        try:
            return bool(tok) and hmac.compare_digest(tok, ACCESS_TOKEN)
        except Exception:
            return False

    # ---- 辅助方法 ----

    def _serve_static(self, filename, content_type=None):
        """读取并返回 static 目录下的文件"""
        # 防止路径穿越攻击
        filename = os.path.basename(filename)
        filepath = os.path.join(STATIC_DIR, filename)
        if not os.path.isfile(filepath):
            self.send_error(404)
            return

        ext = os.path.splitext(filename)[1].lower()
        types = {
            ".html": "text/html",
            ".css": "text/css",
            ".js": "application/javascript",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
        }
        ct = content_type or types.get(ext, "application/octet-stream")

        with open(filepath, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", f"{ct}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        # 禁用静态文件缓存，避免浏览器沿用旧的 app.js/index.html（前端改动后必须强刷才生效）
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        # 这里以前会在 filename == "index.html" 时无条件下发 access_token cookie。
        # 后果：任何一个匿名访客只要打开首页，就拿到了访问令牌——
        # 令牌门禁对公网形同虚设（haoch1.me 实测过）。
        # 令牌现在只服务于脚本/CLI（X-Access-Token 头或 ?token=），浏览器侧一律走登录会话，
        # 所以首页不再需要下发任何 cookie。
        self.end_headers()
        self.wfile.write(content)

    def _json(self, data, code=200, extra_headers=None):
        try:
            content = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            for h, v in (extra_headers or []):
                self.send_header(h, v)
            self.end_headers()
            self.wfile.write(content)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            # 客户端在响应写完前断开连接（如刷新/关闭页面/取消请求），
            # 属正常网络抖动，静默忽略，不刷 traceback
            pass

    def _page_arg(self, params, default=1):
        """安全读取 ?page= 参数。

        以前是 int(params.get("page", ["1"])[0])，前端/爬虫传 ?page=abc 就抛
        ValueError，被外层 except 包成 500 并把原始异常文本回吐给客户端
        （实测：{"error": "invalid literal for int() with base 10: 'abc'"}）。
        """
        raw = params.get("page", [str(default)])[0]
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return default
        return val if val > 0 else default

    def _read_body(self):
        # 上限 8 MB：本服务的接口只收 JSON 配置/参数，正常请求远小于这个量级。
        # 以前按 Content-Length 无上限读取，一个 Content-Length: 999999999 的请求
        # 就能把进程内存吃光（而且 int() 遇到非数字还会直接抛异常变成 500）。
        _MAX_BODY = 8 * 1024 * 1024
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return ""
        if length > _MAX_BODY:
            raise ValueError("请求体过大（上限 8 MB）")
        return self.rfile.read(length).decode("utf-8", "replace")

    # ---- API 接口 ----

    def _api_search(self, params):
        """搜索UP主：根据 UID 或链接获取信息 + 视频列表 + 动态列表
        每个API调用独立容错，部分失败不影响其他结果返回。
        """
        query = params.get("query", [""])[0]
        cookie = params.get("cookie", [""])[0]
        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA（与下载逻辑一致）
        if not cookie:
            cookie = load_config(self.current_user or DEFAULT_USER).get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        uid = api.parse_uid(query)
        if not uid:
            self._json({"error": "无法解析UID，请输入纯数字UID或B站主页链接"})
            return

        # 三个 API 独立调用，各自容错
        errors = []

        # 1. 用户信息（现在有多种备用方案，基本不会完全失败）
        try:
            user = api.get_user_info(uid)
        except Exception as e:
            user = {
                "uid": int(uid) if str(uid).isdigit() else 0,
                "name": f"UID:{uid}",
                "face": "",
                "sign": "",
                "level": 0,
                "archive_count": 0,
                "album_count": 0,
            }
            errors.append(f"用户信息: {e}")

        # 头像兜底：SESSDATA 失效时 get_user_info() 会降级到方案3/4，只有昵称没有 face，
        # 搜索卡片就只能显示首字母占位（表现为"有名字没头像"）。用免 SESSDATA 的
        # card 接口补回来（与常用UP主 /api/up_card 同源）；失败不影响主流程。
        # 补到 user.face 后，前端 renderUser 直接可用，点「收藏当前」也会带上头像。
        if user and not user.get("face"):
            try:
                card = api.get_up_card(uid)
                if card and card.get("face"):
                    user["face"] = card["face"]
                    if not user.get("name"):
                        user["name"] = card.get("name") or user.get("name")
            except Exception:
                pass

        # 2. 视频列表（分页，每页12条）
        videos = []
        video_total = 0
        video_page = 1
        video_source = "api"
        video_limited = False
        try:
            result = api.get_user_videos(uid, page=1, page_size=12)
            videos = result["videos"]
            video_total = result["total"]
            video_source = result.get("source", "api")
            video_limited = result.get("limited", False)
            video_page = 1
            # 视频列表接口受限时降级到动态流（首屏同逻辑，保证视频 Tab 有内容）
            if video_limited:
                try:
                    videos, video_total, _ = _fallback_videos_from_dynamics(uid, api, 1, 12)
                    video_source = "dynamic_fallback"
                except Exception as e:
                    errors.append(f"视频降级到动态流: {e}")
        except Exception as e:
            errors.append(f"视频列表: {e}")

        # 3. 动态列表（分页：首屏只拉第1页12条，翻页由前端 /api/dynamics 按需拉取，
        #    避免一次性狂拉触发 B站 风控）
        dynamics = []
        dyn_has_more = False
        dyn_loaded = 0
        dyn_image_text = 0
        dyn_type_counts = {}
        try:
            _reset_dyn_state(uid)
            _ensure_dyn_buffer(uid, api, 12)
            buf_items, has_more, loaded, image_text = _dyn_buffer_snapshot(uid)
            dynamics = buf_items[:12]
            dyn_has_more = has_more or loaded > 12
            dyn_loaded = loaded
            dyn_image_text = image_text
            dyn_type_counts = _dyn_type_counts(buf_items)
        except Exception as e:
            errors.append(f"动态: {e}")

        # 最新投稿：记录最近时间 + 标题 + 直达链接（优先视频，否则动态）
        last_post = 0
        last_post_title = ""
        last_post_url = ""
        for v in videos:
            c = v.get("created") or 0
            if isinstance(c, str):
                try: c = int(c)
                except ValueError: c = 0
            if c > last_post:
                last_post = c
                last_post_title = v.get("title", "")
                bvid = v.get("bvid", "")
                last_post_url = f"https://www.bilibili.com/video/{bvid}" if bvid else ""
        if not last_post:
            for d in dynamics:
                t = d.get("timestamp") or 0
                if isinstance(t, str):
                    try: t = int(t)
                    except ValueError: t = 0
                if t > last_post:
                    last_post = t
                    last_post_title = d.get("title") or d.get("text", "") or ""
                    did = d.get("id", "")
                    last_post_url = f"https://t.bilibili.com/{did}" if did else ""
        user["last_post"] = last_post
        user["last_post_title"] = last_post_title[:40]
        user["last_post_url"] = last_post_url

        # 读取下载历史，标记已下载的项目（按当前登录用户隔离）
        _user = self.current_user or DEFAULT_USER
        _vids = [v.get("bvid", "") for v in videos if v.get("bvid")]
        _dids = [str(d.get("id", "")) for d in dynamics]
        _dbvids = [str(d.get("bvid", "")) for d in dynamics if d.get("bvid")]
        hit_v, _ = db.is_downloaded_many(bvids=_vids, user=_user)
        hit_d, hit_db = db.is_downloaded_many(dyids=_dids, bvids=_dbvids, user=_user)
        for v in videos:
            v["downloaded"] = v.get("bvid", "") in hit_v
        for d in dynamics:
            d["downloaded"] = (str(d.get("id", "")) in hit_d) or \
                              (str(d.get("bvid", "")) in hit_db if d.get("bvid") else False)

        result = {
            "user": user,
            "videos": videos,
            "video_total": video_total,
            "video_source": video_source,
            "video_limited": video_limited,
            "video_fallback": video_source == "dynamic_fallback",
            "video_page": video_page,
            "dynamics": dynamics,
            "dyn_has_more": dyn_has_more,
            "dyn_loaded": dyn_loaded,
            "dyn_image_text": dyn_image_text,
            "dyn_type_counts": dyn_type_counts,
        }
        if errors:
            result["warnings"] = errors
            if not videos and not dynamics and user.get("name", "").startswith("UID:"):
                result["error"] = (
                    "所有请求均失败。请在右上角设置Cookie后重试。"
                    "获取方法：浏览器登录B站 → F12 → Application → Cookies → "
                    "复制 SESSDATA 的值。"
                )

        self._json(result)

    def _api_videos(self, params):
        """获取UP主指定页码的视频列表（分页）"""
        uid = params.get("uid", [""])[0]
        page = self._page_arg(params)
        cookie = params.get("cookie", [""])[0]
        # 前端最近一次已知的有效总数（深页受限时沿用，避免前端误判"到底"而回退）
        try:
            last_total = int(params.get("last_total", ["0"])[0])
        except ValueError:
            last_total = 0

        if not uid:
            self._json({"error": "缺少UID"})
            return

        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA（与搜索/下载逻辑一致）
        if not cookie:
            cookie = load_config(self.current_user or DEFAULT_USER).get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            result = api.get_user_videos(uid, page=page, page_size=12)
            videos = result["videos"]
            limited = result.get("limited", False)
            source = result.get("source", "api")
            total = result["total"]
            # 视频列表接口受限(-403等)时降级到动态流：从动态缓冲提取视频类动态，
            # 保证视频 Tab 仍有内容可看（近期动态里的视频，非完整投稿列表）
            if limited:
                try:
                    videos, total, _ = _fallback_videos_from_dynamics(uid, api, page, 12)
                    source = "dynamic_fallback"
                except Exception as e:
                    _logger.warning("视频列表降级到动态流失败 uid=%s page=%s: %s", uid, page, e)

            # 深页受限/拉空保护：page>1 且接口返回空(无真实 total)时，
            # 沿用前端传来的 last_total，并标记 has_more/partial，让前端保留当前页不回退。
            partial = False
            has_more = True
            if page > 1 and total == 0 and not videos:
                if last_total > 0:
                    total = last_total
                has_more = True       # 还有更多（本页失败不代表到底）
                partial = True        # 本页数据不完整，前端应提示可重试
                _logger.info("视频深页受限但沿用 last_total uid=%s page=%s last_total=%s", uid, page, last_total)

            # 标记已下载（按当前登录用户隔离）
            _user = self.current_user or DEFAULT_USER
            hit_d, hit_b = db.is_downloaded_many(
                dyids=[str(v.get("dyid", "")) for v in videos],
                bvids=[v.get("bvid", "") for v in videos],
                user=_user,
            )
            for v in videos:
                v["downloaded"] = (str(v.get("dyid", "")) in hit_d) or (v.get("bvid", "") in hit_b)
            self._json({
                "videos": videos,
                "total": total,
                "source": source,
                "limited": limited,
                "fallback": source == "dynamic_fallback",
                "page": page,
                "has_more": has_more,
                "partial": partial,
            })
        except Exception as e:
            self._json({"error": str(e)})

    def _api_dynamics(self, params):
        """分页获取UP主动态：每次只返回一页（默认12条），按需翻页拉取。
        翻页时由 _ensure_dyn_buffer 按游标补足缓冲（每次至多一批请求），
        避免一次性狂拉触发 B站 风控。同时回传累计条数与图文(type==image)条数。
        """
        uid = params.get("uid", [""])[0]
        page = self._page_arg(params)
        cookie = params.get("cookie", [""])[0]

        if not uid:
            self._json({"error": "缺少UID"})
            return
        if page < 1:
            page = 1

        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA
        if not cookie:
            cookie = load_config(self.current_user or DEFAULT_USER).get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        per_page = 12
        # 单次 HTTP 请求内最多补几批（每批约 10~20 条，按 12 条估算）。
        # - 顺序点「下一页」每页只补 1 批，不受影响；
        # - 直接跳转到第 N 页要一次补约 N 批才够。若仍固定 3 批，跳到第 10 页
        #   只有约 36 条，filtered[108:120] 越界 → 空页（表现为「已加载 36 条」）。
        # - 因此按目标页动态给额度，但设绝对上限，防止 page=100 一次打 61 批触发 -412。
        ABSOLUTE_CAP = 12  # 约 144 条 / 12 页，兼顾深页跳转与风控
        needed_batches = max(1, (page * per_page + 11) // 12)
        MAX_BATCHES_PER_REQUEST = min(needed_batches, ABSOLUTE_CAP)
        # 类型筛选（TAB 级）：在整个已加载缓冲上过滤，而不是只过滤当前页
        dtype = params.get("dtype", [""])[0]
        if dtype == "全部":
            dtype = ""
        # 过期缓冲先丢掉，保证后面的 _ensure 是从空缓冲开始补，
        # 而不是从「旧的、快过期的」缓冲里直接返回（那样 snapshot 会立刻判过期并返回空页）。
        _drop_expired_dyn_state(uid)
        try:
            if not dtype:
                # 首屏预加载 12 条（适度，降低首次请求面降低风控风险）
                _ensure_dyn_buffer(uid, api, max(page * per_page, 12),
                                   max_batches=MAX_BATCHES_PER_REQUEST)
                items, has_more, loaded, image_text = _dyn_buffer_snapshot(uid)
                filtered = items
            else:
                # 联合投稿与普通类型筛选共用同一套逻辑：筛太少就继续补批次，
                # 但补批次必须受 MAX_BATCHES_PER_REQUEST 约束（以前是 12 批/请求）。
                match = _is_joint_submission if dtype == "联合投稿" else (lambda d, _t=dtype: _dyn_type_label(d) == _t)
                need = page * per_page
                # 缓冲为空时先无条件拉一批：_dyn_buffer_snapshot 对「从未加载过」的 uid
                # 返回 has_more=False，直接进 while 会立刻 break，前端就显示
                # 「没有『转发』类型的动态」——其实一条都没去拉过。
                if _dyn_buffer_snapshot(uid)[2] == 0:
                    _ensure_dyn_buffer(uid, api, per_page, max_batches=1)
                batches = 0
                while True:
                    items, has_more, loaded, image_text = _dyn_buffer_snapshot(uid)
                    filtered = [d for d in items if match(d)]
                    if len(filtered) >= need or not has_more or batches >= MAX_BATCHES_PER_REQUEST:
                        break
                    got = _ensure_dyn_buffer(uid, api, loaded + per_page, max_batches=1)
                    if got <= 0:
                        break  # 这批没补到（网络失败/已到底），别空转
                    batches += got
        except Exception as e:
            self._json({"error": f"动态加载失败: {e}"})
            return

        start = (page - 1) * per_page
        # 极端深页：即使补到绝对上限仍不够目标页（如 page=100），退回缓冲
        # 能提供的最后一页并把实际页码回传，避免返回空页。只在「全部」视图做，
        # 筛选视图可能暂时筛不到（稀少类型埋在深处），此时应保留"继续查找"提示。
        if not dtype and filtered and start >= len(filtered):
            max_page = max(1, (len(filtered) + per_page - 1) // per_page)
            page = min(page, max_page)
            start = (page - 1) * per_page
        page_items = filtered[start:start + per_page]
        # 筛选视图的 has_more：原始缓冲还有更多，或筛选结果还有后续页
        view_has_more = has_more or len(filtered) > start + per_page

        # 标记已下载（与服务端历史比对；前端还会用本地集合再合并）。
        # 用批量查询取代逐条 is_downloaded：一页 12 条 = 1 条 SQL 而非 12 次连接。
        _user = self.current_user or DEFAULT_USER
        _dids = [str(d.get("id", "")) for d in page_items]
        _bvids = [str(d.get("bvid", "")) for d in page_items if d.get("bvid")]
        hit_dids, hit_bvids = db.is_downloaded_many(_dids, _bvids, user=_user)
        for d in page_items:
            d["downloaded"] = (str(d.get("id", "")) in hit_dids) or \
                              (str(d.get("bvid", "")) in hit_bvids if d.get("bvid") else False)

        self._json({
            "dynamics": page_items,
            "page": page,
            "per_page": per_page,
            "has_more": view_has_more,
            "loaded": loaded,
            "image_text": image_text,
            "filtered_loaded": len(filtered),          # 当前筛选类型在缓冲里的总条数
            "type_counts": _dyn_type_counts(items),    # 整个缓冲的各类型计数（筛选栏用）
        })

    def _api_download_video(self, data):
        """发起视频下载（进入并发队列）。支持 page 参数只下载指定分P。"""
        bvid = data.get("bvid", "")
        title = data.get("title", bvid)
        username = data.get("username", "未知UP主")
        cookie = data.get("cookie", "")
        page = data.get("page")  # 可选：只下载指定分P（1-based 整数）
        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA，保证下载用登录态
        _user = self._download_owner(data)
        if not cookie:
            cookie = load_config(_user).get("sessdata", "")

        if not bvid:
            self._json({"error": "缺少BV号"})
            return

        # 去重：整视频按 bvid；单集按 bvid#P{n}（互不影响）。按归属用户隔离。
        if page:
            if db.is_downloaded(bvid=f"{bvid}#P{page}", user=_user):
                self._json({"task_id": "", "already_downloaded": True})
                return
        else:
            if db.is_downloaded(bvid=bvid, user=_user):
                self._json({"task_id": "", "already_downloaded": True})
                return

        # 下载前预检 SESSDATA 有效性（过期直接提示，避免白等）
        err = self._preflight_check(cookie)
        if err:
            self._json({"error": err})
            return

        params = {
            "bvid": bvid, "title": title, "username": username,
            "cookie": cookie, "uid": data.get("uid", ""),
            "qn": data.get("qn") or _DEFAULT_QN, "task_type": "video", "page": page or None,
            "dynType": data.get("dynType") or "",
            "source": data.get("source") or "",          # watchlater / favorites（我的来源归档）
            "self_name": data.get("self_name") or "",     # B站昵称（下载目录顶层，服务端会用 SESSDATA 权威复核）
            "fav_name": data.get("fav_name") or "",       # 收藏夹名字（仅 favorites 来源，用于二级子目录）
            "user": _user,                                # 下载归属用户（历史写入与去重都按它）
        }
        task_id = self._submit_download("video", params)
        self._json({"task_id": task_id})

    def _api_video_pages(self, params):
        """返回某视频的分P列表（前端展示集数 / 逐集下载用）。GET /api/video_pages?bvid=xxx"""
        bvid = (params.get("bvid") or [""])[0]
        if not bvid:
            self._json({"error": "缺少BV号"}, 400)
            return
        cookie = load_config(self.current_user or DEFAULT_USER).get("sessdata", "")
        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            data = api.get_video_pages(bvid)
            self._json(data)
        except Exception as e:
            code, reason = _classify_error(e)
            self._json({"error": f"{reason}（{code}）"})

    def _api_video_page_counts(self, params):
        """批量返回多个视频的分P信息（判断哪些是多P，决定是否显示「📂 分P」按钮）。
        GET /api/video_page_counts?bvids=BV1,BV2,BV3
        返回 {"bvids": {bvid: {bvid,title,count,pages}}}，请求里没有/全部失败时 bvids 为空。"""
        raw = (params.get("bvids") or [""])[0]
        bvids = [b.strip() for b in raw.split(",") if b.strip()]
        if not bvids:
            self._json({"bvids": {}})
            return
        cookie = load_config(self.current_user or DEFAULT_USER).get("sessdata", "")
        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            data = api.get_video_pages_batch(bvids)
            self._json({"bvids": data})
        except Exception as e:
            code, reason = _classify_error(e)
            self._json({"error": f"{reason}（{code}）", "bvids": {}})

    def _api_download_dynamic(self, data):
        """发起动态下载（进入并发队列）"""
        dynamic = data.get("dynamic", {})
        username = data.get("username", "未知UP主")
        cookie = data.get("cookie", "")
        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA
        _user = self._download_owner(data)
        if not cookie:
            cookie = load_config(_user).get("sessdata", "")
        dynamic_id = dynamic.get("id", "unknown")
        page = data.get("page")  # 可选：只下载指定分P

        if not dynamic:
            self._json({"error": "缺少动态数据"})
            return

        # 已下载去重：整视频按 dynamic id / bvid；单集按 id#P{n}（互不影响）。按归属用户隔离。
        dyn_hist_id = f"{dynamic_id}#P{page}" if page else dynamic_id
        if db.is_downloaded(data_dyid=dyn_hist_id, user=_user):
            self._json({"task_id": "", "already_downloaded": True})
            return
        bvid = dynamic.get("bvid", "")
        vid_hist_id = f"{bvid}#P{page}" if (bvid and page) else bvid
        if bvid and db.is_downloaded(bvid=vid_hist_id, user=_user):
            self._json({"task_id": "", "already_downloaded": True})
            return

        # 下载前预检 SESSDATA 有效性（过期直接提示，避免白等）
        err = self._preflight_check(cookie)
        if err:
            self._json({"error": err})
            return

        # 动态类型 → 任务类型标签（用于前端图标/分类）
        dtype = dynamic.get("type", "")
        type_label = {"video": "dynamic_video", "image": "image", "text": "text"}.get(dtype, "dynamic")
        params = {
            "dynamic": dynamic, "username": username, "cookie": cookie,
            "self_name": data.get("self_name") or "",     # B站昵称（下载目录顶层）
            "uid": data.get("uid", ""), "qn": data.get("qn") or _DEFAULT_QN,
            "title": dynamic.get("title", dynamic.get("text", "")[:30]),
            "task_type": type_label, "page": page or None,
            "user": _user,                                # 下载归属用户（历史写入与去重都按它）
        }
        task_id = self._submit_download("dynamic", params)
        self._json({"task_id": task_id})

    # ---- 下载调度核心 ----

    def _submit_download(self, kind, params):
        """把一条下载提交进并发队列。返回新建的 task_id。
        params 必须包含重试所需的全部字段，并被写入任务元信息。"""
        task_id = uuid.uuid4().hex[:8]
        title = params.get("title", "")
        upname = params.get("username", "未知UP主")
        ttype = params.get("task_type", kind)
        # 写入完整元信息（含 params 供失败重试）
        update_task(task_id, "queued", 0, "排队中...", title=title,
                    upname=upname, task_type=ttype, params=params)
        sem = get_concurrency_semaphore()
        get_download_executor().submit(self._run_download_limited, sem, task_id, kind, params)
        return task_id

    def _run_download_limited(self, sem, task_id, kind, params):
        """在线程池里排队等并发槽位，拿到槽位后才真正下载。"""
        sem.acquire()
        try:
            self._run_download(task_id, kind, params)
        finally:
            sem.release()

    def _run_download(self, task_id, kind, params):
        """在 executor 线程中真正执行下载。取消/失败都会被正确标记。"""
        try:
            # 入队后、未启动时就被取消
            if is_cancelled(task_id):
                update_task(task_id, "cancelled", 0, "已取消")
                clear_cancel(task_id)
                return
            # 下载执行前的最后一道去重校验（防并发竞态/重复提交导致的重复落盘）。
            # 此处复用与提交时一致的『互认』逻辑，历史写入发生在下载成功后，
            # 因此第一遍下载写历史前不会误伤；仅拦截真正已存在的资源。
            # 归属用户来自提交时写进 params 的 user（executor 线程里没有 handler/会话）。
            _owner = params.get("user") or DEFAULT_USER
            if kind == "video":
                _bvid = params.get("bvid", "")
                _page = params.get("page")
                _hid = f"{_bvid}#P{_page}" if _page else _bvid
                if _bvid and db.is_downloaded(bvid=_hid, user=_owner):
                    update_task(task_id, "done", 100, "已完成（资源已下载，已跳过）")
                    return
            else:
                _dyn = params.get("dynamic") or {}
                _dtype = _dyn.get("type", "")
                _did = _dyn.get("id", "")
                _dbvid = _dyn.get("bvid", "")
                if _dtype == "video" and _dbvid:
                    if db.is_downloaded(data_dyid=str(_did), bvid=str(_dbvid), user=_owner):
                        update_task(task_id, "done", 100, "已完成（资源已下载，已跳过）")
                        return
                elif _did and db.is_downloaded(data_dyid=_did, user=_owner):
                    update_task(task_id, "done", 100, "已完成（资源已下载，已跳过）")
                    return
            cookie = params.get("cookie", "")
            # 线程池里没有 handler，_req_user_local 不会自动带上用户；
            # 显式指定 owner，否则会读到 default 用户的配置（下载目录/画质全错）。
            cfg = load_config(_owner)
            # 画质以全局 config.qn 为准（"下载设置"为唯一权威；自动下载也读同一字段，二者统一）
            qn = int(cfg.get("qn") or _DEFAULT_QN)
            folder_tpl = cfg.get("folder_template") or None
            file_tpl = cfg.get("file_template") or None
            max_dur = int(cfg.get("max_duration", 0) or 0)
            num_threads = max(1, min(8, int(cfg.get("download_threads", 3) or 3)))
            # 缓存中转：默认开启（固定行为，不暴露配置）；cache_root 用系统临时目录
            use_cache = True
            cache_root = None
            api = BilibiliAPI(cookie, proxy=cfg.get("proxy", ""), speed_limit=cfg.get("speed_limit", 0)) if cookie else BilibiliAPI(proxy=cfg.get("proxy", ""), speed_limit=cfg.get("speed_limit", 0))
            # 统一归档结构：下载根/网页账号/B站昵称/来源...（稍后再看、收藏夹、直接搜UP主、动态一致）
            #   例：downloads/mmmmmmmmmn8023/好chi/稍后再看/视频/{标题}.mp4
            _dl_root = os.path.normpath(get_download_base(_owner))
            # 历史配置里 download_dir 可能已带一层网页账号名，剥掉避免重复叠加
            if os.path.basename(_dl_root) == str(_owner):
                _dl_root = os.path.dirname(_dl_root)
            # B 站昵称：服务端用 SESSDATA 现取（权威），前端 self_name 兜底，再回退账号名
            _bili_name = params.get("self_name") or ""
            if cookie:
                try:
                    _self = api.get_self_info()
                    if _self and _self.get("login") and _self.get("name"):
                        _bili_name = _self["name"]
                except Exception:
                    pass
            _bili_name = _bili_name or str(_owner)
            _acct_dir = os.path.join(_dl_root, sanitize_filename(_owner), sanitize_filename(_bili_name))
            if kind == "video":
                bvid = params["bvid"]
                page = params.get("page")
                source = params.get("source") or ""
                if source:
                    # 「我的」来源（稍后再看 / 收藏夹）：账号/B站昵称/来源/...，
                    # 并套用下载设置里的全局 folder_template / file_template 变量。
                    #   稍后再看  → 账号/好chi/稍后再看/{folder_template}/
                    #   收藏夹    → 账号/好chi/收藏夹/{收藏夹名字}/{folder_template}/
                    if source == "watchlater":
                        base_dir = os.path.join(_acct_dir, "稍后再看")
                    else:  # favorites
                        fav_name = params.get("fav_name") or "收藏夹"
                        base_dir = os.path.join(_acct_dir, "收藏夹", sanitize_filename(fav_name))
                    os.makedirs(base_dir, exist_ok=True)
                    api.download_video(bvid, base_dir, task_id, qn=qn,
                                       folder_template=folder_tpl, file_template=file_tpl,
                                       max_duration=max_dur, num_threads=num_threads,
                                       target_page=page, use_stage=use_cache, cache_root=cache_root,
                                       max_pages=params.get("max_pages", 0) or 0)
                else:
                    # 统一结构：账号/B站昵称/UP主名；多用户、同名 UP 主都不互相覆盖
                    base_dir = os.path.join(_acct_dir, sanitize_filename(params.get("username", "未知UP主")))
                    os.makedirs(base_dir, exist_ok=True)
                    extra = {"dynType": params["dynType"]} if params.get("dynType") else None
                    api.download_video(bvid, base_dir, task_id, qn=qn,
                                       folder_template=folder_tpl, file_template=file_tpl,
                                       max_duration=max_dur, num_threads=num_threads,
                                       target_page=page, extra_vars=extra,
                                       use_stage=use_cache, cache_root=cache_root,
                                       max_pages=params.get("max_pages", 0) or 0)
                # 历史：整视频记 bvid；单集记 bvid#P{n}（互不影响，单集不会阻止整视频再下）
                hist_id = f"{bvid}#P{page}" if page else bvid
                db.add_to_history(data_dyid="0", bvid=hist_id, title=params.get("title", ""),
                                up_uid=params.get("uid", ""), up_name=params.get("username", ""),
                                user=_owner)
            else:
                dynamic = params["dynamic"]
                # 统一结构：账号/B站昵称/UP主名（与普通视频一致）
                save_dir = os.path.join(_acct_dir, sanitize_filename(params.get("username", "未知UP主")))
                os.makedirs(save_dir, exist_ok=True)
                dtype = dynamic.get("type", "")
                if dtype == "video" and dynamic.get("bvid"):
                    page = params.get("page")
                    api.download_video(dynamic["bvid"], save_dir, task_id, qn=qn,
                                       folder_template=folder_tpl, file_template=file_tpl,
                                       max_duration=max_dur, num_threads=num_threads,
                                       extra_vars={"dynType": dyn_folder_type_from_dynamic(dynamic), "dynamicId": str(dynamic.get("id", ""))},
                                       target_page=page,
                                       use_stage=use_cache, cache_root=cache_root,
                                       max_pages=params.get("max_pages", 0) or 0)
                    # 动态历史：整视频按 dynamic id；单集按 id#P{n}
                    dyn_hist_id = f"{dynamic.get('id')}#P{page}" if page else dynamic.get("id")
                    vid_hist_id = f"{dynamic['bvid']}#P{page}" if page else dynamic["bvid"]
                    db.add_to_history(data_dyid=dyn_hist_id, bvid=vid_hist_id,
                                    title=dynamic.get("title", "")[:30],
                                    up_uid=params.get("uid", ""), up_name=params.get("username", ""),
                                    user=_owner)
                else:
                    api.download_dynamic(dynamic, save_dir, task_id, qn=qn,
                                         folder_template=folder_tpl, file_template=file_tpl,
                                         uid=str(params.get("uid", "")), up_name=params.get("username", ""),
                                         use_stage=use_cache, cache_root=cache_root)
                    db.add_to_history(data_dyid=dynamic.get("id"), bvid="0",
                                    title=dynamic.get("title", dynamic.get("text", "")[:30]),
                                    up_uid=params.get("uid", ""), up_name=params.get("username", ""),
                                    user=_owner)
            # 下载成功：唤醒网盘同步（异步扫描上传，不阻塞下载线程）
            _kick_sync([base_dir] if kind == "video" else [save_dir])
        except DownloadCancelled:
            update_task(task_id, "cancelled", 0, "已取消")
            clear_cancel(task_id)
        except Exception as e:
            code, reason = _classify_error(e)
            # 可恢复错误码：传输层/连接/超时类错误，外加临时风控/限流类
            # （BILI -352 风控、-412 请求拦截、BILI -509/-799 频繁限制、HTTP 412/HTTP 503）；
            # 这类多为临时异常，稍后重试常能恢复，配合下方指数退避避免对风控接口狂打。
            # UNKNOWN 不再自动重试：它包含 ffmpeg 缺失、文件名非法、磁盘权限等
            # 确定性失败，重试 3 次只是白等 210 秒并占住 executor 槽位。
            RETRYABLE_CODES = frozenset({"CURL 7", "CURL 28", "CURL 92", "CURL 18", "CURL 35", "CURL 56", "CURL 6",
                                          "TIMEOUT", "CONN",
                                          "HTTP 500", "HTTP 502", "HTTP 503",
                                          "BILI -352", "HTTP 412", "BILI -509", "BILI -799"})
            MAX_AUTO_RETRIES = 3
            RETRY_DELAYS = [30, 60, 120]  # 秒
            with tasks_lock:
                t = download_tasks.get(task_id, {})
                retry_count = t.get("retry", 0)
            if code in RETRYABLE_CODES and retry_count < MAX_AUTO_RETRIES:
                delay = RETRY_DELAYS[retry_count] if retry_count < len(RETRY_DELAYS) else 120
                retry_count += 1
                update_task(
                    task_id, "retrying", 0,
                    f"下载失败，{delay}秒后自动重试 ({retry_count}/{MAX_AUTO_RETRIES})：{reason}",
                    error_code=code, error_detail=str(e)[:600],
                )
                with tasks_lock:
                    t = download_tasks.get(task_id, {})
                    t["retry"] = retry_count
                    download_tasks[task_id] = t
                # 延迟后回队列（新的 task_id 不变，完全复用 download_tasks 里的状态）
                def _retry(task_id=task_id, kind=kind, params=params):
                    # 等待重试期间用户点了取消：不要再清标记、不要重新入队。
                    # 否则取消形同虚设，还会白耗一次下载/风控额度。
                    if is_cancelled(task_id):
                        auto_log(f"任务 {task_id[:8]} 已取消，跳过自动重试")
                        update_task(task_id, "cancelled", 0, "已取消（重试等待期）")
                        return
                    with tasks_lock:
                        _cur = download_tasks.get(task_id, {})
                    if _cur.get("status") not in ("retrying", "queued"):
                        return  # 状态已被外部改动（取消/删除/手动重试）
                    clear_cancel(task_id)
                    update_task(task_id, "queued", 0,
                                f"正在重试 ({retry_count}/{MAX_AUTO_RETRIES})...")
                    try:
                        self._run_download(task_id, kind, params)
                    except Exception:
                        pass  # 已由 _run_download 自身处理
                _t = threading.Timer(delay, _retry)
                _t.daemon = True   # 不拖住进程退出
                _t.start()
                return
            # 不可恢复或重试耗尽 → 标记为 error
            detail = str(e)[:600]
            if retry_count >= MAX_AUTO_RETRIES:
                detail = f"[已重试{MAX_AUTO_RETRIES}次] " + detail
            update_task(
                task_id, "error", 0,
                f"下载失败：{reason}",
                error_code=code,
                error_detail=detail,
            )
        finally:
            clear_cancel(task_id)
    def _api_status(self, _payload=None):
        """查询所有下载任务的状态（前端轮询这个接口获取进度）。

        走 bilibili.snapshot_tasks()：只下发公开字段，params（含 SESSDATA 与整包动态
        JSON）不会出现在响应里。前端本来也不用 params，重试在服务端用完整字典。
        """
        _autoclean_tasks()
        self._json({"tasks": snapshot_tasks(user=self.current_user or DEFAULT_USER)})

    def _api_cancel_task(self, data):
        """取消一条进行中/排队的下载任务。"""
        task_id = data.get("task_id", "")
        t = get_task(task_id, user=self.current_user or DEFAULT_USER)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        status = t.get("status")
        progress = t.get("progress", 0)
        if status in ("done", "error", "cancelled"):
            self._json({"ok": False, "error": "任务已结束，无法取消"})
            return
        # 标记取消：排队中的任务在 run 开头即退出；下载中的在循环检查点退出
        cancel_task(task_id)
        update_task(task_id, "cancelling", progress, "正在取消...")
        self._json({"ok": True})

    def _task_bvid(self, t):
        """从任务对象提取去重键（video 取 bvid；dynamic 取 bvid 或动态 id）。"""
        params = t.get("params") or {}
        if t.get("type") == "video":
            return params.get("bvid") or ""
        dyn = params.get("dynamic") or {}
        return dyn.get("bvid") or str(dyn.get("id") or "")

    def _api_retry_task(self, data):
        """重试一条失败/已取消的任务（用其保存的 params 重新入队）。"""
        task_id = data.get("task_id", "")
        t = get_task(task_id, user=self.current_user or DEFAULT_USER)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        params = t.get("params")
        dup_key = self._task_bvid(t) if params else ""
        # 去重：若已有同 bvid/动态 id 的进行中任务，跳过重复提交，避免列表出现重复任务
        if dup_key:
            for tid, ot in snapshot_tasks(public=False, user=self.current_user or DEFAULT_USER).items():
                if tid == task_id:
                    continue
                if ot.get("status") in TASK_ACTIVE_STATUS and self._task_bvid(ot) == dup_key:
                    self._json({"ok": False, "reason": "active_exists",
                                "message": f"该视频正在下载中（任务 {tid[:6]}），已跳过重复提交"})
                    return
        if not params:
            self._json({"ok": False, "error": "该任务缺少重试参数"})
            return
        kind = "video" if t.get("type") == "video" else "dynamic"
        # 用保存的 params 重新入队（新建 task_id，旧任务保留为历史）
        new_id = self._submit_download(kind, params)
        self._json({"ok": True, "task_id": new_id})

    def _api_clear_tasks(self, data):
        """清理任务列表。

        scope='finished'：只清成功(done)的任务，失败/取消保留，便于重试/查看。
        scope='all'：清掉所有**已结束**任务（done/error/cancelled）。
        注意：未结束的任务永远不会被清掉——以前 'all' 直接 clear()，会把正在下载的
        任务从字典里抹掉，线程还在跑却再也取消不了、进度也永远看不到。
        """
        scope = data.get("scope", "finished")
        targets = ("done",) if scope != "all" else ("done", "error", "cancelled")
        removed = 0
        with tasks_lock:
            _owner = self.current_user or DEFAULT_USER
            for tid in list(download_tasks.keys()):
                _task_owner = (download_tasks[tid].get("params") or {}).get("user") or DEFAULT_USER
                if _task_owner == _owner and download_tasks[tid].get("status") in targets:
                    download_tasks.pop(tid, None)
                    removed += 1
            active = sum(1 for t in download_tasks.values()
                         if ((t.get("params") or {}).get("user") or DEFAULT_USER) == _owner
                         and t.get("status") not in ("done", "error", "cancelled"))
        if scope == "all" and not active:
            clear_all_cancels()  # 没有在跑的任务时才清取消标记集
        self._json({"ok": True, "removed": removed, "active_kept": active})

    def _api_history(self, _payload=None):
        self._json(db.load_history(self.current_user))

    def _api_clear_history(self, data=None):
        data = data or {}
        uid = str(data.get("uid") or "").strip()
        db.clear_history(uid, self.current_user)
        self._json({"ok": True, "uid": uid or None})

    def _api_history_remove(self, data):
        dyid = db._norm_val(data.get("dyid") or data.get("id"))
        bvid = db._norm_val(data.get("bvid"))
        if not dyid and not bvid:
            self._json({"error": "missing dyid/bvid"}, 400)
            return
        db.remove_history(dyid, bvid, self.current_user)
        self._json({"ok": True})

    def _api_sync_reset_failed(self, _payload=None):
        if not self.current_user or not db.is_admin(self.current_user):
            self._json({"error": "需要管理员权限"}, 403)
            return
        if SYNC is None:
            self._json({"error": "同步模块未启用"}, 404)
            return
        self._json(SYNC.reset_failed())

    def _api_get_config(self, params):
        """返回配置。**SESSDATA 与访问令牌永远不出现明文**，只给 has_sessdata / 掩码。

        前端已改为「cookie 留空 → 后端从 config 兜底」，所以不再需要明文同步；
        这同时堵住了 README 里承诺过、代码却一直没做到的泄漏点。
        """
        config = load_config()
        cfg_out = dict(config)
        raw = cfg_out.pop("sessdata", "") or ""
        cfg_out.pop("access_token", None)
        cfg_out["sessdata"] = ""
        cfg_out["has_sessdata"] = bool(raw)
        cfg_out["sessdata_masked"] = _mask_secret(raw)
        self._json(cfg_out)

    def _api_save_config(self, data):
        config = load_config()
        data = dict(data or {})
        # 防止前端把脱敏值原样回传覆盖真实 SESSDATA；令牌只允许服务端生成
        if "*" in str(data.get("sessdata") or ""):
            data.pop("sessdata", None)
        # 键白名单：以前是 config.update(data) 全盘合并，任何键都能写进去，
        # 于是 host / download_dir / proxy 这类「能改服务行为」的键也变成了可写
        # （CSRF 演示过：跨站一个 text/plain 请求就能把 download_dir 改成任意路径）。
        # 这里只放行前端「设置」页真正会改的键；未知键直接丢弃。
        _allowed = _CONFIG_WRITABLE_KEYS
        dropped = [k for k in data if k not in _allowed]
        if dropped:
            data = {k: v for k, v in data.items() if k in _allowed}
        # 不参与热更新、或只允许服务端/环境决定的键，单独拦掉
        data.pop("access_token", None)
        data.pop("allow_register", None)
        config.update(data)
        save_config(config)
        # 若涉及 TLS 校验开关，立即同步到运行中的 API 客户端
        if "insecure_tls" in data:
            bilibili.VERIFY_SSL = not config.get("insecure_tls", False)
        # 如果保存的配置涉及定时检查，重建调度器
        if "auto_interval" in data or "auto_schedule_enabled" in data:
            _u = getattr(_req_user_local, "user", None) or DEFAULT_USER
            stop_auto_scheduler(user=_u)
            start_auto_scheduler()
        self._json({"ok": True, "has_sessdata": bool(config.get("sessdata")),
                    "dropped_keys": dropped})

    def _api_auto_check(self, _payload=None):
        """手动触发一次检查（后台线程执行，不阻塞响应）。

        前端连点「立即检查」会在 1 秒内起十几个线程抢同一把锁，
        后面的全排队等着，界面却显示一堆「已触发」。这里做 5 秒节流。
        """
        global _last_auto_check_ts
        now = time.time()
        if now - _last_auto_check_ts < 5:
            self._json({"ok": False, "error": "检查过于频繁，请 5 秒后再试"}, 429)
            return
        _last_auto_check_ts = now
        _user = self.current_user or DEFAULT_USER
        threading.Thread(target=lambda: _do_auto_check(label="手动检查", user=_user), daemon=True).start()
        self._json({"ok": True})

    def _api_auto_status(self, data):
        """查询监控UP主的最新内容状态。

        复用动态缓冲(_ensure_dyn_buffer / _DYN_STATE，TTL 5 分钟)，与手动检查/动态页共享，
        前端每切到监控页不会狂打接口（同一 UP 5 分钟内只打一次真实请求）。
        """
        _user = self.current_user or DEFAULT_USER
        _cfg = load_config(_user)
        uids_data = _sanitize_auto_uids(data.get("uids") or _cfg.get("auto_uids") or [])
        cookie = _cfg.get("sessdata", "")
        types = _cfg.get("download_types") if "download_types" in _cfg else ["投稿视频", "动态视频", "图文", "文字", "转发", "联合投稿"]
        api = BilibiliAPI(cookie, proxy=_cfg.get("proxy", "")) if cookie else BilibiliAPI(proxy=_cfg.get("proxy", ""))
        result = {}
        for u in uids_data:
            uid = u.get("uid", u) if isinstance(u, dict) else str(u)
            if not uid: continue
            try:
                # 仅预拉首批（与自动化下载取最新内容的视角一致），命中缓冲则不打接口
                _ensure_dyn_buffer(uid, api, 12, max_batches=1)
                items, _, _, _ = _dyn_buffer_snapshot(uid)
                # 先批量查一次已下载，避免逐条 is_downloaded 打 N 次数据库
                hit_d, hit_b = db.is_downloaded_many(
                    [str(d.get("id", "")) for d in (items or [])],
                    [str(d.get("bvid", "")) for d in (items or []) if d.get("bvid")],
                    user=_user,
                )
                new = []
                for d in (items or []):
                    if d.get("charge_only"):
                        label = "充电专属"
                    elif _is_joint_submission(d):
                        label = "联合投稿"
                    else:
                        label = {"video": "动态视频", "image": "图文", "text": "文字"}.get(d.get("type", ""), "转发")
                    if label not in types:
                        continue
                    if str(d.get("id", "")) in hit_d or (d.get("bvid") and str(d.get("bvid")) in hit_b):
                        continue
                    new.append(d)
                result[uid] = {"has_new": len(new) > 0, "count": len(new)}
            except Exception as e:
                result[uid] = {"has_new": False, "count": 0, "error": str(e)}
        self._json(result)

    def _api_auto_log(self, params):
        """返回 after 之后的新日志，供前端实时轮询展示自动化下载进度"""
        try:
            after = int(params.get("after", ["0"])[0])
        except Exception:
            after = 0
        _viewer = self.current_user or DEFAULT_USER
        with _auto_log_lock:
            logs = [x for x in _auto_log
                    if x["id"] > after and x.get("user", DEFAULT_USER) == _viewer]
            last_id = _auto_log[-1]["id"] if _auto_log else 0
        running = _auto_busy
        self._json({"logs": logs, "last_id": last_id, "running": running})

    def _api_logs_download(self, _payload=None):
        """下载日志文件（仅管理员；最多 8MB，避免大日志拖垮服务）"""
        if not self.current_user or not db.is_admin(self.current_user):
            self._json({"error": "需要管理员权限"}, 403)
            return
        log_path = os.path.join(LOGS_DIR, "server.log")
        if not os.path.isfile(log_path):
            self._json({"error": "日志文件不存在"}, 404)
            return
        _max_bytes = 8 * 1024 * 1024
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            if os.path.getsize(log_path) > _max_bytes:
                f.seek(-_max_bytes, os.SEEK_END)
                content = f.read()
            else:
                content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition",
                         f'attachment; filename="bili-dl-log-{time.strftime("%Y%m%d")}.log"')
        self.send_header("Content-Length", str(len(content.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(content.encode("utf-8"))

    # ========================================================
    # 多用户认证端点（自建账号 + 会话 Cookie）
    # ========================================================
    def _session_cookie(self, sid, max_age=SESSION_TTL):
        """会话 Cookie。

        Secure 只在走 HTTPS 时才加：服务器部署是 Caddy 终止 TLS 后以 http 反代给
        应用，应用侧看到的永远是明文 http，但它对外是 https。判断依据是
        X-Forwarded-Proto（Caddy 会带），回落到本机是否非回环监听。

        早期实现无条件写 Secure，导致「docker 里跑、不挂 Caddy 直接 http://ip:8000」
        或「本地 python server.py 直连」时浏览器直接丢弃该 cookie —— 表现为登录接口
        返回 ok、紧接着 /api/me 仍是未登录，且每次刷新都要重登。
        """
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        secure = "https" if proto == "https" else ""
        # HTTPS 下用 __Host- 前缀（要求 Secure + Path=/ + 无 Domain），
        # 子域无法再覆盖本会话 cookie；纯 HTTP 直连仍用普通 sid，否则浏览器会拒收。
        name = "__Host-sid" if secure else "sid"
        parts = ["%s=%s" % (name, sid), "HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=%d" % max_age]
        if secure:
            parts.insert(1, "Secure")
        return "; ".join(parts)

    def _stale_cookie_clear(self):
        """清掉「另一套命名」下的历史会话 cookie。

        同一个浏览器里可能同时残留旧版的 sid= 与本版下发的 __Host-sid=。
        不清掉的话，旧值会一直跟着每个请求走（虽然 _resolve_session 已经能跳过
        失效项），而且这个响应头与主 cookie 同名不同前缀，互不干扰。
        """
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        name = "sid" if proto == "https" else "__Host-sid"
        return "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % name

    def _api_register(self, data):
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        if not username or not password:
            self._json({"error": "用户名和密码均不能为空"})
            return
        # 已初始化过（库里已有账号）就默认不再接受自助注册：
        # 否则任何人打开站点都能注册进来，账号体系等于对公网开放。
        # 首个账号（初始化管理员）仍然允许，这样服务器形态可以自助开局；
        # 之后要加人请用管理员的 /api/admin/users/create，
        # 或显式设 allow_register=true / BILI_DL_ALLOW_REGISTER=1 重新开放。
        first_user = not self._has_users()
        if not first_user and not _register_allowed():
            self._json({"error": "已关闭注册，请联系管理员开通账号"}, 403)
            return
        # 单机版（回环监听、库里没账号）不需要账号体系：注册进来反而会让
        # 后续所有请求都要求登录，把「双击即可用」弄坏。首次部署服务器（非回环）
        # 才需要这个入口来建第一个管理员。
        if first_user and ACCESS_TOKEN is None:
            self._json({"error": "单机版无需注册，直接用默认身份即可"}, 400)
            return
        try:
            # 首个账号自动成为管理员：否则服务器部署后没人能进「用户管理」，
            # 只能靠 .env 里的 ADMIN_USER/ADMIN_PASSWORD 引导，或者手工改库。
            db.create_user(username, password, role="admin" if first_user else "user")
        except ValueError as e:
            self._json({"error": str(e)})
            return
        sid = _new_session(username)
        _reset_has_users_cache()
        self._json({"ok": True, "user": username, "is_admin": db.is_admin(username)},
                    extra_headers=[("Set-Cookie", self._session_cookie(sid)),
                                   ("Set-Cookie", self._stale_cookie_clear())])

    def _api_login(self, data):
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        rec = db.get_user(username)
        if not rec or not db.verify_password(password, rec["salt"], rec["password_hash"]):
            # 401 而不是 200：登录失败是「未通过鉴权」，不是「请求成功但内容为空」。
            # 监控/脚本据此判断，才不会把错误密码当成登录成功。
            self._json({"error": "用户名或密码错误"}, 401)
            return
        sid = _new_session(username)
        self._json({"ok": True, "user": username, "is_admin": db.is_admin(username)},
                    extra_headers=[("Set-Cookie", self._session_cookie(sid)),
                                   ("Set-Cookie", self._stale_cookie_clear())])

    def _api_logout(self, data):
        _del_session_all(self)
        self._json({"ok": True},
                    extra_headers=[("Set-Cookie", self._session_cookie("", 0)),
                                   ("Set-Cookie", self._stale_cookie_clear())])

    def _api_health(self, _payload=None):
        """容器健康探针：匿名可访问、不碰任何用户数据，只报存活。"""
        self._json({"ok": True})

    def _api_me(self, _payload=None):
        """当前会话身份。

        needs_login 是前端决定「是否弹登录框」的唯一依据，刻意区分两种未登录：
          - 库里一个账号都没有（单机使用）→ needs_login=False，直接进主界面，
            否则本地单机版一启动就被登录框挡住，完全不可用；
          - 已有账号但当前没有有效会话（服务器部署）→ needs_login=True。
        """
        has_users = False
        try:
            has_users = bool(db.list_users())
        except Exception:
            has_users = False
        # 注册开关也告诉前端：已初始化且未放开注册时，登录框里不该显示「注册」页签，
        # 否则用户填完才收到 403，白填一遍。
        # 判据是「是否以可以注册的方式开局」：
        #   - 库里没账号 + 非回环监听（ACCESS_TOKEN 已启用）→ 服务器首次部署，要显示注册入口，
        #     否则没人能建出第一个账号，站点彻底进不去；
        #   - 库里没账号 + 回环监听 → 单机版，默认用户直接可用，注册入口纯属干扰，不显示；
        #   - 库里已有账号 → 只有管理员放开注册才显示。
        if not has_users:
            can_register = ACCESS_TOKEN is not None
        else:
            can_register = bool(not self.current_user and _register_allowed())
        self._json({"user": self.current_user or None,
                    "default": self.current_user is None,
                    "needs_login": bool(has_users and not self.current_user),
                    "can_register": bool(can_register),
                    "is_admin": bool(self.current_user and db.is_admin(self.current_user))})

    # ---- 云端同步（百度网盘）----
    def _require_sync_admin(self):
        """同步设置是全局的：有账号体系时要求管理员；纯单机（无任何账号）时放行。"""
        if self.current_user and db.is_admin(self.current_user):
            return True
        try:
            has_users = bool(db.list_users())
        except Exception:
            has_users = False
        if not has_users:
            return True
        self._json({"error": "需要管理员权限"}, 403)
        return False

    def _api_sync_status(self, params=None):
        if not self._require_sync_admin():
            return
        if SYNC is None:
            self._json({"ok": False, "enabled": False, "error": "云同步未初始化"}, 503)
            return
        self._json(SYNC.status())

    def _api_sync_log(self, params):
        """返回 after 之后的新同步日志，供前端实时轮询展示"""
        if not self._require_sync_admin():
            return
        if SYNC is None:
            self._json({"ok": False, "logs": [], "last_id": 0, "running": False}, 503)
            return
        try:
            after = int(params.get("after", ["0"])[0])
        except Exception:
            after = 0
        self._json(SYNC.log_after(after))

    def _api_sync_config(self, data):
        if SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(SYNC.update_config(data))

    def _api_sync_scan(self, data=None):
        if SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(SYNC.scan_now())

    def _api_sync_auth_url(self, params=None):
        if not self._require_sync_admin():
            return
        if SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        self._json({"ok": True, "url": SYNC.auth_url(),
                    "config_dir": SYNC.config_dir(),
                    "authorized": SYNC.authorized()})

    def _api_sync_auth_code(self, data):
        if SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(SYNC.authorize((data or {}).get("code") or ""))

    # ---- 管理员后台 ----
    def _require_admin(self):
        """校验当前会话为管理员；非管理员时直接回写错误并返回 False。"""
        if not self.current_user:
            self._json({"error": "未登录"}, 401)
            return False
        if not db.is_admin(self.current_user):
            self._json({"error": "需要管理员权限"}, 403)
            return False
        return True

    def _api_admin_list_users(self, _payload=None):
        if not self._require_admin():
            return
        self._json({"users": db.list_users()})

    def _api_admin_create_user(self, data):
        if not self._require_admin():
            return
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        role = data.get("role") or "user"
        try:
            db.create_user(username, password, role)
        except ValueError as e:
            self._json({"error": str(e)})
            return
        self._json({"ok": True, "user": username})

    def _api_admin_reset_password(self, data):
        if not self._require_admin():
            return
        username = (data.get("username") or "").strip()
        new_pw = data.get("new_password") or ""
        try:
            db.reset_user_password(username, new_pw)
            _del_sessions_for_user(username)
        except ValueError as e:
            self._json({"error": str(e)})
            return
        self._json({"ok": True})

    def _api_admin_set_role(self, data):
        if not self._require_admin():
            return
        username = (data.get("username") or "").strip()
        role = data.get("role") or "user"
        try:
            db.set_user_role(username, role)
            _del_sessions_for_user(username)
        except ValueError as e:
            self._json({"error": str(e)})
            return
        self._json({"ok": True})

    def _api_admin_delete_user(self, data):
        if not self._require_admin():
            return
        username = (data.get("username") or "").strip()
        delete_history = bool(data.get("delete_history"))
        try:
            db.delete_user(username, delete_history)
            _del_sessions_for_user(username)
        except ValueError as e:
            self._json({"error": str(e)})
            return
        self._json({"ok": True})

    def _api_check_cookie(self, src):
        """验证 SESSDATA 是否有效，返回登录状态（供前端显示 + 下载前预检）"""
        # 兼容 GET(parse_qs, 值为列表) 和 POST(dict)
        if isinstance(src, dict):
            cookie = src.get("cookie", "") or src.get("sessdata", "")
        else:
            cookie = src.get("cookie", [""])[0] if src.get("cookie") else ""
        # 若未显式传入，尝试从当前登录用户的配置读取
        if not cookie:
            cookie = load_config(self.current_user).get("sessdata", "")
        if not cookie:
            self._json({"login": False, "code": -101, "msg": "未设置 SESSDATA"})
            return
        try:
            api = BilibiliAPI(cookie)
            result = api.check_login()
        except Exception as e:
            result = {"login": False, "code": -1, "msg": str(e)}
        # 只回传状态与掩码，不回传明文（前端已改为依赖服务端配置，不再需要同步 cookie）
        result["has_sessdata"] = bool(cookie)
        result["sessdata_masked"] = _mask_secret(cookie)
        self._json(result)

    def _api_up_card(self, params):
        """按 UID 获取 UP 主头像/昵称（B站 card 接口，免 SESSDATA）。

        用于收藏列表头像兜底：SESSDATA 失效时 get_user_info() 的方案3/4 拿不到 face，
        前端可以拿这个接口补回来。失败一律返回 ok=False，不抛异常给客户端。
        """
        if isinstance(params, dict):
            raw = params.get("mid", "") or params.get("uid", "")
        else:
            _v = params.get("mid") or params.get("uid")
            raw = _v[0] if _v else ""
        mid = "".join(ch for ch in str(raw) if ch.isdigit())
        if not mid:
            self._json({"ok": False, "error": "缺少有效UID"})
            return
        try:
            info = BilibiliAPI().get_up_card(mid)
        except Exception:
            info = None
        if info:
            self._json({"ok": True, **info})
        else:
            self._json({"ok": False, "error": "暂时无法获取该UP主信息"})

    def _api_self(self, params):
        """返回当前登录用户的信息（头像/昵称/UID/等级），供前端『我的』栏展示。"""
        cookie = params.get("cookie", [""])[0] or load_config(self.current_user or DEFAULT_USER).get("sessdata", "")
        if not cookie:
            self._json({"login": False})
            return
        try:
            info = BilibiliAPI(cookie).get_self_info()
        except Exception as e:
            self._json({"login": False, "error": str(e)})
            return
        self._json(info)

    def _api_watchlater(self, params):
        """返回登录用户的『稍后再看』列表。"""
        cookie = params.get("cookie", [""])[0] or load_config(self.current_user or DEFAULT_USER).get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法获取稍后再看", "code": -101})
            return
        try:
            items = BilibiliAPI(cookie).get_watch_later()
        except Exception as e:
            self._json({"error": str(e)})
            return
        self._json({"items": items, "count": len(items)})

    def _api_favorites(self, params):
        """返回登录用户创建的收藏夹列表（每个收藏夹含首页资源）。"""
        cookie = params.get("cookie", [""])[0] or load_config(self.current_user or DEFAULT_USER).get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法获取收藏夹", "code": -101})
            return
        try:
            folders = BilibiliAPI(cookie).get_favorites()
        except Exception as e:
            self._json({"error": str(e)})
            return
        self._json({"folders": folders})

    # ---- 扫码登录（二维码）----

    def _api_qr_generate(self, _payload=None):
        """生成登录二维码：返回 base64 PNG 图片 + 票据 key。
        若 qrcode 库缺失，返回 qr_unavailable 提示前端改用 Cookie 输入。
        """
        if not _QR_AVAILABLE:
            self._json({"qr_unavailable": True,
                        "error": "后端未安装 qrcode 库，无法生成二维码，请使用 Cookie 登录"})
            return
        try:
            api = BilibiliAPI()
            gen = api.qr_generate()
            qr = qrcode.QRCode(box_size=8, border=2,
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(gen["url"])
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = BytesIO()
            img.save(buf, format="PNG")
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            _qr_user = self.current_user or DEFAULT_USER
            st = _get_qr_state(_qr_user)
            with _qr_lock:
                st["qrcode_key"] = gen["qrcode_key"]
                st["image"] = b64
                st["expires_at"] = time.time() + QR_TTL
                st["last_status"] = "scanning"
                st["last_message"] = "等待扫码"
            self._json({"ok": True, "qrcode_key": gen["qrcode_key"],
                        "image": b64, "expires_in": QR_TTL})
        except Exception as e:
            self._json({"ok": False, "error": str(e)})

    def _api_qr_poll(self, data):
        """轮询扫码状态。前端传入 qrcode_key（或直接用服务端缓存的）。
        成功时把完整 cookie 同步进配置（sessdata 取 SESSDATA 值），并回传登录信息。
        """
        _qr_user = self.current_user or DEFAULT_USER
        st = _get_qr_state(_qr_user)
        key = (data or {}).get("qrcode_key") or st.get("qrcode_key")
        if not key:
            self._json({"ok": False, "error": "请先生成二维码"})
            return
        try:
            api = BilibiliAPI()
            res = api.qr_poll(key)
        except Exception as e:
            self._json({"ok": False, "error": str(e)})
            return

        with _qr_lock:
            st["last_status"] = res["status"]
            st["last_message"] = res.get("message", "")

        if res["status"] == "success" and res.get("cookie"):
            cookie = res["cookie"]
            # 解析 SESSDATA 值（兼容将来多字段并存），写入 config.sessdata
            sess = ""
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("SESSDATA="):
                    sess = part[len("SESSDATA="):]
                    break
            _user = _qr_user
            cfg = load_config(_user)
            if not sess:
                # 理论上不会走到这里（qr_poll 已校验 cookie 含 SESSDATA）
                self._json({"ok": False, "error": "登录成功但未取到 SESSDATA，登录态无效"})
                return
            # sessdata 字段只存 SESSDATA 的值本身（不含 "SESSDATA=" 前缀），
            # 其它接口自行拼 "SESSDATA=" + 值；不再兜底存整串，避免混入其它字段。
            cfg["sessdata"] = sess
            save_config(cfg, _user)
            bilibili.VERIFY_SSL = not cfg.get("insecure_tls", False)
            # 用新 cookie 取登录信息，回传前端
            info = BilibiliAPI(cookie).get_self_info() if cookie else {"login": False}
            # 只回传登录结果与掩码：明文 SESSDATA 已写入 config.json，前端不需要也不该持有。
            self._json({"ok": True, "status": "success", "has_sessdata": bool(sess),
                        "sessdata_masked": _mask_secret(sess), "self": info})
            return

        # 未成功：回传当前状态（含失效/待确认/未扫码）
        self._json({"ok": True, "status": res["status"],
                    "message": res.get("message", ""),
                    "code": res.get("code")})

    def _api_qr_status(self, _payload=None):
        """查询当前二维码的剩余有效期与最近状态（供前端刷新倒计时/过期判定）。"""
        st = _get_qr_state(self.current_user or DEFAULT_USER)
        with _qr_lock:
            expires = st.get("expires_at", 0)
            remain = max(0, int(expires - time.time()))
            self._json({
                "ok": True,
                "has_qr": bool(st.get("qrcode_key")),
                "expires_in": remain,
                "status": st.get("last_status"),
            })

    def _preflight_check(self, cookie):
        """下载前预检 SESSDATA 有效性。
        返回错误提示字符串（应直接拦截下载）；返回 None 表示可继续。
        仅当明确判定为『未登录/过期』(-101 或 nav 成功但 isLogin=False) 才拦截，
        风控类错误(-352/-412 等)不拦截，留给实际下载流程处理。
        """
        if not cookie:
            return None
        try:
            st = BilibiliAPI(cookie).check_login()
            if not st.get("login") and st.get("code") in (-101, 0):
                return (f"SESSDATA 已失效或过期（{st.get('msg', '')}），"
                        f"请在右上角『Cookie设置』重新填入有效的 SESSDATA 后再下载。")
        except Exception:
            pass
        return None

    # ---- 日志（静默处理，不刷屏）----

    def log_message(self, *args):
        pass


# ========================================================
# 启动
# ========================================================

def _mask_secret(value):
    """脱敏展示：保留首尾各 4 位，中间打码（长度 ≤12 时整串打码）。"""
    s = str(value or "")
    if not s:
        return ""
    if len(s) <= 12:
        return "*" * len(s)
    return f"{s[:4]}{'*' * 8}{s[-4:]}"


def _mask_url(url):
    """把 URL 里的密钥段打码后再进日志。

    Server酱的 SendKey 是 URL 路径的一部分（.../push/<SendKey>.send），
    企业微信/钉钉的 token 也是查询串的一部分。原样写进日志的后果是：
    任何人打开「下载 server.log」就拿到了推送通道的完整凭据。
    这里只保留 scheme://host/... 与查询串的键名，值全部打码。
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except Exception:
        return "<无效URL>"
    if not parts.scheme or not parts.netloc:
        return "<无效URL>"
    # 路径里最后一段通常是密钥，保留层级结构、把末段打码
    segs = [s for s in parts.path.split("/") if s]
    if segs:
        segs[-1] = "***"
    path = "/" + "/".join(segs) if segs else ""
    # 查询串只保留键名，值一律打码（SendKey/token/secret 都可能在这里）
    keys = [k for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
    query = "&".join(f"{k}=***" for k in keys)
    out = f"{parts.scheme}://{parts.netloc}{path}"
    if query:
        out += "?" + query
    return out


def main():
    global PORT, ACCESS_TOKEN, SYNC
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    # 初始化下载历史数据库（SQLite），首次运行自动建表 + 迁移
    db.init_db()
    # 启动引导：若 .env 配置了 ADMIN_USER / ADMIN_PASSWORD，确保该管理员账号存在
    # 且密码/角色以 .env 为准（忘记密码时改 .env 重启即可重置）
    _admin_user = os.environ.get("ADMIN_USER", "").strip()
    _admin_pass = os.environ.get("ADMIN_PASSWORD", "").strip()
    if _admin_user and _admin_pass:
        db.ensure_admin_user(_admin_user, _admin_pass)
        print(f"  管理员账号已就绪: {_admin_user}")
    cfg = load_config()
    # 根据配置初始化 TLS 校验开关（默认 insecure_tls=true → 不校验，兼容代理/抓包）
    bilibili.VERIFY_SSL = not cfg.get("insecure_tls", False)
    # 端口：env BILI_DL_PORT > config["port"] > 8000（旧版硬编码 8000，自动下载自调用也跟着挂）
    PORT, port_src = _resolve_port(cfg)
    # 监听地址：优先用环境变量 BIND_HOST（compose 中设为 0.0.0.0，供同网络 Caddy 反代）；
    # 未设置时回落配置 host，再回落 127.0.0.1（本地开发默认只监听本机，安全）
    host = os.environ.get("BIND_HOST") or cfg.get("host") or "127.0.0.1"
    # 云端同步：后台线程，默认 disabled（sync.json 里 enabled=true 才真正上传）
    SYNC = cloudsync.CloudSync(BASE_DIR, _sync_download_roots, db)
    SYNC.start()
    try:
        server = ThreadingHTTPServer((host, PORT), Handler)
    except OSError as e:
        print(f"[启动失败] 无法监听 {host}:{PORT} — {e}")
        print("  端口被占用时可用环境变量 BILI_DL_PORT 或 config.json 的 port 换一个。")
        raise SystemExit(1)
    # 以真实绑定端口回填（port=0 或绑定异常时也能拿到正确值，供内部自调用使用）
    PORT = server.server_address[1]
    if not _is_loopback_host(host):
        ACCESS_TOKEN = _get_access_token(cfg) or None
        if ACCESS_TOKEN:
            print(f"[安全] 正在监听非回环地址 {host}:{PORT}，已启用鉴权。")
            print("       浏览器：打开站点注册账号（首个账号自动成为管理员），之后用账号密码登录。")
            print("       脚本/CLI：请求头带 X-Access-Token 或查询串 ?token=，令牌见 config.json。")
            print("       自助注册默认只在初始化时开放；需要放开请把 allow_register 设为 true。")
        else:
            print("[警告] 非回环监听但生成访问令牌失败，接口可能拒绝服务。")
    print("=" * 50)
    print("  B站下载器 已启动！")
    print(f"  浏览器打开: http://localhost:{PORT}  (端口来源: {port_src})")
    print(f"  下载目录:   {get_download_base()}")
    print("  按 Ctrl+C 停止服务器")
    print("=" * 50)
    # 启动定时检查调度器（若配置启用）
    start_auto_scheduler()

    def _graceful_stop(signum=None, frame=None):
        """优雅停机：Docker 发 SIGTERM 不会触发 KeyboardInterrupt，
        不注册这个 handler 时正在跑的同步上传/自动检查会被硬杀，任务停在中间态。"""
        print("\n正在停止服务器…")
        stop_auto_scheduler()
        if SYNC is not None:
            try:
                SYNC.stop()
            except Exception:
                pass
        get_download_executor().shutdown(wait=False)
        # shutdown() 必须在 serve_forever 之外调用，否则会死锁
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        import signal
        signal.signal(signal.SIGTERM, _graceful_stop)
        signal.signal(signal.SIGINT, _graceful_stop)
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _graceful_stop()


if __name__ == "__main__":
    main()
