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
import re
import gzip
import json
import hmac
import hashlib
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

# 业务模块统一放在 blbl/ 包内（按类型归拢），入口 server.py 留在根目录。
# 宝塔/命令行启动指向的仍是 <程序目录>/server.py，故 BASE_DIR 语义不变。
from blbl import bilibili
from blbl import db
from blbl import cloudsync
from blbl import liverecord
from blbl.bilibili import (
    BilibiliAPI, download_tasks, update_task, sanitize_filename, dyn_folder_type_from_dynamic,
    DownloadCancelled, cancel_task, is_cancelled, clear_cancel, _classify_error, tasks_lock,
    get_task, snapshot_tasks, snapshot_tasks_incremental, TASK_ACTIVE_STATUS,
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

# 免访问令牌的接口：健康探针与 /api/me（前端据此决定是否弹口令框）。
# 浏览器在其余 /api/ 请求上注入 X-Access-Token 头通过令牌门；不再下发令牌 cookie。
_TOKEN_EXEMPT = frozenset({"/api/health", "/api/me", "/api/login"})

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
    "speed_limit", "proxy", "download_types", "ffmpeg_timeout",
    # TLS 校验开关：必须可写，否则 _api_save_config 里那段
    # `if "insecure_tls" in data: bilibili.VERIFY_SSL = ...` 永远不可达 ——
    # 键在到达该分支前就被白名单丢掉了，用户在界面上改不动、也看不到报错。
    # 它只影响证书校验（不改变监听/鉴权行为），放开的风险可控。
    "insecure_tls",
    # 自动监控
    "auto_uids", "auto_cutoff_date", "auto_schedule_enabled", "auto_interval",
    "auto_cooldown_minutes",
    # 直播录制（liverecord.normalize_config 负责取值收敛）
    "live_record_enabled", "live_qn", "live_segment_minutes",
    "live_reconnect_delay", "live_max_retry",
    # 常用 UP 主
    "fav_ups",
    # 登录态
    "sessdata",
    # 企业微信机器人 webhook 属于自动监控通知，仍由 /api/config 写入；
    # 网盘同步的 enabled/remote_dir/delete_local/... 只走 /api/sync/config，
    # 以免两个入口互相覆盖（这里曾混入 5 个网盘键）。
    "wecom_webhook",
})

PORT = DEFAULT_PORT
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 实际生效的监听地址与来源，由 main() 填写，供 /api/config 如实回显。
# 之前 /api/config 直接回显库内 host（0.0.0.0），而进程实际只监听 127.0.0.1，
# 排查时极易被误导——把「库里的值」和「真正生效的值」区分开。
_EFFECTIVE_HOST = ""
_EFFECTIVE_HOST_FROM_ENV = False

# 云端同步（百度网盘）：main() 里创建并启动；测试或未启动状态下为 None
SYNC = None
# 直播录制器：main() 里创建；测试/未启动状态下为 None
LIVEREC = None


def _log_internal_error(method, path, exc):
    """记录 5xx 的真实原因到 stderr（服务器日志里能查），但不回吐给客户端。"""
    try:
        print(f"[500] {method} {path} -> {type(exc).__name__}: {exc}")
    except Exception:
        pass


def _kick_sync(paths=None):
    """通知同步线程有新文件（下载成功后调用，绝不抛异常影响下载）。

    只把「本次真正落盘的具体文件」标记为 fresh（P1-14）：传入目录时在此展开为
    其中的文件，不再用目录前缀让整棵子树都跳过 settle——否则刚开写的文件会被
    误判为已稳定，可能在未写完时就被上传并被 delete_local 删掉。
    """
    if SYNC is not None:
        try:
            files = []
            for p in (paths if isinstance(paths, list) else [paths]):
                if not p:
                    continue
                p = str(p)
                if os.path.isdir(p):
                    for dp, _, fns in os.walk(p):
                        for fn in fns:
                            files.append(os.path.join(dp, fn))
                elif os.path.isfile(p):
                    files.append(p)
            SYNC.kick(files)
        except Exception:
            pass


STATIC_DIR = os.path.join(BASE_DIR, "static")

# 静态资源压缩缓存：{文件路径: (etag, 原始字节, gzip字节)}
# 文件不变时复用上次的 gzip 结果，避免每次请求都重新压缩（230KB 压缩约 10ms）。
# 只缓存压缩产物，不缓存响应头；ETag 变化即视为换了文件，自动重算。
_STATIC_GZ_CACHE = {}
_STATIC_GZ_CACHE_LOCK = threading.Lock()
_STATIC_GZ_CACHE_MAX = 32   # 静态文件就十来个，32 足够，防异常膨胀

# UP 主名片缓存（/api/up_card）：{mid: (ts, info|None)}
# 该接口每次都要打 B站 card API（200~500ms），而头像/昵称几乎不会变。
# 前端在监控列表里会为每个缺头像的 UP 各拉一次，串行最坏 6 次 ≈ 3 秒。
# 缓存 24 小时：失败结果也缓存（None），避免反复重试打爆 B站接口。
_UP_CARD_CACHE = {}
_UP_CARD_LOCK = threading.Lock()
_UP_CARD_TTL = 86400        # 24 小时
_UP_CARD_MAX = 500          # 上限，防异常膨胀

# 配置读缓存：GET /api/config 每次都要开 SQLite 连接读 30 行再逐行 json 解析（0.62ms）。
# 配置只在 POST /api/config 或网盘同步设置变更时才会变，用版本号失效即可。
_CONFIG_CACHE = {"data": None, "ver": -1}
_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_VER = [0]           # 用可变容器当计数器，避免 global 声明散落各处


def _bump_config_version():
    """配置被写之后调用：让 GET /api/config 的缓存失效。"""
    with _CONFIG_CACHE_LOCK:
        _CONFIG_VER[0] += 1


def _resolve_subdir(env_key, default_name):
    """可被环境变量覆盖的子目录（下载/日志）。

    部署时常把「程序目录」和「数据目录」分开放（程序只读、数据在独立分区，
    或需要给下载目录更大的盘），因此允许环境变量把这两个目录指到别处。
    相对路径按程序目录解析，绝对路径原样使用。
    """
    env = (os.environ.get(env_key) or "").strip()
    if not env:
        return os.path.join(BASE_DIR, default_name)
    return env if os.path.isabs(env) else os.path.join(BASE_DIR, env)


DOWNLOAD_DIR = _resolve_subdir("BILI_DL_DOWNLOAD_DIR", "downloads")
LOGS_DIR = _resolve_subdir("BILI_DL_LOG_DIR", "logs")


def _sync_download_roots():
    """单用户版：默认下载目录 + 配置里自定义的 download_dir。"""
    roots = [DOWNLOAD_DIR]
    try:
        d = str(load_config().get("download_dir") or "").strip()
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


def _auth_mode():
    """鉴权开关的三档取值：on / off / auto（默认）。

    为什么要这个变量：原先"是否鉴权"完全由监听地址推断 —— 非回环才开。
    这在反代场景下是个洞：应用监听 127.0.0.1:8000，nginx 把
    https://域名/ 反代过来，应用看到的来源永远是本机，于是判定"回环 =
    内网 = 不用鉴权"，公网访客反而畅通无阻。所以必须允许显式指定：

        BILI_DL_AUTH=on    强制开启登录（反代/公网部署用它）
        BILI_DL_AUTH=off   强制关闭（明确知道自己在干什么才用）
        BILI_DL_AUTH=auto  维持旧行为：按监听地址推断
    """
    v = (os.environ.get("BILI_DL_AUTH") or "").strip().lower()
    if v in ("1", "on", "true", "yes", "force"):
        return "on"
    if v in ("0", "off", "false", "no", "none"):
        return "off"
    return "auto"


def _resolve_port(cfg=None):
    """端口解析优先级：环境变量 BILI_DL_PORT > 配置里的 port > 8000。"""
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


# 是否要求账号密码登录。由 main() 在 host 非回环（或 BILI_DL_AUTH=on）时置 True；
# 浏览器侧由前端在 /api/ 请求上注入 X-Access-Token 头，服务端不再下发令牌 cookie。
#
# 这里只存开关，不存令牌本身。令牌一律由 _current_access_token() 按【当前】库内
# 账号密码现算——早期版本在启动时把令牌算一次存进 ACCESS_TOKEN，结果改密码后
# 旧令牌照样能过（校验比的是内存里的旧值），改密这个动作形同没有下线旧会话。
_AUTH_ENABLED = False
_COOKIE_TOKEN = "bili_token"

# 单用户登录：账号/口令存在配置里（app_config 表），口令以 PBKDF2 哈希存储。
DEFAULT_LOGIN_USER = "admin"
DEFAULT_LOGIN_PASSWORD = "admin"


def _login_credentials(cfg=None):
    """取库内账号密码。

    这里刻意区分「键不存在」与「键存在但为空」：
    以前两者都用 `or DEFAULT`，于是把密码清成空串时**静默变回 admin** ——
    用户以为锁屏了，实际门牌换成了默认口令（实测 `login_password=""` →
    返回 `('u','admin')`）。现在只有键缺失才用默认值，空串/纯空白原样返回，
    交给 `_credentials_problem()` 判为无效并拒绝登录。
    """
    try:
        cfg = dict(cfg if cfg is not None else load_config())
    except Exception:
        cfg = {}
    u = cfg.get("login_user")
    p = cfg.get("login_password")
    u = DEFAULT_LOGIN_USER if u is None else str(u)
    p = DEFAULT_LOGIN_PASSWORD if p is None else str(p)
    return u, p


def _credentials_problem(cfg=None):
    """凭据是否可用；返回 None 表示正常，否则返回给用户看的原因。

    空密码不等于"不设防"，而是"任何人都能登录"——必须挡掉。
    """
    try:
        u, p = _login_credentials(cfg)
    except Exception:
        return "无法读取库内登录凭据"
    if not u.strip():
        return "库内 login_user 为空，登录已被拒绝"
    if not p.strip():
        return "库内 login_password 为空，登录已被拒绝"
    return None


_PASSWORD_HASH_PREFIX = "pbkdf2_sha256"
_PASSWORD_HASH_ITERATIONS = 200000


def _hash_password(plain):
    """把明文口令变成 `pbkdf2_sha256$迭代数$盐$摘要` 形式。

    以前 login_password 是明文入库的，而库文件默认 644 —— 同机任意用户
    `sqlite3` 一下就能读到面板口令。改用带随机盐的 PBKDF2 后，拿到库也
    无法反推口令；随机盐还保证「同样两个密码」在库里长得不一样。
    """
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt,
                             _PASSWORD_HASH_ITERATIONS)
    return "%s$%d$%s$%s" % (
        _PASSWORD_HASH_PREFIX,
        _PASSWORD_HASH_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def _is_password_hash(value):
    return isinstance(value, str) and value.startswith(_PASSWORD_HASH_PREFIX + "$")


def _verify_password(plain, stored):
    """校验口令。`stored` 是哈希就用 PBKDF2 比，是旧明文就走明文比对（兼容旧库）。"""
    if not plain or stored is None:
        return False
    stored = str(stored)
    if _is_password_hash(stored):
        try:
            _p, iters, salt_b64, hash_b64 = stored.split("$", 3)
            salt = base64.b64decode(salt_b64)
            expect = base64.b64decode(hash_b64)
            actual = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt,
                                         int(iters))
            return hmac.compare_digest(actual, expect)
        except (ValueError, TypeError):
            return False
    # 旧库：还没迁移的明文口令。比完由调用方决定是否顺手升级成哈希。
    return hmac.compare_digest(plain.encode("utf-8"), stored.encode("utf-8"))


def _migrate_password_to_hash():
    """把库里的明文口令一次性升级成哈希（幂等）。

    返回 True 表示做了升级。升级后 —— 由账号+口令派生出的旧令牌全部失效，
    需要重新登录一次，这是预期的：令牌的派生材料从明文换了哈希。
    """
    try:
        cfg = load_config()
    except Exception:
        return False
    if not isinstance(cfg, dict):
        return False
    stored = cfg.get("login_password")
    if stored is None or not str(stored).strip() or _is_password_hash(stored):
        return False
    cfg = dict(cfg)
    cfg["login_password"] = _hash_password(str(stored))
    try:
        ok, _ = db.update_config(lambda _cfg: cfg)
    except Exception:
        return False
    return bool(ok)


def _derive_login_token(user, secret):
    """由账号+**库内存储的凭据材料**派生固定登录令牌（重启后仍有效，无需会话表）。

    注意第二个参数是「库里存的那个值」，不是用户输入的明文：
    口令改成 PBKDF2 哈希之后，服务端已无法从明文复算（也不该保存明文），
    因此令牌改为对存储值做 HMAC。改密码 → 存储值变 → 旧令牌全部失效，
    行为与改造前一致。
    """
    salt = "bili-dl-single-user-v1"
    return hmac.new(salt.encode("utf-8"), ("%s:%s" % (user, secret)).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _current_access_token():
    """按当前库内账号密码现算令牌；未启用鉴权返回 None。

    每次校验都重算，所以改密码的那一刻起，所有用旧密码派生的令牌立刻失效
    （包括正在使用中的浏览器会话），不需要重启项目来"生效"。
    """
    if not _AUTH_ENABLED:
        return None
    try:
        if _credentials_problem() is not None:
            return None
        u, p = _login_credentials()
    except Exception:
        return None
    return _derive_login_token(u, p)


# 登录失败节流（P0）：同一来源连续失败后强制等待，挡住在线爆破。
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILS = {}          # ip -> [失败次数, 下次允许尝试的时间戳]
_LOGIN_MAX_FAILS = 5
_LOGIN_BACKOFF = 30        # 秒
# 失败表修剪阈值：过期的记录在这里被清掉。以前只有"登录成功"才 pop 自己的
# ip，被爆破时表只增不减（每个来源一条），长期跑就是慢性内存泄漏。
_LOGIN_FAILS_MAX = 4096


# ========================================================
# 日志系统（控制台 + 按天滚动文件）
# ========================================================

_logger = logging.getLogger("bili-dl")
_logger.setLevel(logging.DEBUG)

# 控制台 handler
_console = logging.StreamHandler()
_console.setLevel(logging.INFO)
_console.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
_logger.addHandler(_console)

# 文件 handler（每天滚动，保留 7 天）
#
# 这里必须容错：进程常以低权限用户运行，而程序目录可能属 root，建目录/开
# 文件会抛 PermissionError。原先是裸 makedirs + TimedRotatingFileHandler，
# 一旦失败直接在【导入期】炸掉整个服务（连"日志目录不可写"这句话都打不出来），
# 表现为进程起来就退出、毫无线索。所以失败时降级为仅控制台日志。
try:
    os.makedirs(LOGS_DIR, exist_ok=True)
    _file_handler = TimedRotatingFileHandler(
        os.path.join(LOGS_DIR, "server.log"),
        when="midnight", interval=1, backupCount=7, encoding="utf-8",
    )
    _file_handler.setLevel(logging.DEBUG)
    _file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    _logger.addHandler(_file_handler)
except OSError as _log_err:
    _logger.warning("日志目录 %s 不可用（%s），已降级为仅控制台输出。"
                    "请把目录属主改为运行用户，或用环境变量 BILI_DL_LOG_DIR 指向可写目录。",
                    LOGS_DIR, _log_err)

# 静默 urllib / urllib3 的调试输出
logging.getLogger("urllib3").setLevel(logging.WARNING)

# 默认画质：1080P
_DEFAULT_QN = 80
# 默认下载类型：与前端 app.js 的 DYN_CATEGORIES 保持一致（含充电专属/未知）
DEFAULT_DOWNLOAD_TYPES = ("投稿视频", "动态视频", "充电专属", "图文", "文字", "专栏", "转发", "联合投稿", "未知")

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

# ===== 重负载总闸门 =====
# 下载与网盘上传会同时抢 CPU（2 核机器上尤其明显）：下载是多线程分段 + 写盘，
# 上传要算 MD5 + 加密上传。两者各跑各的并发数时，线程数可以叠加到十几二十个，
# 把动态卡翻页、状态轮询这些「用户正在等的请求」挤到没 CPU 用。
# 这里给「重负载」设一个跨模块共享的总额度：下载任务和上传任务都必须先拿它。
# 额度按 CPU 核数定（2 核 → 2 个），保证始终留出余量给交互请求。
_HEAVY_IO_SEM = None
_HEAVY_IO_LOCK = threading.Lock()


def get_heavy_io_semaphore():
    """跨模块的重负载闸门（下载 + 上传共享）。

    按 CPU 核数取额度：单核留 1，2 核 2，4 核以上 3。
    这样「下载在跑」时上传会自动排在后面，不会两边同时吃满 CPU。
    """
    global _HEAVY_IO_SEM
    with _HEAVY_IO_LOCK:
        if _HEAVY_IO_SEM is None:
            try:
                _cores = os.cpu_count() or 2
            except Exception:
                _cores = 2
            if _cores <= 1:
                _slots = 1
            elif _cores <= 2:
                _slots = 2
            else:
                _slots = min(3, _cores - 1)
            _HEAVY_IO_SEM = threading.BoundedSemaphore(_slots)
        return _HEAVY_IO_SEM
DEFAULT_MAX_CONCURRENT = 1          # 默认同时下载数量（用户可在设置里调）
# 默认值取 1：本机 2 核，下载是「多线程分段 + 写盘」，同时跑 2 个任务
# 会有 6 个线程抢 2 核，动态翻页/状态轮询会明显卡顿。单任务串行反而
# 更快完成（每条都能用满带宽），也不会把交互请求挤掉。
TASK_KEEP_DONE = 50                 # 自动清理后保留的已完成任务上限
TASK_AUTO_CLEANUP_THRESHOLD = 150   # 任务总数超过此值时触发自动清理

# ========================================================
# 扫码登录状态（内存态，重启即丢，符合「本地临时票据」语义）
#   _qr_state: {qrcode_key, image, expires_at, last_status, last_message}
#   expires_at 用于前端倒计时与后端过期判定（B站 默认 180 秒）
# ========================================================
_qr_lock = threading.Lock()
_qr_state = {"qrcode_key": None, "image": None, "expires_at": 0,
             "last_status": None, "last_message": ""}

def _get_qr_state():
    """单用户版：全局唯一的二维码状态。"""
    return _qr_state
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

    _concurrency_sem_value 记的是**名义容量**（= 最近一次生效的 max_concurrent），
    不是当前可用许可数：任务自己的 acquire/release 不经过这里，不参与记账。
    因此扩容量就 release、缩小容量就 acquire，名义容量随之增减。
    缩容时若许可都在途（acquire 拿不到），只能收多少算多少，
    剩下的缺口留给下一次调用继续收——所以调用点要能重复进来。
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
        if delta == 0:
            return _concurrency_sem
        if delta > 0:
            # 扩容：放回许可。到初始上限就停（BoundedSemaphore 会 ValueError）。
            for _ in range(delta):
                try:
                    _concurrency_sem.release()
                except ValueError:
                    break  # 已到初始上限 MAX_CONCURRENT_CAP
                _concurrency_sem_value += 1
        else:
            # 缩容：收回许可，收回多少名义容量就减多少。
            # 以前这里和扩容共用 `+= applied`，缩容时把容量又加了回去，
            # 结果是 value 单调上涨、delta 恒为负，把并发数从 5 调小到 2 之后
            # 再调回 5 永远调不动（实测 value: 5 → 收一次 6 → 再收 10）。
            for _ in range(-delta):
                if not _concurrency_sem.acquire(blocking=False):
                    break  # 许可都在途，下次再收
                _concurrency_sem_value -= 1
        return _concurrency_sem


def _autoclean_tasks():
    """任务总数过多时清理最旧的已结束任务（实现收敛到 bilibili.cleanup_finished_tasks）。"""
    return bilibili.cleanup_finished_tasks(
        max_total=TASK_AUTO_CLEANUP_THRESHOLD, keep=TASK_KEEP_DONE)


# ========================================================
# 下载提交（含持久化）
#   原实现只有内存字典 download_tasks：进程重启/崩溃时，排队中和正在下的
#   任务**静默消失** —— 不落历史、不标失败、前端列表直接空了。用户以为下好了。
#   现在「未结束」任务额外记一行到 download_queue 表，启动时据此重新排队；
#   到达终态即删行，所以表不会无限增长。
# ========================================================

def submit_download(kind, params, task_id=None):
    """把一条下载提交进并发队列，并把元信息落库以便重启恢复。

    返回 task_id。params 必须含重试所需的全部字段（与原实现一致）。
    """
    params = params or {}
    task_id = task_id or uuid.uuid4().hex
    title = params.get("title", "")
    upname = params.get("username", "未知UP主")
    ttype = params.get("task_type", kind)
    # 写入完整元信息（含 params 供失败重试）
    update_task(task_id, "queued", 0, "排队中...", title=title,
                upname=upname, task_type=ttype, params=params)
    # 先落库再入线程池：宁可多一条待恢复记录，也不要「已提交但重启后查无此人」。
    db.queue_put(task_id, kind, params, title=title, upname=upname, ttype=ttype)
    sem = get_concurrency_semaphore()
    get_download_executor().submit(_run_download_limited, sem, task_id, kind, params)
    return task_id


def _run_download_limited(sem, task_id, kind, params):
    """在线程池里排队等并发槽位，拿到槽位后才真正下载完并清理队列行。

    两级闸门：
      1) sem           —— 下载自身的并发上限（max_concurrent 可调）
      2) _HEAVY_IO_SEM —— 与网盘上传共享的「重负载总闸」，按 CPU 核数限额。
    先拿总闸再拿自身闸：总闸是全局稀缺资源，早点排队才能公平，
    也让上传任务看到「下载在排队」时不至于抢光 CPU。
    """
    heavy = get_heavy_io_semaphore()
    heavy.acquire()
    try:
        sem.acquire()
        try:
            db.queue_set_status(task_id, "running")
            _run_download(task_id, kind, params)
        finally:
            sem.release()
    finally:
        heavy.release()
        # 无论成功/失败/取消/跳过，任务都已到达终态，队列表里的这行使命结束。
        # 放在 finally 而非各分支里，避免将来新增 return 分支时漏删。
        db.queue_drop(task_id)


def restore_pending_tasks():
    """启动时把上次没跑完的任务重新排队。

    返回恢复条数。调用一次即可（main() 内在开始监听后调用）。
    语义：只重排，不保证「断点续传」——半截文件会被 _valid_video_file 判为
    不存在而重下；已下载完的会命中历史去重直接标记完成。这样最坏是重复下载，
    但绝不会像以前那样无声无息地丢掉任务。
    """
    try:
        pending = db.queue_load()
    except Exception as e:
        _logger.error("[队列恢复] 读取待恢复任务失败：%s", e)
        return 0
    # 先清掉明显过期的残留（默认 7 天），避免重启后突然跑起一堆陈年任务。
    try:
        db.queue_purge_orphans()
    except Exception:
        pass
    restored = 0
    # 队列里刻意不存凭据（见 db._redact_queue_params），恢复时从库内配置补回，
    # 否则恢复出来的任务会因缺 cookie 而用游客身份下载（画质被限到 480P 且易被风控）。
    try:
        _restore_cookie = (load_config().get("sessdata") or "")
    except Exception:
        _restore_cookie = ""
    for row in pending:
        try:
            _p = dict(row.get("params") or {})
            # 只补回「本来就没有」的情况，绝不覆盖已有值（将来若允许按任务带凭据，也不会被冲掉）。
            if _restore_cookie and not _p.get("cookie"):
                _p["cookie"] = _restore_cookie
            submit_download(row.get("kind") or "video", _p,
                            task_id=row.get("task_id"))
            update_task(row["task_id"], "queued", 0, "服务重启，已恢复排队...")
            restored += 1
        except Exception as e:
            _logger.error("[队列恢复] 任务 %s 恢复失败：%s", row.get("task_id"), e)
    if restored:
        print(f"[队列恢复] 已把 {restored} 个上次未完成的任务重新排队。")
        _logger.info("[队列恢复] 已恢复 %d 个未完成任务", restored)
    return restored


DEFAULT_USER = "default"


def load_config():
    """读取配置（单用户版：固定 default 配置）。"""
    return db.load_user_config(DEFAULT_USER)


def get_download_base():
    """下载根目录：优先用配置里的 download_dir，否则用默认 DOWNLOAD_DIR。"""
    d = (load_config().get("download_dir") or "").strip()
    return d or DOWNLOAD_DIR


def save_config(config):
    """保存配置（单用户版：固定写 default 配置）。"""
    db.save_user_config(DEFAULT_USER, config)


def _allowed_download_roots():
    """允许作为下载目录的根（按优先级）：环境变量指定目录、默认 downloads、程序目录。

    下载目录是「程序会往里写文件」的路径，必须有个边界。否则登录后（甚至
    CSRF 下）把 download_dir 指到 /etc、/root 之类的位置，就变成了任意目录写入。
    """
    roots = []
    env = (os.environ.get("BILI_DL_DOWNLOAD_DIR") or "").strip()
    if env:
        roots.append(os.path.abspath(env))
    for extra in (os.path.abspath(DOWNLOAD_DIR), os.path.abspath(BASE_DIR)):
        if extra not in roots:
            roots.append(extra)
    return roots


def validate_download_dir(value):
    """校验 download_dir：返回 (是否合法, 规范化路径或错误说明)。

    规则：空串 = 用默认目录；非空必须是绝对路径，且（解析符号链接后）落在
    _allowed_download_roots() 之内。用 realpath 而非 abspath 是为了挡住
    「在允许目录里放一个指向 /etc 的软链」这种绕过。
    确实需要下载到别处时，用 BILI_DL_ALLOW_ANY_DOWNLOAD_DIR=1 显式放开。
    """
    raw = str(value or "").strip()
    if not raw:
        return True, ""
    if "\x00" in raw:
        return False, "下载目录包含非法字符"
    if os.environ.get("BILI_DL_ALLOW_ANY_DOWNLOAD_DIR") == "1":
        return True, os.path.abspath(os.path.expanduser(raw))
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        return False, "下载目录必须是绝对路径（例如 /www/wwwroot/site/downloads）"
    real = os.path.realpath(expanded)
    for root in _allowed_download_roots():
        root_real = os.path.realpath(root)
        if real == root_real or real.startswith(root_real + os.sep):
            return True, os.path.abspath(expanded)
    allowed = "、".join(_allowed_download_roots())
    return False, ("下载目录必须位于以下目录之内：%s"
                   "（如确需改到别处，设置环境变量 BILI_DL_ALLOW_ANY_DOWNLOAD_DIR=1）" % allowed)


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
        # 限流：只有「确实还要继续拉下一批」时才 sleep。
        # 原先无条件 sleep(0.3)：max_batches=1 的常规翻页会在返回前白等 300ms，
        # 而这段时间是**卡在 HTTP 请求线程里**的 —— 混合负载时（下载/上传在跑）
        # 用户点「下一页」体感明显变慢。现在是最后一批就直接返回。
        if fetched < max_batches:
            time.sleep(0.3)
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


def _auto_content_label(d):
    """自动化下载「类型过滤」用的内容标签（与前端 DYN_CATEGORIES 对齐）。

    它是唯一权威的映射：手动检查 / 定时检查（_auto_download_up）与监控胶囊的
    「未下载数量」（_api_auto_status）必须用同一份，否则会出现「日志说无新内容、
    胶囊却还显示 N」的错位。

    优先级：充电专属 > 联合投稿 > （视频类细分投稿/动态/转发）> 专栏 > 图文 > 文字 > 转发 > 未知。
    """
    dtype = d.get("type", "")
    if d.get("charge_only"):
        return "充电专属"
    if _is_joint_submission(d):
        return "联合投稿"
    if dtype == "video":
        # 视频动态 d["type"] 一律是 "video"，真实分类在 dyn_video_type 里。
        # 转发视频会被 _parse_forward_body 改写成 type="video" + type_label="转发"，
        # 必须还原，否则转发视频被误判成投稿/动态视频。
        if d.get("type_label") == "转发":
            return "转发"
        return d.get("dyn_video_type") or "动态视频"
    if dtype == "article":
        return "专栏"
    if dtype == "image":
        return "图文"
    if dtype == "text":
        return "文字"
    if dtype == "forward":
        return "转发"
    return "未知"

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
_auto_log = []            # 最近日志，元素 {"id","ts","msg","level"}
_auto_log_seq = 0
_auto_log_lock = threading.Lock()
# 串行化所有"检查"操作（手动检查 / 立即检查 / 定期检查），避免并发线程同时下载同一UP
# 导致重复下载、历史误判和 part 文件/视频流竞争（[Errno 2] / "视频流文件不存在"）。
_auto_check_lock = threading.Lock()

# 后台定时调度器：单用户版只有一条 Timer。
_auto_schedule_timer = None     # threading.Timer（或 True 占位）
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
    """自动检查结束后推送通知到微信（企业微信群机器人）。

    配置 wecom_webhook（企业微信群机器人的 webhook 完整 URL，含 ?key= 参数）。
    未配置则静默跳过。发送失败只记日志，不影响检查主流程。

    企业微信群机器人消息接口：
      POST https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<KEY>
      请求体 {"msgtype": "text", "text": {"content": "..."}}
      响应 {"errcode": 0, "errmsg": "ok"}（0=成功）
    """
    webhook = str(cfg.get("wecom_webhook") or "").strip()
    if not webhook:
        return
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    content = f"[{label}] 自动下载完成\n时间：{now}\n本次新增：{total_new} 条"
    # 日志里绝不落 webhook key 明文：只保留 host + 打码的 key
    masked = _mask_webhook(webhook)
    try:
        body = json.dumps({
            "msgtype": "text",
            "text": {"content": content},
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            webhook, data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
        if resp_data.get("errcode") == 0:
            auto_log(f"通知已发送(企业微信机器人 {masked})")
        else:
            auto_log(f"通知发送失败(企业微信 {masked}) errcode={resp_data.get('errcode')} "
                     f"errmsg={_mask_secret(str(resp_data.get('errmsg') or ''))}", "error")
    except Exception as e:
        auto_log(f"通知发送失败(企业微信 {masked}): {_mask_secret(str(e)[:300])}", "error")


def _do_auto_check(label="定时检查"):
    """执行一次完整的自动化检查（所有启用 UP 主）。
    供手动触发和定时调度共用，内部加锁保证串行。
    label: 日志前缀（"手动检查"/"定时检查"）。
    """
    global _auto_busy
    if not _auto_check_lock.acquire(timeout=300):
        auto_log("上一次自动化检查仍在执行（超过 5 分钟），跳过本次", "warn")
        return
    _auto_busy = True
    # 先给默认值：下面 try 里若在赋值前就抛异常（load_config 读库失败等），
    # 后面的通知块仍能拿到 cfg / total_new，不会因 NameError 被裸 except 吞掉。
    cfg = {}
    total_new = 0
    try:
        cfg = load_config()
        uids = _sanitize_auto_uids(cfg.get("auto_uids") or [])
        if not uids:
            auto_log("监控列表为空或全部无效，跳过检查")
            return
        cookie = cfg.get("sessdata", "")
        proxy = cfg.get("proxy", "")
        # 没有 Cookie 就别打接口：匿名请求 B站基本直接回 412，
        # 定时任务一天几百次会把出口 IP 的风控分刷上去，还什么都没查到。
        if not cookie:
            auto_log("%s 跳过：未配置 B站 Cookie，请先到「账号」里扫码登录" % label, "warn")
            return
        # 注：拉动态列表不下载，speed_limit 对 fetch_dynamics_batch 无意义，故不传（下载由 _run_download 内部另行读取）。
        api = BilibiliAPI(cookie, proxy=proxy)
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
                total_new += _auto_download_up(api, uid, uname, seen)
        # 直播录制：检查完动态后，顺带过一遍「勾了录直播」的监控 UP。
        # 放在同一轮里做，复用已有检查周期，不额外增加调度链；
        # 独立 try —— 直播接口/ffmpeg 出错不能影响动态检查的结果与通知。
        try:
            if LIVEREC is not None and cfg.get("live_record_enabled"):
                started = LIVEREC.poll_live_states(uids)
                if started:
                    auto_log(f"{label}：检测到 {started} 个 UP 主开播，已自动开始录制")
        except Exception as e:
            auto_log(f"{label}直播检测失败: {e}", "error")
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
    except Exception as e:
        # 不 raise（通知失败不该影响调度链），但要留痕：
        # 裸 except: pass 会让「通知为什么没发」永远查不到原因。
        auto_log(f"完成通知发送异常: {e}", "error")


def _schedule_next_check():
    """安排下一次定时检查（由前一次检查完成时调用，形成闭环）。单用户版只有一条链。"""
    global _auto_schedule_timer
    try:
        cfg = load_config()
        if not cfg.get("auto_schedule_enabled", False):
            auto_log("定时检查已关闭，停止调度")
            with _auto_schedule_lock:
                t = _auto_schedule_timer
                _auto_schedule_timer = None
                if t and t is not True:
                    t.cancel()
            return
        interval = _safe_auto_interval(cfg)
        with _auto_schedule_lock:
            old = _auto_schedule_timer
            if old and old is not True:
                old.cancel()  # 换掉旧 Timer，避免重入时出现两条链
            t = threading.Timer(interval, _run_scheduled_check)
            t.daemon = True
            _auto_schedule_timer = t
            t.start()
        auto_log(f"下一次定时检查: {interval // 60} 分钟后")
    except Exception as e:
        with _auto_schedule_lock:
            t = _auto_schedule_timer
            _auto_schedule_timer = None
            if t and t is not True:
                t.cancel()
        auto_log(f"安排定时检查失败：{e}", "error")
        # 不 raise：调度链即便出错也要能自愈，见 _run_scheduled_check 的 finally 保底


def _run_scheduled_check():
    """定时器回调：执行检查，无论成功失败都安排下一次（异常不终结调度链）。"""
    try:
        _do_auto_check(label="定时检查")
    except Exception as e:
        auto_log(f"定时检查异常：{e}", "error")
    finally:
        # 关键：即便本次检查抛异常，也要重新排下一次，否则整条链永久静默停摆
        try:
            _schedule_next_check()
        except Exception as e:
            auto_log(f"重建定时检查失败：{e}", "error")


def start_auto_scheduler():
    """启动定时检查调度器（由 main() 调用），幂等。单用户版只检查 default 配置一次。"""
    global _auto_schedule_timer
    cfg = load_config()
    if not cfg.get("auto_schedule_enabled", False):
        # 明确打一行：否则日志里只有「下一次定时检查」消失，运维无法分清
        # 是「被关掉了」还是「调度链断了」。
        auto_log("定时检查未启用（auto_schedule_enabled=false），不启动调度")
        return
    with _auto_schedule_lock:
        if _auto_schedule_timer:
            return
        _auto_schedule_timer = True  # 占位，防重入
    # 首次不立即检查，等一个间隔后再开始（避免启动时立即消耗请求额度）
    _schedule_next_check()


def stop_auto_scheduler():
    """停止定时检查调度器。"""
    global _auto_schedule_timer
    with _auto_schedule_lock:
        t = _auto_schedule_timer
        _auto_schedule_timer = None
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
        # 自调用没有浏览器注入的头，不带令牌会被 401 挡住（自动下载静默全挂）。
        headers = {"Content-Type": "application/json"}
        _tok = _current_access_token()
        if _tok:
            headers["X-Access-Token"] = _tok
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


def _auto_download_up(api, uid, uname, seen=None):
    """自动下载UP主的最新内容（遵循下载类型设置）。
    逐批检查，遇到全部已下载的批就停止，不继续向后翻。
    seen: 本次检查的去重集合（跨UP主共享）。
    """
    if seen is None:
        seen = set()
    _user = DEFAULT_USER
    try:
        cfg = load_config()
        types = cfg.get("download_types") if "download_types" in cfg else list(DEFAULT_DOWNLOAD_TYPES)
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
                # 类型标签：统一走 _auto_content_label，与监控胶囊的计数口径一致
                label = _auto_content_label(d)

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
                        "user": DEFAULT_USER,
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
                        "user": DEFAULT_USER,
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
                        "user": DEFAULT_USER,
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
    "/api/search": "_api_search",
    "/api/videos": "_api_videos",
    "/api/dynamics": "_api_dynamics",
    "/api/status": "_api_status",
    "/api/history": "_api_history",
    "/api/history/keys": "_api_history_keys",
    "/api/config": "_api_get_config",
    "/api/check_cookie": "_api_check_cookie",
    "/api/up_card": "_api_up_card",
    "/api/self": "_api_self",
    "/api/watchlater": "_api_watchlater",
    "/api/favorites": "_api_favorites",
    "/api/video_pages": "_api_video_pages",
    "/api/video_page_counts": "_api_video_page_counts",
    "/api/video_infos": "_api_video_infos",
    "/api/auto/log": "_api_auto_log",
    "/api/logs/download": "_api_logs_download",
    "/api/qr/status": "_api_qr_status",
    "/api/sync/status": "_api_sync_status",
    "/api/sync/log": "_api_sync_log",
    "/api/sync/log/export": "_api_sync_log_export",
    "/api/sync/auth_url": "_api_sync_auth_url",
    "/api/backup/export": "_api_backup_export",
    "/api/live/status": "_api_live_status",
    "/api/live/log": "_api_live_log",
}

POST_ROUTES = {
    "/api/login": "_api_login",
    "/api/change_password": "_api_change_password",
    "/api/logout": "_api_logout",
    "/api/download/video": "_api_download_video",
    "/api/download/dynamic": "_api_download_dynamic",
    "/api/config": "_api_save_config",
    "/api/backup/import": "_api_backup_import",
    "/api/check_cookie": "_api_check_cookie",
    "/api/history/clear": "_api_clear_history",
    "/api/history/remove": "_api_history_remove",
    "/api/auto/check": "_api_auto_check",
    "/api/auto/status": "_api_auto_status",
    "/api/download/cancel": "_api_cancel_task",
    "/api/download/retry": "_api_retry_task",
    "/api/tasks/clear": "_api_clear_tasks",
    "/api/live/start": "_api_live_start",
    "/api/live/stop": "_api_live_stop",
    "/api/live/config": "_api_live_config",
    "/api/qr/generate": "_api_qr_generate",
    "/api/qr/poll": "_api_qr_poll",
    "/api/sync/config": "_api_sync_config",
    "/api/sync/scan": "_api_sync_scan",
    "/api/sync/auth_code": "_api_sync_auth_code",
    "/api/sync/reset_failed": "_api_sync_reset_failed",
    "/api/sync/reset_auth": "_api_sync_reset_auth",
}


# 手动检查节流时间戳（避免连点起一堆排队线程）
_last_auto_check_ts = 0


# ========================================================
# 请求处理器
# ========================================================


def _run_download(task_id, kind, params):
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
        # 线程池里没有 handler，请求上下文 不会自动带上用户；
        # 显式指定 owner，否则会读到 default 用户的配置（下载目录/画质全错）。
        cfg = load_config()
        # ffmpeg 超时按库内配置同步（默认 600 秒）。放在任务开始前设置，
        # 这样改配置立刻对新任务生效，不需要重启进程。
        try:
            bilibili.set_ffmpeg_timeout(cfg.get("ffmpeg_timeout", 600))
        except Exception:
            pass
        # 画质以全局 config.qn 为准（"下载设置"为唯一权威；自动下载也读同一字段，二者统一）
        qn = int(cfg.get("qn") or _DEFAULT_QN)
        folder_tpl = cfg.get("folder_template") or None
        file_tpl = cfg.get("file_template") or None
        # 前端已钳制；后端再兜一层，避免构造请求传入负数让全部视频被判超时长
        max_dur = max(0, int(cfg.get("max_duration", 0) or 0))
        num_threads = max(1, min(8, int(cfg.get("download_threads", 2) or 2)))
        # 分P上限与画质一样以服务端配置为准：手动下载的 params 不带 max_pages，
        # 若只看 params 会让用户在设置里填的上限对手动下载完全无效。
        max_pages = max(0, int(cfg.get("max_pages", 0) or 0))
        # 缓存中转：默认开启（固定行为，不暴露配置）。
        #
        # 中转目录**绝不能**用 tempfile.gettempdir()：很多发行版与云主机把 /tmp
        # 挂成 tmpfs（本机 size=868M，纯内存），而 B 站高码率视频动辄数百 MB，
        # 下载中的 .m4s 分段会被全额写进内存 —— 先是 tmpfs 写满报
        # "Disk quota exceeded"，再叠加内核 OOM 直接杀掉进程（本机 kern.log
        # 已记录十余次 oom-kill，其中就有本服务）。表现为「只落了封面，
        # 视频永远下不下来，且每轮定时检查重复重试」。
        #
        # 改为：优先放数据目录旁的 .cache（与 data/ 同盘，通常是真磁盘），
        # 数据目录可用环境变量 BILI_DL_DATA_DIR 指向别的分区，这里跟着走。
        use_cache = True
        cache_root = os.path.join(os.path.dirname(db.DB_PATH), ".cache")
        api = BilibiliAPI(cookie, proxy=cfg.get("proxy", ""), speed_limit=cfg.get("speed_limit", 0)) if cookie else BilibiliAPI(proxy=cfg.get("proxy", ""), speed_limit=cfg.get("speed_limit", 0))
        out_files = []  # 本次真正落盘的文件，下载完成后交给网盘同步做精确 fresh 标记
        # 统一归档结构：下载根/网页账号/B站昵称/来源...（稍后再看、收藏夹、直接搜UP主、动态一致）
        #   例：downloads/mmmmmmmmmn8023/好chi/稍后再看/视频/{标题}.mp4
        _dl_root = os.path.normpath(get_download_base())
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
        # 单用户版：不再插入「网页账号」这一层。
        # 原来路径是 downloads/<账号>/<B站昵称>/...，但本版所有下载都归属固定的
        # DEFAULT_USER（"default"），那一层永远只有一个值、不区分任何东西，
        # 只是让路径凭空多一级（网盘同步到 /apps/bypy/bilibili/default/... 同理）。
        # 现在直接 downloads/<B站昵称>/...。
        # 例外：多用户版（_owner 不是 DEFAULT_USER）仍保留账号层，避免不同账号互相覆盖。
        if str(_owner) != DEFAULT_USER:
            _acct_dir = os.path.join(_dl_root, sanitize_filename(_owner),
                                     sanitize_filename(_bili_name))
        else:
            _acct_dir = os.path.join(_dl_root, sanitize_filename(_bili_name))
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
                out_files = api.download_video(bvid, base_dir, task_id, qn=qn,
                                   folder_template=folder_tpl, file_template=file_tpl,
                                   max_duration=max_dur, num_threads=num_threads,
                                   target_page=page, use_stage=use_cache, cache_root=cache_root,
                                   max_pages=max_pages)
            else:
                # 统一结构：账号/B站昵称/UP主名；多用户、同名 UP 主都不互相覆盖
                base_dir = os.path.join(_acct_dir, sanitize_filename(params.get("username", "未知UP主")))
                os.makedirs(base_dir, exist_ok=True)
                extra = {"dynType": params["dynType"]} if params.get("dynType") else None
                out_files = api.download_video(bvid, base_dir, task_id, qn=qn,
                                   folder_template=folder_tpl, file_template=file_tpl,
                                   max_duration=max_dur, num_threads=num_threads,
                                   target_page=page, extra_vars=extra,
                                   use_stage=use_cache, cache_root=cache_root,
                                   max_pages=max_pages)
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
                out_files = api.download_video(dynamic["bvid"], save_dir, task_id, qn=qn,
                                   folder_template=folder_tpl, file_template=file_tpl,
                                   max_duration=max_dur, num_threads=num_threads,
                                   extra_vars={"dynType": dyn_folder_type_from_dynamic(dynamic), "dynamicId": str(dynamic.get("id", ""))},
                                   target_page=page,
                                   use_stage=use_cache, cache_root=cache_root,
                                   max_pages=max_pages)
                # 动态历史：整视频按 dynamic id；单集按 id#P{n}
                dyn_hist_id = f"{dynamic.get('id')}#P{page}" if page else dynamic.get("id")
                vid_hist_id = f"{dynamic['bvid']}#P{page}" if page else dynamic["bvid"]
                db.add_to_history(data_dyid=dyn_hist_id, bvid=vid_hist_id,
                                title=dynamic.get("title", "")[:30],
                                up_uid=params.get("uid", ""), up_name=params.get("username", ""),
                                user=_owner)
            else:
                out_files = api.download_dynamic(dynamic, save_dir, task_id, qn=qn,
                                     folder_template=folder_tpl, file_template=file_tpl,
                                     uid=str(params.get("uid", "")), up_name=params.get("username", ""),
                                     use_stage=use_cache, cache_root=cache_root)
                db.add_to_history(data_dyid=dynamic.get("id"), bvid="0",
                                title=dynamic.get("title", dynamic.get("text", "")[:30]),
                                up_uid=params.get("uid", ""), up_name=params.get("username", ""),
                                user=_owner)
        # 下载成功：唤醒网盘同步（异步扫描上传，不阻塞下载线程）
        _kick_sync(out_files)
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
                                      "BILI -352", "HTTP 412", "BILI -509", "BILI -799",
                                      # 风控验证页（200+HTML）：与 412 同类，属临时性拦截，退避重试有效
                                      "BLOCKED_HTML"})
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
                error_code=code, error_detail=_safe_error_detail(e),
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
                    # 这条路不走 _run_download，没有它的 finally 兜底，
                    # 不在这里清就会让 task_id 永久留在 _cancel_tasks 里：
                    # 集合只增不减，重启前一直泄漏（服务器长时间运行会缓慢堆积）。
                    clear_cancel(task_id)
                    return
                with tasks_lock:
                    _cur = download_tasks.get(task_id, {})
                if _cur.get("status") not in ("retrying", "queued"):
                    return  # 状态已被外部改动（取消/删除/手动重试）
                clear_cancel(task_id)
                update_task(task_id, "queued", 0,
                            f"正在重试 ({retry_count}/{MAX_AUTO_RETRIES})...")
                try:
                    _run_download_limited(get_concurrency_semaphore(),
                                               task_id, kind, params)
                except Exception:
                    pass  # 已由 _run_download 自身处理
            _t = threading.Timer(delay, _retry)
            _t.daemon = True   # 不拖住进程退出
            _t.start()
            return
        # 不可恢复或重试耗尽 → 标记为 error
        detail = _safe_error_detail(e)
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

class Handler(BaseHTTPRequestHandler):

    # HTTP/1.1 启用连接复用（keep-alive）。
    # BaseHTTPRequestHandler 默认 HTTP/1.0 = 每个请求新建并关闭一条 TCP，
    # 实测单请求 3ms 里有 2ms 是握手/拆除开销；改 1.1 后同一连接复用。
    # 前提是每个响应都带正确的 Content-Length —— 本文件所有响应都满足。
    protocol_version = "HTTP/1.1"

    # 关掉 Nagle 算法。HTTP/1.1 的 keep-alive 下，响应头/write 若被拆成多个小包，
    # 内核会把小包攒着等对端 ACK —— 实测直接引入 40ms 固定延迟（比 HTTP/1.0 慢十几倍）。
    # TCP_NODELAY 让小包立即发出。这个坑很隐蔽：协议版本改对了反而更慢，就是因为它。
    disable_nagle_algorithm = True

    # ---- 静态文件 ----

    def do_GET(self):
        """处理 GET 请求（网页访问 + API 查询）"""
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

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
        """单用户版：所有下载归属固定为 DEFAULT_USER。"""
        return DEFAULT_USER

    def _guard(self, path):
        """访问控制：非 /api/ 直接放行；/api/ 先过令牌门，再过 B站 SESSDATA 门。

        返回 False 表示已拒绝并已写出错误响应。
        """
        if not path.startswith("/api/"):
            return True
        if path in _TOKEN_EXEMPT:
            return True
        if _AUTH_ENABLED and not self._has_valid_token():
            self._json({"error": "unauthorized", "hint": "请先登录（账号口令见部署时设置的凭据）"}, 401)
            return False
        if path in _BILI_ROUTES and not self._bili_login_ready():
            # 搜索是唯一「入参本身可能非法」的路由。用户输一串乱码时，如果先报
            # 「请设置 Cookie」，他会去折腾 Cookie，实际该改的是搜索词。
            if path == "/api/search":
                q = (parse_qs(urlparse(self.path).query).get("query") or [""])[0]
                if q.strip() and not BilibiliAPI.parse_uid(q):
                    self._json({
                        "error": "无法解析 UID：请填 UP 主 UID（纯数字）或 space.bilibili.com/数字 的主页链接",
                        "code": "bad_uid",
                    }, 400)
                    return False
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
            cfg = load_config()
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
        # 浏览器会带 Sec-Fetch-Site；cross-site 的写请求一律拒绝，
        # 即使攻击页用 text/plain 简单请求绕过 CORS 预检也过不了这一关。
        # curl / 脚本不带该头，行为不变（本地 CLI 仍可正常调用）。
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return False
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
        # 3) cookie（兼容旧客户端；服务端不再下发令牌 cookie）
        if not tok:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == _COOKIE_TOKEN and v:
                    tok = v
                    break
        # 每次按当前账号密码重算期望值：改密后旧令牌立即失效。
        expected = _current_access_token()
        if not expected:
            return False
        try:
            return bool(tok) and hmac.compare_digest(tok, expected)
        except Exception:
            return False

    # ---- 辅助方法 ----

    def _serve_static(self, filename, content_type=None):
        """读取并返回 static 目录下的文件（支持 gzip + ETag 协商缓存）。

        性能要点：
        - gzip：app.js 约 230KB，压缩后约 60KB（降 74%），文本类资源必压。
        - ETag：按文件 mtime+size 生成，未改动时浏览器直接 304，不重传。
          取代原先的 no-store（那样每次刷新都要重下 230KB）。
        - 304 分支只有几十字节响应头，比重传整个文件快两个数量级。
        """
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
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
            ".webp": "image/webp",
        }
        ct = content_type or types.get(ext, "application/octet-stream")

        try:
            st = os.stat(filepath)
        except OSError:
            self.send_error(404)
            return
        # ETag 用 mtime+size：文件一改（哪怕是同大小改内容，mtime 也会变）就换值
        etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)

        # 协商缓存：客户端带了相同 ETag 就直接 304，不读文件、不压缩、不传 body
        inm = self.headers.get("If-None-Match")
        if inm and etag in inm:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return

        with open(filepath, "rb") as f:
            content = f.read()

        # 只压缩文本类资源；图片/字体本身已压缩，再 gzip 反而变大变慢
        _compressible = ct.startswith("text/") or ct in (
            "application/javascript", "application/json",
            "application/xml", "image/svg+xml")
        accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = _compressible and "gzip" in accept_enc and len(content) > 1024

        body = content
        encoding = None
        if use_gzip:
            # 先查缓存：同 ETag 的 gzip 结果直接复用，省掉重复压缩的 10ms
            cached = None
            try:
                with _STATIC_GZ_CACHE_LOCK:
                    hit = _STATIC_GZ_CACHE.get(filepath)
                if hit and hit[0] == etag:
                    cached = hit[2]
            except Exception:
                cached = None
            if cached is not None:
                body, encoding = cached, "gzip"
            else:
                try:
                    gz = gzip.compress(content, compresslevel=6)  # 6=速度/压缩比平衡点
                    if len(gz) < len(content):
                        body, encoding = gz, "gzip"
                        try:
                            with _STATIC_GZ_CACHE_LOCK:
                                if len(_STATIC_GZ_CACHE) >= _STATIC_GZ_CACHE_MAX:
                                    _STATIC_GZ_CACHE.clear()
                                _STATIC_GZ_CACHE[filepath] = (etag, content, gz)
                        except Exception:
                            pass
                except Exception:
                    body, encoding = content, None

        self.send_response(200)
        self.send_header("Content-Type", f"{ct}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        # no-cache = 每次用前先协商（发 If-None-Match），命中就 304，未命中才重传。
        # 比 no-store 快得多，又不会像 max-age 那样改动后还用旧文件。
        self.send_header("Cache-Control", "no-cache")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(body)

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
            cookie = load_config().get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        uid = api.parse_uid(query)
        if not uid:
            # 不是 UID / 主页链接 → 当作「UP 主昵称」去搜索，返回候选列表让用户挑一个。
            # 以前这里直接 400 报「无法解析UID」，把按名字找人的需求完全挡在门外。
            # 空关键词不走到这里（前端已拦），这里再兜一层，避免把空串发给 B站。
            kw = str(query or "").strip()
            if not kw:
                self._json({"error": "请输入 UP 主 UID、主页链接或昵称", "code": "bad_query"}, 400)
                return
            try:
                # 只取 5 个候选：够用户辨认了，再多就是把一整屏无关同名号推给人看。
                candidates = api.search_users(kw, limit=5)
            except Exception as e:
                _log_internal_error("GET", "/api/search", e)
                candidates = []
            if not candidates:
                self._json({
                    "error": "没有找到匹配的 UP 主，请换个关键词，或直接填 UID / 主页链接",
                    "code": "no_user_found",
                    "keyword": kw,
                }, 404)
                return
            # 明确标记「这是候选列表，不是某个 UP 主的详情」，前端据此渲染选择列表
            self._json({"mode": "user_candidates", "keyword": kw, "candidates": candidates})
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
            errors.append("用户信息获取失败（详情见服务端日志）")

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
                    errors.append("视频降级到动态流失败（详情见服务端日志）")
        except Exception as e:
            errors.append("视频列表获取失败（详情见服务端日志）")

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
            errors.append("动态获取失败（详情见服务端日志）")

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
        _user = DEFAULT_USER
        _vids = [v.get("bvid", "") for v in videos if v.get("bvid")]
        _dids = [str(d.get("id", "")) for d in dynamics]
        _dbvids = [str(d.get("bvid", "")) for d in dynamics if d.get("bvid")]
        # is_downloaded_many 返回 (hit_dyids, hit_bvids)，顺序不能反：写反了
        # 拿到的 hit_v 恒为空集合，首屏视频的「已下载」永远标不出来（会重复下载）。
        # 视频列表和动态视频的 bvid 同属一列，合并成一次查询即可，少开一次连接。
        hit_d, hit_b = db.is_downloaded_many(
            dyids=_dids, bvids=_vids + _dbvids, user=_user
        )
        for v in videos:
            v["downloaded"] = v.get("bvid", "") in hit_b
        for d in dynamics:
            d["downloaded"] = (str(d.get("id", "")) in hit_d) or \
                              (str(d.get("bvid", "")) in hit_b if d.get("bvid") else False)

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
        # 直播状态：作为用户卡下方的补充信息返回。
        # 独立容错 —— 直播接口挂了不该影响主搜索流程，所以放在 try 里，
        # 失败就是 live=None（前端不渲染直播卡）。
        try:
            result["live"] = api.get_live_status(uid)
        except Exception:
            result["live"] = None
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
            cookie = load_config().get("sessdata", "")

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
            _user = DEFAULT_USER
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
            _log_internal_error("GET", "/api/video_page_counts", e)
            self._json({"error": "获取分P信息失败，详情见服务端日志"})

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
            cookie = load_config().get("sessdata", "")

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
            _log_internal_error("GET", "/api/dynamics", e)
            self._json({"error": "动态加载失败，详情见服务端日志"})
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
        _user = DEFAULT_USER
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
            cookie = load_config().get("sessdata", "")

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
            "user": DEFAULT_USER,                                # 下载归属用户（历史写入与去重都按它）
        }
        task_id = submit_download("video", params)
        self._json({"task_id": task_id})

    def _api_video_pages(self, params):
        """返回某视频的分P列表（前端展示集数 / 逐集下载用）。GET /api/video_pages?bvid=xxx"""
        bvid = (params.get("bvid") or [""])[0]
        if not bvid:
            self._json({"error": "缺少BV号"}, 400)
            return
        cookie = load_config().get("sessdata", "")
        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            data = api.get_video_pages(bvid)
            self._json(data)
        except Exception as e:
            code, reason = _classify_error(e)
            self._json({"error": f"{reason}（{code}）"})

    def _api_video_infos(self, params):
        """批量按 BV 号取视频信息（供「输入 BV 号直接出视频卡」使用）。
        GET /api/video_infos?bvids=BV1xx,BV2yy

        返回 {infos: [...], missing: [...], total: n}。
        逐条容错：无效/已删除的 BV 只进 missing，不影响其它条目。
        """
        raw = (params.get("bvids") or [""])[0]
        # 复用后端的提取逻辑：前端传什么形式都行（逗号、空格、链接）
        bvids = BilibiliAPI.extract_bvids(raw)
        if not bvids:
            self._json({"infos": [], "missing": [], "total": 0,
                        "error": "没有识别到有效的 BV 号"}, 400)
            return
        cfg = load_config()
        cookie = cfg.get("sessdata", "")
        api = BilibiliAPI(cookie, proxy=cfg.get("proxy", "")) if cookie \
            else BilibiliAPI(proxy=cfg.get("proxy", ""))
        try:
            infos, missing = api.get_video_infos_batch(bvids)
        except Exception as e:
            _log_internal_error("GET", "/api/video_infos", e)
            self._json({"infos": [], "missing": bvids, "total": 0,
                        "error": "获取视频信息失败，详情见服务端日志"})
            return
        # 补上是否已下载，前端卡片直接显示「已下载」状态
        _user = DEFAULT_USER
        try:
            hit_d, hit_b = db.is_downloaded_many(
                dyids=[], bvids=[i["bvid"] for i in infos], user=_user)
        except Exception:
            hit_b = set()
        for i in infos:
            i["downloaded"] = i["bvid"] in hit_b
        self._json({"infos": infos, "missing": missing, "total": len(infos)})

    def _api_video_page_counts(self, params):
        """批量返回多个视频的分P信息（判断哪些是多P，决定是否显示「分P」按钮）。
        GET /api/video_page_counts?bvids=BV1,BV2,BV3
        返回 {"bvids": {bvid: {bvid,title,count,pages}}}，请求里没有/全部失败时 bvids 为空。"""
        raw = (params.get("bvids") or [""])[0]
        bvids = [b.strip() for b in raw.split(",") if b.strip()]
        if not bvids:
            self._json({"bvids": {}})
            return
        cookie = load_config().get("sessdata", "")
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
            cookie = load_config().get("sessdata", "")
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
            "user": DEFAULT_USER,                                # 下载归属用户（历史写入与去重都按它）
        }
        task_id = submit_download("dynamic", params)
        self._json({"task_id": task_id})

    def _api_status(self, params=None):
        """查询下载任务状态（前端轮询这个接口获取进度）。

        两种模式：
          1) 无 since 参数 → 全量下发 {"tasks": {...}}（兼容老调用方 & 首次拉取）
          2) 带 since=<JSON> → 增量下发 {"changed", "removed", "versions"}

        增量是性能关键：150 个任务全量约 61KB/轮，1.5 秒一轮就是 143MB/小时；
        而实际通常只有 1~2 个任务在变。客户端传上次的 {"task_id": _v}，
        服务端只回版本号变大的任务，每轮降到几百字节。

        走 snapshot_tasks*()：只下发公开字段，params（含 SESSDATA 与整包动态
        JSON）不会出现在响应里。前端本来也不用 params，重试在服务端用完整字典。
        """
        _autoclean_tasks()

        since_raw = None
        try:
            if isinstance(params, dict):
                v = params.get("since")
                if v:
                    since_raw = v[0] if isinstance(v, (list, tuple)) else v
        except Exception:
            since_raw = None

        if not since_raw:
            self._json({"tasks": snapshot_tasks()})
            return

        # 解析客户端版本表：格式 {"task_id": version, ...}
        try:
            since_versions = json.loads(since_raw) if isinstance(since_raw, str) else since_raw
            if not isinstance(since_versions, dict):
                since_versions = {}
        except Exception:
            # 解析失败就退回全量，不能让一次坏的游标把面板卡死
            self._json({"tasks": snapshot_tasks()})
            return

        changed, removed, versions = snapshot_tasks_incremental(since_versions)
        self._json({"changed": changed, "removed": removed, "versions": versions})
    def _api_cancel_task(self, data):
        """取消一条进行中/排队的下载任务。"""
        task_id = data.get("task_id", "")
        t = get_task(task_id)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        status = t.get("status")
        progress = t.get("progress", 0)
        if status in ("done", "error", "cancelled"):
            self._json({"ok": False, "error": "任务已结束，无法取消"})
            return
        # 录播任务：走 LIVEREC.stop 停止录制（task_id 格式 live-<mid>）
        if t.get("type") == "live":
            mid = str(task_id).removeprefix("live-")
            if LIVEREC is not None and mid:
                r = LIVEREC.stop(mid)
                self._json({"ok": r.get("ok", False),
                            "error": r.get("error", "") if not r.get("ok") else ""})
                return
            self._json({"ok": False, "error": "录制器未初始化"})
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
        t = get_task(task_id)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        params = t.get("params")
        dup_key = self._task_bvid(t) if params else ""
        # 去重：若已有同 bvid/动态 id 的进行中任务，跳过重复提交，避免列表出现重复任务
        if dup_key:
            for tid, ot in snapshot_tasks(public=False).items():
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
        new_id = submit_download(kind, params)
        self._json({"ok": True, "task_id": new_id})

    def _api_clear_tasks(self, data):
        """清理任务列表：清掉所有「已结束」的任务（done/error/cancelled 及其它终态）。

        唯一保留的是真正还在跑的：queued/downloading/merging/cancelling/retrying。
        以前只清 done，失败和取消的会一直堆在面板里，得逐条手动处理才干净。
        注意：未结束的任务永远不会被清掉——否则线程还在跑却再也取消不了、
        进度也永远看不到。
        """
        removed = 0
        with tasks_lock:
            _owner = DEFAULT_USER
            for tid in list(download_tasks.keys()):
                t = download_tasks[tid]
                _task_owner = (t.get("params") or {}).get("user") or DEFAULT_USER
                if _task_owner != _owner:
                    continue
                # 活跃态一律保留；其余（done/error/cancelled/未知终态）全部清掉
                if t.get("status") not in TASK_ACTIVE_STATUS:
                    download_tasks.pop(tid, None)
                    clear_cancel(tid)   # 同步清取消标记，防 _cancel_tasks 堆积
                    removed += 1
            active = sum(1 for t in download_tasks.values()
                         if ((t.get("params") or {}).get("user") or DEFAULT_USER) == _owner
                         and t.get("status") in TASK_ACTIVE_STATUS)
        self._json({"ok": True, "removed": removed, "active_kept": active})

    def _api_history(self, params=None):
        """下载历史。带 page/page_size 时返回分页对象，否则保持旧的「裸数组」。

        为什么两种形态：老调用方（包括第三方脚本）拿到的直接是 list，直接换结构
        会让它们全崩；但历史涨到 4000+ 条时一次回 700KB，页面每加载一次就全量
        拉一遍。所以新增分页参数，不传时行为保持不变。
        """
        params = params or {}
        def _first(key):
            v = params.get(key)
            if isinstance(v, (list, tuple)):
                return v[0] if v else ""
            return v if v is not None else ""

        page_raw = _first("page")
        size_raw = _first("page_size") or _first("limit")
        uid = _first("uid")
        keyword = str(_first("keyword") or "").strip()[:100]
        if not page_raw and not size_raw:
            # 旧行为：全量数组
            self._json(db.load_history(DEFAULT_USER, uid=uid or None, keyword=keyword or None))
            return
        try:
            page = max(1, int(page_raw or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            size = max(1, min(200, int(size_raw or 50)))
        except (TypeError, ValueError):
            size = 50
        total = db.count_history(DEFAULT_USER, uid=uid or None, keyword=keyword or None)
        items = db.load_history(DEFAULT_USER, limit=size, offset=(page - 1) * size,
                                uid=uid or None, order="desc", keyword=keyword or None)
        self._json({"items": items, "total": total, "page": page,
                    "page_size": size, "pages": (total + size - 1) // size})

    def _api_history_keys(self, params=None):
        """只回 {data-dyid, bvid}，供首屏标记「已下载」。

        页面初始化只需要判断哪些卡片已下过，却为此拉整份历史（标题/UP名全带上）。
        实测 4037 条时前者约 150KB、后者 700KB。

        支持 ?after_id=N 增量拉取：返回 {items, next_id, count}。
        5638 行全量要 18ms + 约 300KB；增量常态返回 0 行，约 0.1ms。
        """
        after_id = None
        try:
            if isinstance(params, dict):
                _v = params.get("after_id")
                if _v:
                    after_id = _v[0] if isinstance(_v, (list, tuple)) else _v
        except Exception:
            after_id = None
        self._json(db.history_keys(DEFAULT_USER, after_id=after_id))

    def _api_clear_history(self, data=None):
        data = data or {}
        uid = str(data.get("uid") or "").strip()
        db.clear_history(uid, DEFAULT_USER)
        self._json({"ok": True, "uid": uid or None})

    def _api_history_remove(self, data):
        dyid = db._norm_val(data.get("dyid") or data.get("id"))
        bvid = db._norm_val(data.get("bvid"))
        if not dyid and not bvid:
            self._json({"error": "missing dyid/bvid"}, 400)
            return
        db.remove_history(dyid, bvid, DEFAULT_USER)
        self._json({"ok": True})

    # ==================== 直播录制 ====================
    def _live_guard(self):
        """统一的前置检查：录制器未初始化则回 503。"""
        if LIVEREC is None:
            self._json({"ok": False, "error": "直播录制模块未初始化"}, 503)
            return False
        return True

    def _api_live_status(self, _payload=None):
        """录制会话状态 + 当前配置 + 画质档位（前端轮询这个接口）。"""
        if not self._live_guard():
            return
        self._json(LIVEREC.status())

    def _api_live_log(self, params):
        """录制实时日志（增量轮询，after 之后的新行）。"""
        if not self._live_guard():
            return
        try:
            after = int((params.get("after") or ["0"])[0])
        except (TypeError, ValueError):
            after = 0
        self._json(LIVEREC.log_after(after))

    def _api_live_start(self, data):
        """手动开始录制。data: {mid, uname}"""
        if not self._live_guard():
            return
        data = data or {}
        mid = str(data.get("mid") or "").strip()
        uname = str(data.get("uname") or "").strip()
        if not mid.isdigit():
            self._json({"ok": False, "error": "缺少有效的 UP 主 UID"}, 400)
            return
        self._json(LIVEREC.start(mid, uname))

    def _api_live_stop(self, data):
        """停止录制。data: {mid}"""
        if not self._live_guard():
            return
        mid = str((data or {}).get("mid") or "").strip()
        if not mid:
            self._json({"ok": False, "error": "缺少 mid"}, 400)
            return
        self._json(LIVEREC.stop(mid))

    def _api_live_config(self, data):
        """保存直播录制配置。只接受 live_* 键，值由 normalize_config 收敛。"""
        if not self._live_guard():
            return
        data = dict(data or {})
        patch = {k: v for k, v in data.items()
                 if k in liverecord.DEFAULT_CONFIG}
        if not patch:
            self._json({"ok": False, "error": "没有可保存的直播设置项"}, 400)
            return
        def _apply(cfg):
            cfg = dict(cfg or {})
            cfg.update(patch)
            # 收敛后再回写，保证库内始终是合法值
            norm = liverecord.normalize_config(cfg)
            cfg.update(norm)
            return cfg
        ok, cfg = db.update_config(_apply)
        if not ok:
            self._json({"ok": False, "error": "写入数据库失败"}, 500)
            return
        _bump_config_version()
        self._json({"ok": True, "config": liverecord.normalize_config(cfg)})

    def _api_sync_reset_failed(self, _payload=None):
        if SYNC is None:
            self._json({"error": "同步模块未启用"}, 404)
            return
        self._json(SYNC.reset_failed())

    def _api_sync_reset_auth(self, _payload=None):
        """取消百度网盘授权（删除本地凭据）。

        前端需二次确认：删除后必须重新走一遍 OAuth 授权才能继续同步。
        """
        if SYNC is None:
            self._json({"error": "同步模块未启用"}, 404)
            return
        if not self._require_sync_admin():
            return
        self._json(SYNC.reset_auth())

    # 备份/导入设置的键分组：只备份「用户可迁移的配置」，不含服务行为键
    _BACKUP_CONFIG_KEYS = (
        "download_dir", "folder_template", "file_template", "qn",
        "max_duration", "download_threads", "max_concurrent", "max_pages",
        "speed_limit", "proxy", "download_types", "ffmpeg_timeout", "insecure_tls",
        "auto_uids", "auto_cutoff_date", "auto_schedule_enabled", "auto_interval",
        "auto_cooldown_minutes",
        "live_record_enabled", "live_qn", "live_segment_minutes",
        "live_reconnect_delay", "live_max_retry",
        "fav_ups", "sessdata", "wecom_webhook",
    )

    def _api_backup_export(self, params=None):
        """导出设置备份：下载设置 + 网盘同步设置 + B站登录态 + 下载记录。

        返回 JSON，前端下载成文件。下载记录可按 include_history 控制（可能很大）。
        SESSDATA 明文导出 —— 这是「用户自己的备份」，不是下发给前端页面的常规配置，
        请求已过登录鉴权；普通 /api/config 仍然永远不下发明文。
        """
        if not self._require_sync_admin():
            return
        cfg = load_config()
        opts = dict(params or {})
        include_history = str(opts.get("include_history") or "")[:1] in ("1", "t", "T")
        try:
            history_limit = max(0, min(100000, int(opts.get("history_limit") or 0)))
        except (TypeError, ValueError):
            history_limit = 0

        out = {
            "kind": "bili-downloader-backup",
            "version": 1,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

        # 1) 下载/自动/直播/常用UP 等设置
        app_cfg = {}
        for k in self._BACKUP_CONFIG_KEYS:
            if k in cfg:
                app_cfg[k] = cfg.get(k)
        out["app_config"] = app_cfg

        # 2) 网盘同步设置
        sync_cfg = {}
        try:
            if SYNC is not None:
                sync_cfg = dict(SYNC._load() or {})
        except Exception as e:
            out["sync_error"] = str(e)[:120]
        out["sync_config"] = sync_cfg

        # 3) 百度网盘凭据（应用凭据 + token）——可选，便于整机迁移
        # 路径一律通过 SYNC.credential_path() 解析，避免这里和 cloudsync 各写一份
        # 路径常量（早期凭据在程序目录，现在统一放 data/，硬编码会漏掉老部署）。
        try:
            for fn, key in ((".baidu_app.json", "baidu_app"),
                            (".blblbdy_token.json", "baidu_token")):
                p = SYNC.credential_path(fn) if SYNC is not None else None
                if p and os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        out[key] = json.load(f)
        except Exception as e:
            out["credential_error"] = str(e)[:120]

        # 4) 下载记录（可选）
        if include_history:
            rows = []
            try:
                with db._db_lock:
                    conn = db._connect()
                    try:
                        sql = ("SELECT data_dyid,bvid,title,up_uid,up_name,time "
                               "FROM downloads ORDER BY id")
                        if history_limit:
                            sql += " LIMIT ?"
                            cur = conn.execute(sql, (history_limit,))
                        else:
                            cur = conn.execute(sql)
                        for r in cur:
                            rows.append({"data_dyid": r[0], "bvid": r[1], "title": r[2],
                                         "up_uid": r[3], "up_name": r[4], "time": r[5]})
                    finally:
                        conn.close()
            except Exception as e:
                out["history_error"] = str(e)[:120]
            out["history"] = rows
            out["history_count"] = len(rows)

        self._json(out)

    def _api_backup_import(self, data):
        """导入设置备份。只接受 kind=bili-downloader-backup 的文件。

        可选项（默认全开）：apply_app / apply_sync / apply_credentials / apply_history。
        导入是「合并 + 覆盖」，不会删除现有记录；下载记录按 (bvid|dyid) 去重插入。
        """
        if not self._require_sync_admin():
            return
        data = dict(data or {})
        payload = data.get("backup")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                self._json({"ok": False, "error": "备份内容不是合法 JSON"}, 400)
                return
        if not isinstance(payload, dict):
            self._json({"ok": False, "error": "备份内容格式不对"}, 400)
            return
        if payload.get("kind") != "bili-downloader-backup":
            self._json({"ok": False, "error": "不是本应用的备份文件（kind 不符）"}, 400)
            return

        applied, skipped = [], []
        want_app = data.get("apply_app", True)
        want_sync = data.get("apply_sync", True)
        want_cred = data.get("apply_credentials", True)
        want_hist = data.get("apply_history", True)

        # 1) 应用设置：只写白名单键，避免备份文件塞入 host/insecure_tls 之外的怪键
        if want_app and isinstance(payload.get("app_config"), dict):
            incoming = {k: v for k, v in payload["app_config"].items()
                        if k in _CONFIG_WRITABLE_KEYS}
            if incoming:
                ok, _cfg = db.update_config(lambda c: dict(c, **incoming))
                if ok:
                    _bump_config_version()
                    applied.append(f"设置 {len(incoming)} 项")
                else:
                    skipped.append("设置写入失败")
            dropped = set(payload["app_config"]) - set(incoming)
            if dropped:
                skipped.append(f"忽略非白名单键 {len(dropped)} 个")

        # 2) 网盘同步设置
        if want_sync and isinstance(payload.get("sync_config"), dict) and SYNC is not None:
            try:
                r = SYNC.update_config(payload["sync_config"])
                if r.get("ok"):
                    applied.append("网盘同步设置")
                else:
                    skipped.append("网盘同步设置失败")
            except Exception as e:
                skipped.append(f"网盘同步设置异常:{str(e)[:80]}")

        # 3) 百度网盘凭据
        if want_cred and (payload.get("baidu_app") or payload.get("baidu_token")):
            for key, fn in (("baidu_app", ".baidu_app.json"),
                            ("baidu_token", ".blblbdy_token.json")):
                blob = payload.get(key)
                if not isinstance(blob, dict):
                    continue
                try:
                    # 导入一律写到 data/（新位置），不覆盖程序目录里的老文件
                    if SYNC is not None:
                        d = SYNC.credential_dir()
                        p = os.path.join(d, fn)
                    else:
                        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), fn)
                    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump(blob, f, ensure_ascii=False, indent=1)
                    os.chmod(p, 0o600)
                    applied.append(f"凭据 {key}")
                except Exception as e:
                    skipped.append(f"凭据 {key} 写入失败:{str(e)[:80]}")

        # 4) 下载记录：去重插入
        if want_hist and isinstance(payload.get("history"), list):
            added, dup = 0, 0
            try:
                for item in payload["history"]:
                    if not isinstance(item, dict):
                        continue
                    ok = db.add_to_history(
                        data_dyid=str(item.get("data_dyid") or "0"),
                        bvid=str(item.get("bvid") or "0"),
                        title=str(item.get("title") or ""),
                        up_uid=str(item.get("up_uid") or ""),
                        up_name=str(item.get("up_name") or ""),
                    )
                    if ok:
                        added += 1
                    else:
                        dup += 1
                applied.append(f"下载记录 +{added}（跳过重复 {dup}）")
            except Exception as e:
                skipped.append(f"下载记录导入失败:{str(e)[:80]}")

        self._json({"ok": True, "applied": applied, "skipped": skipped,
                    "history_total": db.count_history("default")})

    def _api_get_config(self, params):
        """返回配置。**SESSDATA 与访问令牌永远不出现明文**，只给 has_sessdata / 掩码。

        前端已改为「cookie 留空 → 后端从 config 兜底」，所以不再需要明文同步；
        这同时堵住了 README 里承诺过、代码却一直没做到的泄漏点。

        结果做内存缓存：读一次配置要开 SQLite 连接 + 读 30 行 + 逐行 json.loads
        （实测 0.62ms）。前端每次打开设置类弹窗都会调这个接口，而配置绝大多数
        时间不变。用版本号失效：任何写配置的路径都会调 _bump_config_version()。
        """
        with _CONFIG_CACHE_LOCK:
            _ver = _CONFIG_VER[0]
            cached = _CONFIG_CACHE["data"]
            if cached is not None and _CONFIG_CACHE["ver"] == _ver:
                self._json(cached)
                return
            cached_ver = _ver

        config = load_config()
        cfg_out = dict(config)
        raw = cfg_out.pop("sessdata", "") or ""
        cfg_out.pop("access_token", None)
        # 登录凭据绝不下发（P0）：固定盐派生令牌可被算出，等于把登录门送给任何
        # 能读 /api/config 的人；前端也不需要这两个键。
        cfg_out.pop("login_password", None)
        cfg_out.pop("login_user", None)
        cfg_out["sessdata"] = ""
        cfg_out["has_sessdata"] = bool(raw)
        cfg_out["sessdata_masked"] = _mask_secret(raw)
        # `host` 曾经是「库内 0.0.0.0、实际却监听 127.0.0.1」的误导源：真正生效的是
        # 环境变量 BIND_HOST（见 main()），而 host 又不在可写键里，界面上怎么改都不生效。
        # 这里下发**实际生效值**，另给两个字段说明来源与是否可写，避免再被误读。
        cfg_out["host"] = _EFFECTIVE_HOST or cfg_out.get("host") or "127.0.0.1"
        cfg_out["host_effective"] = cfg_out["host"]
        cfg_out["host_writable"] = False
        cfg_out["host_source"] = ("env:BIND_HOST" if _EFFECTIVE_HOST_FROM_ENV
                                  else "config:host")
        # 回填缓存：用读之前记下的版本号，若期间有写入则这份缓存自然会失效
        try:
            with _CONFIG_CACHE_LOCK:
                _CONFIG_CACHE["data"] = cfg_out
                _CONFIG_CACHE["ver"] = cached_ver
        except Exception:
            pass
        self._json(cfg_out)

    def _api_save_config(self, data):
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
        # 下载目录必须过边界校验：空串=默认目录；非空必须落在允许的根目录之内。
        # 以前这里只判断「键在不在白名单」，值可以是任意路径（实测可直接写成
        # /etc/nginx），等于给登录者一个任意目录写入能力。
        if "download_dir" in data:
            ok_dir, dir_msg = validate_download_dir(data.get("download_dir"))
            if not ok_dir:
                self._json({"error": dir_msg, "field": "download_dir"}, 400)
                return
            data["download_dir"] = dir_msg
        # ffmpeg 超时：非数字/越界一律拒掉，而不是静默钳到默认值——
        # 用户填错时应当立刻看到错误，否则会以为设置生效了。
        if "ffmpeg_timeout" in data:
            try:
                _ff = int(data.get("ffmpeg_timeout"))
            except (TypeError, ValueError):
                self._json({"error": "ffmpeg 超时必须是整数秒", "field": "ffmpeg_timeout"}, 400)
                return
            if _ff < 60 or _ff > 7200:
                self._json({"error": "ffmpeg 超时需在 60~7200 秒之间", "field": "ffmpeg_timeout"}, 400)
                return
            data["ffmpeg_timeout"] = _ff
        # TLS 校验开关做布尔归一：前端/脚本可能传 "false"/"0"/"off"，
        # 而 bool("false") 是 True —— 不收敛就会把「关闭校验」当成「开启校验」的反面。
        if "insecure_tls" in data:
            _it = data.get("insecure_tls")
            if isinstance(_it, str):
                _it = _it.strip().lower() in ("1", "true", "yes", "on")
            else:
                _it = bool(_it)
            data["insecure_tls"] = _it
        # 读-改-写放在 db 的同一把文件锁内（P1-4）：并发保存不再互相覆盖
        def _apply(cfg):
            cfg.update(data)
            return cfg
        _, config = db.update_config(_apply)
        _bump_config_version()
        # 若涉及 TLS 校验开关，立即同步到运行中的 API 客户端
        if "insecure_tls" in data:
            bilibili.VERIFY_SSL = not config.get("insecure_tls", False)
        # 如果保存的配置涉及定时检查，重建调度器
        if "auto_interval" in data or "auto_schedule_enabled" in data:
            stop_auto_scheduler()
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
            wait = max(1, int(5 - (now - _last_auto_check_ts) + 0.5))
            self.send_response(429)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Retry-After", str(wait))
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": "检查过于频繁，请 %d 秒后再试" % wait,
                                         "retry_after": wait}, ensure_ascii=False).encode("utf-8"))
            return
        _last_auto_check_ts = now
        threading.Thread(target=lambda: _do_auto_check(label="手动检查"), daemon=True).start()
        self._json({"ok": True})

    def _api_auto_status(self, data):
        """查询监控UP主的最新内容状态。

        复用动态缓冲(_ensure_dyn_buffer / _DYN_STATE，TTL 5 分钟)，与手动检查/动态页共享，
        前端每切到监控页不会狂打接口（同一 UP 5 分钟内只打一次真实请求）。
        """
        _cfg = load_config()
        uids_data = _sanitize_auto_uids(data.get("uids") or _cfg.get("auto_uids") or [])
        cookie = _cfg.get("sessdata", "")
        types = _cfg.get("download_types") if "download_types" in _cfg else list(DEFAULT_DOWNLOAD_TYPES)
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
                    user=DEFAULT_USER,
                )
                new = []
                for d in (items or []):
                    # 与手动检查同一份类型映射，保证「胶囊未下载数」和「检查日志」口径一致
                    label = _auto_content_label(d)
                    if label not in types:
                        continue
                    if str(d.get("id", "")) in hit_d or (d.get("bvid") and str(d.get("bvid")) in hit_b):
                        continue
                    new.append(d)
                result[uid] = {"has_new": len(new) > 0, "count": len(new)}
            except Exception as e:
                _log_internal_error("POST", "/api/auto/status", e)
                result[uid] = {"has_new": False, "count": 0, "error": "检查失败，详情见服务端日志"}
        self._json(result)

    def _api_auto_log(self, params):
        """返回 after 之后的新日志，供前端实时轮询展示自动化下载进度"""
        try:
            after = int(params.get("after", ["0"])[0])
        except Exception:
            after = 0
        with _auto_log_lock:
            logs = [x for x in _auto_log if x["id"] > after]
            last_id = _auto_log[-1]["id"] if _auto_log else 0
        running = _auto_busy
        self._json({"logs": logs, "last_id": last_id, "running": running})

    def _api_logs_download(self, _payload=None):
        """下载日志文件（最多 8MB，避免大日志拖垮服务）"""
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
    # 系统状态 / 令牌门禁探测端点
    # ========================================================
    def _api_health(self, _payload=None):
        """容器健康探针：匿名可访问、不碰任何用户数据，只报存活。"""
        self._json({"ok": True})

    def _api_me(self, _payload=None):
        """前端据此决定是否弹登录框（账号+密码）。

        needs_login 必须回答「这次请求本身是否已通过鉴权」，而不是「服务端有没有开
        鉴权」。早前返回的是 _AUTH_ENABLED（开鉴权恒为 True），导致登录成功后刷新
        页面又被弹一次登录框——因为 /api/me 在免令牌白名单里，_guard 不会替它校验，
        这里必须自己算。authenticated 是它的正向表述，供前端区分「未启用鉴权」和
        「已登录」两种都无需弹窗的情形。
        """
        enabled = bool(_AUTH_ENABLED)
        authed = (not enabled) or self._has_valid_token()
        self._json({
            "ok": True,
            "auth_enabled": enabled,
            "authenticated": authed,
            "needs_login": enabled and not authed,
        })

    def _client_ip(self):
        """真实来访 IP：优先取反代下发的 X-Real-IP / X-Forwarded-For。

        为什么必须这么做：反代部署是 nginx → 127.0.0.1:8000，`client_address`
        恒为 127.0.0.1，于是节流桶变成**全站共享**——任意访客连打 5 次错密码，
        就能把管理员一起锁在门外（实测：同一秒内正确密码也返回 429）。
        nginx 侧已经下发了 X-Real-IP / X-Forwarded-For，这里直接用。

        安全边界：只有**来自回环**的请求才信任这些头。否则攻击者直连时随手伪造
        X-Forwarded-For 就能换桶绕过限速（头是客户端可任意设置的）。
        取 XFF 最右一段：它是最近一跳反代写入的值，左侧全是客户端可伪造的。
        """
        peer = self.client_address[0] if getattr(self, "client_address", None) else "?"
        if not _is_loopback_host(peer):
            return peer
        real = (self.headers.get("X-Real-IP") or "").strip()
        if real:
            return real
        xff = (self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            last = xff.split(",")[-1].strip()
            if last:
                return last
        return peer

    def _prune_login_fails(self, now):
        """清掉已经解禁的失败记录，防止失败表无界增长（调用方需持锁）。"""
        if len(_LOGIN_FAILS) <= _LOGIN_FAILS_MAX:
            return
        for k in [k for k, v in _LOGIN_FAILS.items() if now >= v[1]]:
            _LOGIN_FAILS.pop(k, None)
        # 仍然超额说明正在被大面积爆破，直接清空最旧的一批，保表有界
        if len(_LOGIN_FAILS) > _LOGIN_FAILS_MAX:
            for k in list(_LOGIN_FAILS)[: len(_LOGIN_FAILS) - _LOGIN_FAILS_MAX]:
                _LOGIN_FAILS.pop(k, None)

    def _check_login_throttle(self):
        """返回 (是否允许, 还需等待秒数)。成功登录后清除本机失败计数。"""
        ip = self._client_ip()
        now = time.time()
        with _LOGIN_FAIL_LOCK:
            rec = _LOGIN_FAILS.get(ip)
            if rec and now < rec[1]:
                return False, int(rec[1] - now) + 1
        return True, 0

    def _login_result(self, ok):
        ip = self._client_ip()
        now = time.time()
        with _LOGIN_FAIL_LOCK:
            if ok:
                _LOGIN_FAILS.pop(ip, None)
                return
            rec = _LOGIN_FAILS.get(ip) or [0, 0.0]
            rec[0] += 1
            if rec[0] >= _LOGIN_MAX_FAILS:
                rec[1] = now + min(_LOGIN_BACKOFF * (2 ** min(rec[0] - _LOGIN_MAX_FAILS, 5)), 960)
            _LOGIN_FAILS[ip] = rec
            self._prune_login_fails(now)

    def _api_login(self, data):
        """单用户登录：校验配置中的固定账号/密码，成功返回令牌。"""
        allowed, wait = self._check_login_throttle()
        if not allowed:
            self._json({"error": "尝试次数过多，请 %d 秒后重试" % wait}, 429)
            return
        # 空凭据一律拒绝：否则清空即等于不设防（详见 _credentials_problem）
        problem = _credentials_problem()
        if problem:
            _logger.error("[安全] %s —— 请通过『设置』重设账号密码，或直接改库", problem)
            self._json({"error": problem}, 503)
            return
        data = data or {}
        u = str(data.get("username") or "")
        p = str(data.get("password") or "")
        eu, ep = _login_credentials()
        # 用户名仍用恒时比较；口令走 _verify_password（兼容旧明文 + 新哈希）。
        if hmac.compare_digest(u.encode("utf-8"), eu.encode("utf-8")) and \
                _verify_password(p, ep):
            # 旧库还存着明文时，借这次成功登录顺手升级成哈希（幂等、不影响本次登录）。
            if not _is_password_hash(ep):
                try:
                    _migrate_password_to_hash()
                    eu, ep = _login_credentials()
                except Exception:
                    pass
            self._login_result(True)
            self._json({"ok": True, "token": _derive_login_token(eu, ep)})
        else:
            self._login_result(False)
            self._json({"error": "账号或密码错误"}, 401)

    def _api_logout(self, _data=None):
        """登出由前端清除本地令牌即可；这里只回一个确认。"""
        self._json({"ok": True})

    def _api_change_password(self, data):
        """保存账号密码：校验旧密码 → 写库 → 返回新令牌。

        写库后立刻返回新密码派生出的令牌，前端换掉 localStorage 里的旧值即可继续用；
        无需重启项目（令牌是按当前库内值现算的，不是启动时缓存的）。
        """
        allowed, wait = self._check_login_throttle()
        if not allowed:
            self._json({"error": "尝试次数过多，请 %d 秒后重试" % wait}, 429)
            return
        if not _AUTH_ENABLED:
            self._json({"error": "当前部署未启用登录（回环直连），无需改密码"}, 400)
            return
        data = data or {}
        old_p = str(data.get("old_password") or "")
        new_u = str(data.get("username") or "").strip()
        new_p = str(data.get("new_password") or "")
        cur_u, cur_p = _login_credentials()
        # 旧密码不对就走失败计数，避免借这个接口爆破密码。
        # 口令校验走 _verify_password：cur_p 可能是哈希也可能是旧明文。
        if not _verify_password(old_p, cur_p):
            self._login_result(False)
            self._json({"error": "原密码不正确"}, 401)
            return
        if not new_u:
            self._json({"error": "账号不能为空"}, 400)
            return
        # 新密码留空 = 只改账号、密码保持不变。否则「只想换账号」会被迫连密码一起改。
        # 注意这里保留的是**库内原存储值**（哈希/旧明文），不能再拿明文去写库 ——
        # 否则「只改账号」会把已经哈希的口令又降回明文。
        change_password = bool(new_p)
        if not new_p:
            new_p = cur_p
        # 纯空白密码会被登录校验（_credentials_problem）判为无效，存进去等于
        # 立刻把自己锁在门外，且无法再进「设置」改回来——只能手工改库。
        # 这里提前拦住，而不是等用户登出后才发现。
        if change_password and not new_p.strip():
            self._json({"error": "新密码不能为空或全为空格（否则下次将无法登录）"}, 400)
            return
        # 只设上限，不设下限：是否强制长度由部署者自行决定（前端另有强度提示）。
        # 上限是防误粘贴超长串把 app_config 写成几百 KB。
        if change_password and len(new_p) > 256:
            self._json({"error": "新密码过长（最多 256 个字符）"}, 400)
            return
        if len(new_u) > 128:
            self._json({"error": "账号过长（最多 128 个字符）"}, 400)
            return
        if new_u == cur_u and not change_password:
            self._json({"error": "账号和新密码都没有变化"}, 400)
            return

        # 口令入库前一律哈希；只改账号时沿用原存储值。
        stored_pw = _hash_password(new_p) if change_password else cur_p

        # 读-改-写走 db.update_config，在库锁内完成，避免与「保存设置」并发时互相覆盖。
        def _apply(cfg):
            cfg = dict(cfg or {})
            cfg["login_user"] = new_u
            cfg["login_password"] = stored_pw
            return cfg

        try:
            ok, _cfg = db.update_config(_apply)
            if ok:
                _bump_config_version()
        except Exception as e:
            _log_internal_error("POST", "/api/change_password", e)
            self._json({"error": "写入数据库失败，密码未修改"}, 500)
            return
        if not ok:
            self._json({"error": "写入数据库失败，密码未修改"}, 500)
            return
        # 这里重算一次：写库成功后再派生，保证返回的令牌与库内一致。
        _nu, _np = _login_credentials()
        self._login_result(True)
        self._json({"ok": True, "token": _derive_login_token(_nu, _np)})

    # ---- 云端同步（百度网盘）----
    def _require_sync_admin(self):
        """单用户版：同步接口对已通过令牌门的请求放行。"""
        return True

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

    def _api_sync_log_export(self, _payload=None):
        """导出同步日志全文（内存环形缓冲，不是页面当前可见的 300 行）。"""
        if not self._require_sync_admin():
            return
        if SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        self._json({"ok": True, "text": SYNC.export_logs()})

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
        # 以前这里不捕获异常，缺凭据时直接 500「服务器内部错误」，
        # 前端只能弹一句没信息量的提示，用户根本不知道该去配 AppKey。
        # 现在把可预期的失败原因原样回给前端（200 + ok:false），
        # 真正的意外异常仍走 500 并记录日志。
        try:
            url = SYNC.auth_url()
        except RuntimeError as e:
            self._log_sync_auth_reason(e)
            self._json({"ok": False, "error": str(e) or "无法生成授权链接"})
            return
        except Exception as e:
            _log_internal_error("GET", "/api/sync/auth_url", e)
            self._json({"ok": False, "error": "生成授权链接失败，详情见服务端日志"})
            return
        self._json({"ok": True, "url": url,
                    "token_file": SYNC.token_file(),
                    "authorized": SYNC.authorized()})

    def _log_sync_auth_reason(self, exc):
        """把授权失败的可读原因同时写进服务日志，便于事后回溯。"""
        try:
            _logger.warning("[云同步] 无法生成授权链接：%s", exc)
        except Exception:
            pass

    def _api_sync_auth_code(self, data):
        if SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(SYNC.authorize((data or {}).get("code") or ""))

    def _api_check_cookie(self, src):
        """验证 SESSDATA 是否有效，返回登录状态（供前端显示 + 下载前预检）"""
        # 兼容 GET(parse_qs, 值为列表) 和 POST(dict)
        if isinstance(src, dict):
            cookie = src.get("cookie", "") or src.get("sessdata", "")
        else:
            cookie = src.get("cookie", [""])[0] if src.get("cookie") else ""
        # 若未显式传入，尝试从当前登录用户的配置读取
        if not cookie:
            cookie = load_config().get("sessdata", "")
        if not cookie:
            self._json({"login": False, "code": -101, "msg": "未设置 SESSDATA"})
            return
        try:
            api = BilibiliAPI(cookie)
            result = api.check_login()
        except Exception as e:
            _log_internal_error("GET", "/api/check_cookie", e)
            result = {"login": False, "code": -1, "msg": "检查失败，详情见服务端日志"}
        # 只回传状态与掩码，不回传明文（前端已改为依赖服务端配置，不再需要同步 cookie）
        result["has_sessdata"] = bool(cookie)
        result["sessdata_masked"] = _mask_secret(cookie)
        self._json(result)

    def _api_up_card(self, params):
        """按 UID 获取 UP 主头像/昵称（B站 card 接口，免 SESSDATA）。

        用于收藏列表头像兜底：SESSDATA 失效时 get_user_info() 的方案3/4 拿不到 face，
        前端可以拿这个接口补回来。失败一律返回 ok=False，不抛异常给客户端。

        带 24 小时内存缓存：该接口每次都要打 B站外部 API（200~500ms），
        而头像/昵称几乎不变。前端为每个缺头像的 UP 各拉一次、串行最多 6 次，
        命中缓存后重复打开弹窗不再产生任何外部请求。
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

        now = time.time()
        hit_valid = False
        cached = None
        try:
            with _UP_CARD_LOCK:
                hit = _UP_CARD_CACHE.get(mid)
            # 命中且未过期：即便缓存的是 None（上次取失败）也算有效，
            # 避免「查不到」的 UP 每次打开弹窗都重新打一遍 B站接口。
            if hit is not None and now - hit[0] < _UP_CARD_TTL:
                hit_valid, cached = True, hit[1]
        except Exception:
            hit_valid = False

        if not hit_valid:
            try:
                cached = BilibiliAPI().get_up_card(mid)
            except Exception:
                cached = None
            try:
                with _UP_CARD_LOCK:
                    if len(_UP_CARD_CACHE) >= _UP_CARD_MAX:
                        _UP_CARD_CACHE.clear()
                    _UP_CARD_CACHE[mid] = (now, cached)
            except Exception:
                pass

        if cached:
            self._json({"ok": True, **cached})
        else:
            self._json({"ok": False, "error": "暂时无法获取该UP主信息"})

    def _api_self(self, params):
        """返回当前登录用户的信息（头像/昵称/UID/等级），供前端『我的』栏展示。"""
        cookie = params.get("cookie", [""])[0] or load_config().get("sessdata", "")
        if not cookie:
            self._json({"login": False})
            return
        try:
            info = BilibiliAPI(cookie).get_self_info()
        except Exception as e:
            _log_internal_error("GET", "/api/self", e)
            self._json({"login": False, "error": "获取用户信息失败，详情见服务端日志"})
            return
        self._json(info)

    def _api_watchlater(self, params):
        """返回登录用户的『稍后再看』列表。"""
        cookie = params.get("cookie", [""])[0] or load_config().get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法获取稍后再看", "code": -101})
            return
        try:
            items = BilibiliAPI(cookie).get_watch_later()
        except Exception as e:
            _log_internal_error("GET", "/api/watchlater", e)
            self._json({"error": "获取稍后再看失败，详情见服务端日志"})
            return
        self._json({"items": items, "count": len(items)})

    def _api_favorites(self, params):
        """返回登录用户创建的收藏夹列表（每个收藏夹含首页资源）。"""
        cookie = params.get("cookie", [""])[0] or load_config().get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法获取收藏夹", "code": -101})
            return
        try:
            folders = BilibiliAPI(cookie).get_favorites()
        except Exception as e:
            _log_internal_error("GET", "/api/favorites", e)
            self._json({"error": "获取收藏夹失败，详情见服务端日志"})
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
            st = _get_qr_state()
            with _qr_lock:
                st["qrcode_key"] = gen["qrcode_key"]
                st["image"] = b64
                st["expires_at"] = time.time() + QR_TTL
                st["last_status"] = "scanning"
                st["last_message"] = "等待扫码"
            self._json({"ok": True, "qrcode_key": gen["qrcode_key"],
                        "image": b64, "expires_in": QR_TTL})
        except Exception as e:
            _log_internal_error("POST", "/api/qr/generate", e)
            self._json({"ok": False, "error": "生成二维码失败，详情见服务端日志"})

    def _api_qr_poll(self, data):
        """轮询扫码状态。前端传入 qrcode_key（或直接用服务端缓存的）。
        成功时把完整 cookie 同步进配置（sessdata 取 SESSDATA 值），并回传登录信息。
        """
        st = _get_qr_state()
        key = (data or {}).get("qrcode_key") or st.get("qrcode_key")
        if not key:
            self._json({"ok": False, "error": "请先生成二维码"})
            return
        # 只接受服务端本轮生成的 key，且二维码未过期（P1）
        with _qr_lock:
            expected = st.get("qrcode_key") or ""
            expires = float(st.get("expires_at") or 0)
        if expected and key != expected:
            self._json({"ok": False, "error": "二维码已失效，请重新生成"})
            return
        if expires and time.time() > expires:
            self._json({"ok": False, "error": "二维码已过期，请重新生成"})
            return
        try:
            api = BilibiliAPI()
            res = api.qr_poll(key)
        except Exception as e:
            _log_internal_error("POST", "/api/qr/poll", e)
            self._json({"ok": False, "error": "轮询失败，详情见服务端日志"})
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
            if not sess:
                # 理论上不会走到这里（qr_poll 已校验 cookie 含 SESSDATA）
                self._json({"ok": False, "error": "登录成功但未取到 SESSDATA，登录态无效"})
                return
            # sessdata 字段只存 SESSDATA 的值本身（不含 "SESSDATA=" 前缀）。
            # 读-改-写放进同一把配置锁（P1），避免与设置保存互相覆盖。
            db.update_config(lambda cfg: dict(cfg, sessdata=sess))
            _bump_config_version()
            bilibili.VERIFY_SSL = not load_config().get("insecure_tls", False)
            # 用新 cookie 取登录信息，回传前端
            info = BilibiliAPI(cookie).get_self_info() if cookie else {"login": False}
            # 只回传登录结果与掩码：明文 SESSDATA 已写入配置存储，前端不需要也不该持有。
            self._json({"ok": True, "status": "success", "has_sessdata": bool(sess),
                        "sessdata_masked": _mask_secret(sess), "self": info})
            return

        # 未成功：回传当前状态（含失效/待确认/未扫码）
        self._json({"ok": True, "status": res["status"],
                    "message": res.get("message", ""),
                    "code": res.get("code")})

    def _api_qr_status(self, _payload=None):
        """查询当前二维码的剩余有效期与最近状态（供前端刷新倒计时/过期判定）。"""
        st = _get_qr_state()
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
                        f"请在右上角「设置 → 账号设置」重新填入有效的 SESSDATA 后再下载。")
        except Exception:
            pass
        return None

    # ---- 日志（静默处理，不刷屏）----

    def log_message(self, *args):
        pass


# ========================================================
# 启动
# ========================================================

def _safe_error_detail(value):
    """任务公开字段里的错误详情：去掉查询串/密钥，截短。

    以前是 `_mask_url(str(value)[:500])`，把**任意异常文案**当 URL 处理：
    _mask_url 要求有 scheme 和 netloc，普通错误文本（"name 'task_id' is not
    defined"、"FFmpeg合并失败: ..."）必然不满足，于是全部被替换成
    "<无效URL>"，前端只能显示「未知下载错误」——真实原因被脱敏逻辑自己吞掉了。
    46 个任务全是这个表现，等于把 error_detail 变成了常量。

    改为：先按 URL 形态抹掉链接里的密钥（bilibili._redact_error_text 干这件事，
    它把整条 URL 换成 <URL> 并对 SESSDATA/buvid 等参数名打码），
    再兜住裸的 key=value 片段，全部失败才退回原文案的截短版。
    """
    text = str(value or "")
    try:
        return bilibili._redact_error_text(text)
    except Exception:
        pass
    # 兜底：至少别把带凭据的查询串整条发出去
    for key in ("SESSDATA", "buvid3", "buvid4", "buvid", "bili_jct",
                "DedeUserID", "access_key", "refresh_token", "w_rid"):
        text = re.sub(key + r"=[^&\s\)\]\}']+", key + "=<REDACTED>", text, flags=re.I)
    return text[:500]


def _mask_secret(value):
    """脱敏展示：保留首尾各 4 位，中间打码（长度 ≤12 时整串打码）。"""
    s = str(value or "")
    if not s:
        return ""
    if len(s) <= 12:
        return "*" * len(s)
    return f"{s[:4]}{'*' * 8}{s[-4:]}"


def _mask_webhook(url):
    """企业微信机器人 webhook 的日志脱敏：保留 scheme://host 与 key 首尾，中间打码。

    webhook 形如 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<32位hex>，
    key 是群机器人的唯一凭据，原样进日志等于把推送通道泄露给所有能看日志的人。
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
    # 只保留 host 和 key 的前 4 后 4 位
    q = urllib.parse.parse_qs(parts.query)
    key = (q.get("key") or [""])[0]
    if key:
        masked_key = _mask_secret(key)
        return f"{parts.scheme}://{parts.netloc}/.../webhook/send?key={masked_key}"
    return f"{parts.scheme}://{parts.netloc}/.../webhook/send"



def main():
    # LIVEREC 必须在这里声明为 global：否则 `LIVEREC = liverecord.LiveRecorder(...)`
    # 只会创建一个 main() 的局部变量，模块级那个仍是 None ——
    # 表现为所有 /api/live/* 接口都返回「直播录制模块未初始化」。
    global PORT, _AUTH_ENABLED, SYNC, LIVEREC, _EFFECTIVE_HOST, _EFFECTIVE_HOST_FROM_ENV
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    # 初始化下载历史数据库（SQLite），首次运行自动建表 + 迁移
    db.init_db()
    cfg = load_config()
    # 根据配置初始化 TLS 校验开关（默认 insecure_tls=true → 不校验，兼容代理/抓包）
    bilibili.VERIFY_SSL = not cfg.get("insecure_tls", False)
    # 端口：env BILI_DL_PORT > config["port"] > 8000（旧版硬编码 8000，自动下载自调用也跟着挂）
    PORT, port_src = _resolve_port(cfg)
    # 监听地址：优先用环境变量 BIND_HOST（compose 中设为 0.0.0.0，供同网络 Caddy 反代）；
    # 未设置时回落配置 host，再回落 127.0.0.1（本地开发默认只监听本机，安全）
    _env_host = (os.environ.get("BIND_HOST") or "").strip()
    host = _env_host or cfg.get("host") or "127.0.0.1"
    _EFFECTIVE_HOST = host
    _EFFECTIVE_HOST_FROM_ENV = bool(_env_host)
    # 库内 host 与实际生效值不一致时明确告警：这是最容易让人怀疑「配置没保存」的地方
    if str(cfg.get("host") or "127.0.0.1") != host:
        print(f"[配置] 库内 host={cfg.get('host')!r} 未生效，实际按环境变量 BIND_HOST={host} 监听"
              f"（host 不参与热更新，也不在可写键内）。")
    # 云端同步：后台线程，默认 disabled（库内 sync_config 的 enabled=true 才真正上传）
    SYNC = cloudsync.CloudSync(BASE_DIR, _sync_download_roots, db,
                                heavy_io_getter=get_heavy_io_semaphore)
    SYNC.start()
    # 直播录制器：配置读写都走 load_config，与其它模块口径一致
    LIVEREC = liverecord.LiveRecorder(BASE_DIR, load_config, db)
    try:
        server = ThreadingHTTPServer((host, PORT), Handler)
    except OSError as e:
        print(f"[启动失败] 无法监听 {host}:{PORT} — {e}")
        print("  端口被占用时可用环境变量 BILI_DL_PORT 或配置里的 port 换一个。")
        raise SystemExit(1)
    # 以真实绑定端口回填（port=0 或绑定异常时也能拿到正确值，供内部自调用使用）
    PORT = server.server_address[1]
    # 鉴权开关：默认仍按监听地址推断（回环=本机开发，不设门）；反代
    # 场景必须用 BILI_DL_AUTH=on 显式打开 —— 反代后应用只看到 127.0.0.1，
    # 靠地址推断会把公网访客当成"本机"，等于没有登录门。
    _mode = _auth_mode()
    _want_auth = _mode == "on" or (_mode == "auto" and not _is_loopback_host(host))
    if _want_auth:
        _lu, _lp = _login_credentials(cfg)
        # 首次启用鉴权时把凭据落库（app_config 表，数据库是唯一存储）。
        # 改密码走页面「设置 → 修改密码」，或改库（改库即时生效，无需重启）。
        #
        # 注意这里判的是「凭据不可用」而不是「键为空」：库内 login_password 被写成
        # 空串时，登录会被 _credentials_problem 一律拒绝，而用户此时已经进不了
        # 「设置」页——只能手工改库才能恢复。启动时在这里兜底重置为默认口令并
        # 大声告警，让人至少还能登进去把密码改掉（空密码=人人可进，比默认口令更糟）。
        _problem = _credentials_problem(cfg)
        if _problem:
            # 这里**不再**自动把空口令重置成 admin。
            # 旧行为是「坏掉就恢复默认口令」，等于把门锁换成众所周知的那把钥匙：
            # 任何人在主管发现之前都能用 admin 登进来。现在改为 fail-closed——
            # 服务照常监听，但登录一律被 _credentials_problem 拒绝（503），
            # 并在启动日志里给出明确的修法，必须由主管亲自设置口令才能恢复。
            _logger.error("[安全] %s —— 登录已被拒绝，请按下面提示设置账号/口令", _problem)
            print("[安全] 登录凭据不可用：%s" % _problem)
            print("      服务会继续运行，但所有登录都会被拒绝（不会回落到默认口令 admin）。")
            print("      修复方式：在服务器上执行（把 <新口令> 换成真正的口令）")
            print("        cd <程序目录> && python3 -c \"import db;c=db.load_user_config();"
                  "c['login_user']='admin';c['login_password']='<新口令>';"
                  "db.save_user_config('default',c)\"")
            print("      然后重启项目；口令会在启动时自动升级成 PBKDF2 哈希。")
        # 清掉历史遗留的死键 access_token：代码里已无任何读取点，留在库里
        # 只是一个多余的「看起来像密钥」的字符串。
        #
        # 顺序很重要：这一步会用内存里的 cfg 整份回写库。如果放在口令哈希迁移
        # 之后，就会把刚写进库的哈希又覆盖回明文（实测踩过：日志说迁移成功，
        # 库里仍是明文）。所以先清死键、再迁移，迁移后重新读一遍 cfg。
        try:
            if "access_token" in (cfg or {}):
                _cfg2 = dict(cfg)
                _cfg2.pop("access_token", None)
                save_config(_cfg2)
                cfg = _cfg2
                print("[安全] 已清除库内无用的遗留键 access_token。")
        except Exception:
            pass
        # 口令哈希迁移（幂等）：旧库里的明文口令在这里一次性升级成 PBKDF2。
        # 必须放在所有「整份回写配置」的动作之后，否则会被旧快照覆盖。
        if _migrate_password_to_hash():
            cfg = load_config()
            _logger.info("[安全] 已将库内明文登录口令升级为 PBKDF2 哈希（旧令牌失效，需重新登录）")
            print("[安全] 已将明文口令升级为 PBKDF2 哈希，之前的登录令牌失效，请重新登录一次。")
        _AUTH_ENABLED = True
        if _mode == "on" and _is_loopback_host(host):
            print(f"[安全] 已按 BILI_DL_AUTH=on 对回环监听 {host}:{PORT} 强制启用账号密码登录（反代部署应如此）。")
        else:
            print(f"[安全] 正在监听非回环地址 {host}:{PORT}，已启用账号密码登录。")
        print(f"       浏览器：打开站点后用账号/口令登录（账号 {_lu}；口令为你设置的那一个，库里只存 PBKDF2 哈希，无法反查）。")
        print("       脚本/CLI：请求头带 X-Access-Token 或查询串 ?token=，令牌由账号与库内口令哈希派生。")
        if _lp == DEFAULT_LOGIN_PASSWORD:
            print("[安全] 当前口令仍是默认值 admin，公网部署请立刻在「设置 → 修改密码」里改掉。")
    elif _mode == "off":
        print(f"[安全] 已按 BILI_DL_AUTH=off 关闭鉴权（{host}:{PORT}）。仅限完全可信的内网使用。")
    print("=" * 50)
    print("  B站下载器 已启动！")
    print(f"  浏览器打开: http://localhost:{PORT}  (端口来源: {port_src})")
    print(f"  下载目录:   {get_download_base()}")
    print("  按 Ctrl+C 停止服务器")
    print("=" * 50)
    # 启动定时检查调度器（若配置启用）
    start_auto_scheduler()
    # 恢复上次进程退出时没跑完的下载任务（不再静默丢失）。
    # 放在服务开始监听之后：恢复过程本身会往线程池里投任务，不该阻塞启动。
    try:
        restore_pending_tasks()
    except Exception as _e:
        _logger.error("[队列恢复] 启动恢复失败：%s", _e)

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
        # 录制进程必须先收尾：它们各自跑着 ffmpeg，进程被杀会留下没有文件尾的
        # flv（无法 seek、duration=0）。shutdown 会给每个 ffmpeg 发 q 并等它退出。
        if LIVEREC is not None:
            try:
                LIVEREC.shutdown()
            except Exception:
                pass
        get_download_executor().shutdown(wait=True)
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
