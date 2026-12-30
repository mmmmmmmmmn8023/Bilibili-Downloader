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
import json
import hmac
import hashlib
import uuid
import time
import base64
import shutil
import threading
import logging
import sys
from logging.handlers import RotatingFileHandler
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import urllib.request

# 业务模块统一放在 blbl/ 包内（按类型归拢），入口 server.py 留在根目录。
# 宝塔/命令行启动指向的仍是 <程序目录>/server.py，故 BASE_DIR 语义不变。
from blbl import bilibili
from blbl.bili.dynbuf import (
    _DYN_STATE, _dyn_lock, _DYN_TTL, _DYN_MAX_UIDS, JOINT_SUBMISSION_KEYWORDS,
    _evict_dyn_state_locked, _reset_dyn_state, _drop_expired_dyn_state,
    _ensure_dyn_buffer, _dyn_buffer_snapshot, _dyn_type_label,
    _is_joint_submission, _auto_content_label, _dyn_type_counts,
    _fallback_videos_from_dynamics,
)
from blbl.auto.autodl import (
    _auto_log, _auto_log_lock, _auto_check_lock, _auto_schedule_lock,
    DEFAULT_AUTO_INTERVAL, MIN_AUTO_INTERVAL, _auto_fail_count, _auto_fail_time,
    _safe_auto_interval, _sanitize_auto_uids, _auto_notify, _do_auto_check,
    _schedule_next_check, _run_scheduled_check, start_auto_scheduler,
    stop_auto_scheduler, auto_log, _auto_submit, _auto_download_up,
    _auto_permanent_fail_keys,
    _auto_cutoff_ts,
    _auto_resume,
)
from blbl.auto import autodl as _autodl_mod
from blbl.web.base import (
    BaseHandler, _log_internal_error, _is_loopback_host,
    _BILI_ROUTES, _TOKEN_EXEMPT, STATIC_DIR,
    _STATIC_GZ_CACHE, _STATIC_GZ_CACHE_LOCK, _STATIC_GZ_CACHE_MAX,
)
from blbl.web import sync as _sync_mixin
from blbl.web import live as _live_mixin
from blbl.web import qr as _qr_mixin
from blbl.web import auto as _auto_mixin
from blbl.web import misc as _misc_mixin
from blbl.web import history as _history_mixin
from blbl.web import config as _config_mixin
from blbl.web import download as _download_mixin
from blbl.web import auth as _auth_mixin
from blbl.web import bili_api as _bili_query_mixin
from blbl.core.state import STATE
from blbl import db
from blbl import cloudsync
from blbl import liverecord
from blbl.bilibili import (
    BilibiliAPI, download_tasks, update_task, update_task_if, sanitize_filename, dyn_folder_type_from_dynamic,
    DownloadCancelled, cancel_task, is_cancelled, clear_cancel, _classify_error, tasks_lock,
    get_task, snapshot_tasks, snapshot_tasks_incremental, TASK_ACTIVE_STATUS,
)

try:
    import qrcode
    from io import BytesIO
    _QR_AVAILABLE = True
except Exception:
    qrcode = None
    BytesIO = None
    _QR_AVAILABLE = False

# ========================================================
# 配置
# ========================================================

DEFAULT_PORT = 8000
# 实际监听端口：main() 里按 env BILI_DL_PORT → config["port"] → 8000 解析后覆盖。
# 以前这里是硬编码 8000，而自动下载又通过 http://127.0.0.1:8000 自调用复用队列，
# 改端口就静默全挂；现在两处都走 _server_base_url()，只有这一个来源。

# 免访问令牌的接口：健康探针、/api/me、/api/login 与 /api/image（后者另用图片代理 key 校验）。
# 浏览器在其余 /api/ 请求上注入 X-Access-Token 头通过令牌门；不再下发令牌 cookie。

# /api/config 的写入白名单：前端「设置」页真正会改的键。
#
# 以前是 config.update(data) 全盘合并，任何键都能写进去，于是 host / port /
# access_token / insecure_tls 这些「能改变服务行为」的键也变成了可写——
# 跨站一个 text/plain 请求就能把 download_dir 指到任意路径、把 host 改成 0.0.0.0。
# 现在只放行这张表里的键，其余一律丢弃并在响应里回报 dropped_keys（便于排查）。
#
# 注意：登录态（sessdata / bili_jct）只允许扫码登录与备份恢复写入，
# access_token / host / port / allow_register 只允许服务端或环境决定，
# 因此都不在表里。
_CONFIG_WRITABLE_KEYS = frozenset({
    # 下载设置
    "download_dir", "folder_template", "file_template", "qn",
    "max_duration", "download_threads", "max_concurrent", "max_pages",
    "speed_limit", "proxy", "download_types", "ffmpeg_timeout",
    "download_target",
    # TLS 校验开关：必须可写，否则 _api_save_config 里那段
    # `if "insecure_tls" in data: bilibili.VERIFY_SSL = ...` 永远不可达 ——
    # 键在到达该分支前就被白名单丢掉了，用户在界面上改不动、也看不到报错。
    # 它只影响证书校验（不改变监听/鉴权行为），放开的风险可控。
    "insecure_tls",
    # 自动监控
    "auto_uids", "auto_cutoff_date", "auto_schedule_enabled", "auto_interval",
    "auto_cooldown_minutes",
    "auto_batch_limit",
    # 直播录制（liverecord.normalize_config 负责取值收敛）
    "live_record_enabled", "live_qn", "live_segment_minutes",
    "live_reconnect_delay", "live_max_retry",
    # 常用 UP 主
    "fav_ups",
    # 企业微信机器人 webhook 属于自动监控通知，仍由 /api/config 写入；
    # 网盘同步的 enabled/remote_dir/delete_local/... 只走 /api/sync/config，
    # 以免两个入口互相覆盖（这里曾混入 5 个网盘键）。
    "wecom_webhook",
})


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 实际生效的监听地址与来源，由 main() 填写，供 /api/config 如实回显。
# 之前 /api/config 直接回显库内 host（0.0.0.0），而进程实际只监听 127.0.0.1，
# 排查时极易被误导——把「库里的值」和「真正生效的值」区分开。


# 云端同步（百度网盘）：main() 里创建并启动；测试或未启动状态下为 None

# 直播录制器：main() 里创建；测试/未启动状态下为 None


def _kick_sync(paths=None):
    """通知同步线程有新文件（下载成功后调用，绝不抛异常影响下载）。

    只把「本次真正落盘的具体文件」标记为 fresh：传入目录时在此展开为
    其中的文件，不再用目录前缀让整棵子树都跳过 settle——否则刚开写的文件会被
    误判为已稳定，可能在未写完时就被上传并被 delete_local 删掉。
    """
    if STATE.SYNC is not None:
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
            STATE.SYNC.kick(files)
        except Exception:
            pass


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
    return f"http://127.0.0.1:{STATE.PORT}"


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


# ---- 认证辅助逻辑（口令哈希 / 令牌派生 / 失败节流）----
# 实现已搬入 blbl/core/auth.py；这里 re-export 保持 server.py 内与 web/auth.py
# 通过 bind(globals()) 的引用不变（server.py 末尾调用 _auth_core.bind(globals())）。
from blbl.core import auth as _auth_core
from blbl.core.auth import (
    DEFAULT_LOGIN_USER, DEFAULT_LOGIN_PASSWORD,
    _PASSWORD_HASH_PREFIX, _PASSWORD_HASH_ITERATIONS,
    _login_credentials, _credentials_problem, _hash_password,
    _is_password_hash, _verify_password, _migrate_password_to_hash,
    _derive_login_token, _current_access_token,
    _LOGIN_FAIL_LOCK, _LOGIN_FAILS, _LOGIN_MAX_FAILS, _LOGIN_BACKOFF, _LOGIN_FAILS_MAX,
)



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

# 文件 handler（按大小滚动：5MB × 3 份）
#
# 这里必须容错：进程常以低权限用户运行，而程序目录可能属 root，建目录/开
# 文件会抛 PermissionError。原先是裸 makedirs + TimedRotatingFileHandler，
# 一旦失败直接在【导入期】炸掉整个服务（连"日志目录不可写"这句话都打不出来），
# 表现为进程起来就退出、毫无线索。所以失败时降级为仅控制台日志。
try:
    os.makedirs(LOGS_DIR, exist_ok=True)
    _file_handler = RotatingFileHandler(
        os.path.join(LOGS_DIR, "server.log"),
        maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8",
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

_executor_lock = threading.Lock()
MAX_CONCURRENT_CAP = 8              # 与 get_max_concurrent() 的上限一致


# ===== 重负载总闸门 =====
# 下载与网盘上传会同时抢 CPU（2 核机器上尤其明显）：下载是多线程分段 + 写盘，
# 上传要算 MD5 + 加密上传。两者各跑各的并发数时，线程数可以叠加到十几二十个，
# 把动态卡翻页、状态轮询这些「用户正在等的请求」挤到没 CPU 用。
# 这里给「重负载」设一个跨模块共享的总额度：下载任务和上传任务都必须先拿它。
# 额度按 CPU 核数定（2 核 → 2 个），保证始终留出余量给交互请求。

_HEAVY_IO_LOCK = threading.Lock()


def get_heavy_io_semaphore():
    """跨模块的重负载闸门（下载 + 上传共享）。

    按 CPU 核数取额度：单核留 1，2 核 2，4 核以上 3。
    这样「下载在跑」时上传会自动排在后面，不会两边同时吃满 CPU。
    """

    with _HEAVY_IO_LOCK:
        if STATE.heavy_io_sem is None:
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
            STATE.heavy_io_sem = threading.BoundedSemaphore(_slots)
        return STATE.heavy_io_sem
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

    with _executor_lock:
        if STATE.download_executor is None:
            STATE.download_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_CAP)
        return STATE.download_executor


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

    n = get_max_concurrent()
    with _executor_lock:
        if STATE.concurrency_sem is None:
            sem = threading.BoundedSemaphore(MAX_CONCURRENT_CAP)
            for _ in range(MAX_CONCURRENT_CAP - n):
                sem.acquire(blocking=False)
            STATE.concurrency_sem, STATE.concurrency_sem_value = sem, n
            return sem
        delta = n - STATE.concurrency_sem_value
        if delta == 0:
            return STATE.concurrency_sem
        if delta > 0:
            # 扩容：放回许可。到初始上限就停（BoundedSemaphore 会 ValueError）。
            for _ in range(delta):
                try:
                    STATE.concurrency_sem.release()
                except ValueError:
                    break  # 已到初始上限 MAX_CONCURRENT_CAP
                STATE.concurrency_sem_value += 1
        else:
            # 缩容：收回许可，收回多少名义容量就减多少。
            # 以前这里和扩容共用 `+= applied`，缩容时把容量又加了回去，
            # 结果是 value 单调上涨、delta 恒为负，把并发数从 5 调小到 2 之后
            # 再调回 5 永远调不动（实测 value: 5 → 收一次 6 → 再收 10）。
            for _ in range(-delta):
                if not STATE.concurrency_sem.acquire(blocking=False):
                    break  # 许可都在途，下次再收
                STATE.concurrency_sem_value -= 1
        return STATE.concurrency_sem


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

def submit_download(kind, params, task_id=None, message="排队中..."):
    """把一条下载提交进并发队列，并把元信息落库以便重启恢复。

    返回 task_id。params 必须含重试所需的全部字段（与原实现一致）。
    """
    params = params or {}
    task_id = task_id or uuid.uuid4().hex
    title = params.get("title", "")
    upname = params.get("username", "未知UP主")
    ttype = params.get("task_type", kind)
    task_label = (params.get("task_label")
                  or {"video": "投稿视频", "dynamic_video": "动态视频",
                      "image": "图文", "text": "文字", "live": "录播"}.get(ttype, "动态"))
    is_local = str(params.get("target") or "") == "local"
    # 写入完整元信息（含 params 供失败重试）
    update_task(task_id, "queued", 0, message, title=title,
                upname=upname, task_type=ttype, params=params, task_label=task_label)
    if is_local:
        # 本地转存：独立并发通道、不落 download_queue（重启不自动恢复），
        # 产物只写 data/.local_stage/<task_id>，由浏览器取走后自动清理。
        get_local_executor().submit(_run_local_download, task_id, kind, params)
        return task_id
    # 先落库再入线程池：宁可多一条待恢复记录，也不要「已提交但重启后查无此人」。
    db.queue_put(task_id, kind, params, title=title, upname=upname, ttype=ttype)
    sem = get_concurrency_semaphore()
    get_download_executor().submit(_run_download_limited, sem, task_id, kind, params)
    return task_id


_LOCAL_STAGE_ROOT = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), ".local_stage")
LOCAL_RELAY = _download_mixin.LocalStageRelay(_LOCAL_STAGE_ROOT)
_LOCAL_EXECUTOR = None
_LOCAL_EXECUTOR_LOCK = threading.Lock()
_LOCAL_SEM = threading.BoundedSemaphore(2)     # 本地转存独立并发上限 2，不占普通下载队列


def get_local_executor():
    global _LOCAL_EXECUTOR
    with _LOCAL_EXECUTOR_LOCK:
        if _LOCAL_EXECUTOR is None:
            _LOCAL_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bili-local")
        return _LOCAL_EXECUTOR


def _run_local_download(task_id, kind, params):
    """本地转存任务入口：使用独立的 2 并发信号量，失败后由本地清理器回收半成品。"""
    acquired = False
    try:
        while not _LOCAL_SEM.acquire(timeout=0.5):
            if is_cancelled(task_id):
                update_task(task_id, "cancelled", 0, "已取消", target="local")
                return
        acquired = True
        if is_cancelled(task_id):
            update_task(task_id, "cancelled", 0, "已取消", target="local")
            return
        _run_download(task_id, kind, params)
    finally:
        if acquired:
            _LOCAL_SEM.release()
        cur = get_task(task_id) or {}
        if cur.get("status") != "done":
            LOCAL_RELAY.cleanup_task(task_id)


def _run_download_limited(sem, task_id, kind, params):
    """在线程池里排队等并发槽位，拿到槽位后才真正下载完并清理队列行。

    两级闸门：
      1) sem           —— 下载自身的并发上限（max_concurrent 可调）
      2) _HEAVY_IO_SEM —— 与网盘上传共享的「重负载总闸」，按 CPU 核数限额。
    顺序为「先自身并发闸 sem，再重负载总闸 heavy」：等待并发槽位的任务不占用
    heavy，让下载与上传共享 heavy 额度时不会被排队中的下载任务饿死。
    """
    heavy = get_heavy_io_semaphore()

    def _cancelled():
        t = get_task(task_id) or {}
        if is_cancelled(task_id) or t.get("status") == "cancelled":
            if t.get("status") != "cancelled":
                update_task(task_id, "cancelled", 0, "已取消")
            clear_cancel(task_id)
            return True
        return False

    # 排队/等闸门/等信号量期间就响应取消，不要等真正拿到槽位才开始下载
    if _cancelled():
        db.queue_drop(task_id)
        return
    # 先拿并发槽 sem，再拿跨模块重负载总闸 heavy：
    # 旧顺序是 heavy→sem，max_concurrent=1 / heavy=2 时，一个排队任务会占着
    # 第二个 heavy 名额干等 sem，导致网盘上传完全拿不到 heavy（只要下载队列非空
    # 上传就被卡住）。等待 sem 的排队任务不应占用资源，因此改成 sem→heavy。
    sem.acquire()
    try:
        if _cancelled():
            return
        heavy.acquire()
        try:
            if _cancelled():
                return
            db.queue_set_status(task_id, "running")
            _run_download(task_id, kind, params)
        finally:
            heavy.release()
    finally:
        sem.release()
        # 进入自动重试等待（retrying）或仍排队时保留队列行，进程重启后可恢复；
        # 只有到达终态（done/error/cancelled 等）才删除。
        cur = get_task(task_id) or {}
        st = cur.get("status")
        if st in ("queued", "retrying"):
            try:
                db.queue_set_status(task_id, st)
            except Exception:
                pass
        else:
            db.queue_drop(task_id)


def restore_pending_tasks():
    """启动时把上次没跑完的任务重新排队。

    返回恢复条数。调用一次即可（main() 内在开始监听后调用）。
    语义：只重排，不保证「断点续传」——半截文件会被 _valid_video_file 判为
    不存在而重下；已下载完的会命中历史去重直接标记完成。这样最坏是重复下载，
    但绝不会像以前那样无声无息地丢掉任务。
    """
    # 先清掉明显过期的残留（默认 7 天），再读取待恢复列表；
    # 顺序反过来会让过期行先被读进内存、后面又被提交恢复。
    try:
        db.queue_purge_orphans()
    except Exception:
        pass
    try:
        pending = db.queue_load()
    except Exception as e:
        _logger.error("[队列恢复] 读取待恢复任务失败：%s", e)
        return 0
    restored = 0
    # 队列里刻意不存凭据（见 db._redact_queue_params），恢复时从库内配置补回，
    # 否则恢复出来的任务会因缺登录态而用游客身份下载（画质被限到 480P 且易被风控）。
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
                            task_id=row.get("task_id"),
                            message="服务重启，已恢复排队...")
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


# 自动化下载实时日志缓冲（前端轮询拉取）

# 串行化所有"检查"操作（手动检查 / 立即检查 / 定期检查），避免并发线程同时下载同一UP
# 导致重复下载、历史误判和 part 文件/视频流竞争（[Errno 2] / "视频流文件不存在"）。

# 后台定时调度器：单用户版只有一条 Timer。


        # 不 raise：调度链即便出错也要能自愈，见 _run_scheduled_check 的 finally 保底


# ========================================================
# 路由表
#   以前是 do_GET / do_POST 里两条 if-elif 长链，新增接口要在几百行里找位置、改完
#   还容易漏（例如 GET/POST 同名不同处理）。现在集中成两张表：
#   路径 → Handler 方法名。新增接口 = 加一行；测试会校验每个名字在 Handler 上存在。
# ========================================================
# 路由表在 blbl/web/routes.py，此处 import 保持引用不变
from blbl.web.routes import GET_ROUTES, POST_ROUTES


# 手动检查节流时间戳（避免连点起一堆排队线程）


# ========================================================
# 请求处理器
# ========================================================


def _dl_precheck(task_id, kind, params, owner):
    """下载执行前的最后一道去重校验；返回 True 表示已存在、任务直接标完成。

    带 page 时既查分P记录（bvid#P{n} / 动态id#P{n}），也查整条记录
    （整视频下载已包含全部分P）；video 与 dynamic 两种任务口径一致。
    """
    page = params.get("page")
    suffix = f"#P{page}" if page else ""
    if kind == "video":
        bvid = str(params.get("bvid", "") or "")
        if not bvid:
            return False
        ids = [bvid + suffix]
        if page:
            ids.append(bvid)
        if any(db.is_downloaded(bvid=i, user=owner) for i in ids):
            update_task(task_id, "done", 100, "已完成（资源已下载，已跳过）")
            return True
        return False
    dyn = params.get("dynamic") or {}
    dtype = dyn.get("type", "")
    did = str(dyn.get("id", "") or "")
    dbvid = str(dyn.get("bvid", "") or "")
    if dtype == "video" and dbvid:
        dy_ids = ([did + suffix] if did else [])
        bv_ids = [dbvid + suffix]
        if page:
            if did:
                dy_ids.append(did)
            bv_ids.append(dbvid)
        if (dy_ids and any(db.is_downloaded(data_dyid=i, user=owner) for i in dy_ids)) or \
           any(db.is_downloaded(bvid=i, user=owner) for i in bv_ids):
            update_task(task_id, "done", 100, "已完成（资源已下载，已跳过）")
            return True
    elif did:
        ids = [did + suffix]
        if page:
            ids.append(did)
        if any(db.is_downloaded(data_dyid=i, user=owner) for i in ids):
            update_task(task_id, "done", 100, "已完成（资源已下载，已跳过）")
            return True
    return False


def _dl_config_options(cfg):
    """从配置里提取单个下载任务要用的参数（画质/命名模板/时长/线程数/分P上限）。"""
    return {
        "qn": int(cfg.get("qn") or _DEFAULT_QN),
        "folder_tpl": cfg.get("folder_template") or None,
        "file_tpl": cfg.get("file_template") or None,
        "max_dur": max(0, int(cfg.get("max_duration", 0) or 0)),
        "num_threads": max(1, min(8, int(cfg.get("download_threads", 2) or 2))),
        "max_pages": max(0, int(cfg.get("max_pages", 0) or 0)),
    }


def _dl_acct_dir(params, owner, cookie, api):
    """解析归档目录：下载根/<B站昵称>/。"""
    dl_root = os.path.normpath(get_download_base())
    if os.path.basename(dl_root) == str(owner):
        dl_root = os.path.dirname(dl_root)
    bili_name = params.get("self_name") or ""
    if cookie:
        try:
            _self = api.get_self_info()
            if _self and _self.get("login") and _self.get("name"):
                bili_name = _self["name"]
        except Exception:
            pass
    bili_name = bili_name or str(owner)
    if str(owner) != DEFAULT_USER:
        return os.path.join(dl_root, sanitize_filename(owner), sanitize_filename(bili_name))
    return os.path.join(dl_root, sanitize_filename(bili_name))


def _dl_source_folder_template(tpl):
    """收藏夹/稍后再看使用旧目录结构：去掉模板里含作者标识的路径段
    （UpName / uid / AuthorDir；如 UpName-uid/dynType/... → dynType/...）。"""
    if not tpl:
        return tpl
    parts = str(tpl).replace("\\", "/").strip("/").split("/")
    kept = [p for p in parts if p.strip() and not re.search(
        r"(?<![A-Za-z0-9_])(?:UpName|uid|AuthorDir)(?![A-Za-z0-9_])", p)]
    return "/".join(kept)


def _dl_run_video(task_id, params, owner, api, opts, acct_dir):
    """执行视频下载并写历史；返回本次落盘的文件列表。"""
    bvid = params["bvid"]
    page = params.get("page")
    source = params.get("source") or ""
    if source:
        # 收藏夹 / 稍后再看保持旧结构：不自动追加 UP 主目录，
        # 即使文件夹模板包含 UpName，这里也去掉该层（如 UpName/dynType/... → dynType/...）。
        source_folder_tpl = _dl_source_folder_template(opts["folder_tpl"])
        if source == "watchlater":
            base_dir = os.path.join(acct_dir, "稍后再看")
        else:
            fav_name = params.get("fav_name") or "收藏夹"
            base_dir = os.path.join(acct_dir, "收藏夹", sanitize_filename(fav_name))
        os.makedirs(base_dir, exist_ok=True)
        out_files = api.download_video(bvid, base_dir, task_id, qn=opts["qn"],
                                       folder_template=source_folder_tpl, file_template=opts["file_tpl"],
                                       max_duration=opts["max_dur"], num_threads=opts["num_threads"],
                                       target_page=page, use_stage=True, cache_root=opts["cache_root"],
                                       max_pages=opts["max_pages"])
    else:
        # 不再自动追加 UP 主昵称目录；UP 主目录由 folder_template 的 UpName 控制
        # （生产配置 UpName/dynType/pubdate-avTitle，与原自动目录结构对齐）
        base_dir = acct_dir
        os.makedirs(base_dir, exist_ok=True)
        extra = {"dynType": params["dynType"]} if params.get("dynType") else None
        out_files = api.download_video(bvid, base_dir, task_id, qn=opts["qn"],
                                       folder_template=opts["folder_tpl"], file_template=opts["file_tpl"],
                                       max_duration=opts["max_dur"], num_threads=opts["num_threads"],
                                       target_page=page, extra_vars=extra,
                                       use_stage=True, cache_root=opts["cache_root"],
                                       max_pages=opts["max_pages"])
    if params.get("target") != "local":
        hist_id = f"{bvid}#P{page}" if page else bvid
        db.add_to_history(data_dyid="0", bvid=hist_id, title=params.get("title", ""),
                          up_uid=params.get("uid", ""), up_name=params.get("username", ""), user=owner)
    return out_files


def _dl_run_dynamic(task_id, params, owner, api, opts, acct_dir):
    """执行动态下载并写历史；返回本次落盘的文件列表。"""
    dynamic = params["dynamic"]
    # 不再自动追加 UP 主昵称目录；UP 主目录由 folder_template 的 UpName 控制
    save_dir = acct_dir
    os.makedirs(save_dir, exist_ok=True)
    dtype = dynamic.get("type", "")
    # 图文/文字动态常见「有 text 无 title」；title 字段存在但为空串时不能直接再用
    # .get("title", 默认值)，否则下载历史标题会写空（前端显示“无标题”）。
    _dyn_title = (str(dynamic.get("title") or "").strip()
                  or str(dynamic.get("text") or "").strip()[:30]
                  or str(dynamic.get("id") or ""))
    if dtype == "video" and dynamic.get("bvid"):
        page = params.get("page")
        out_files = api.download_video(dynamic["bvid"], save_dir, task_id, qn=opts["qn"],
                                       folder_template=opts["folder_tpl"], file_template=opts["file_tpl"],
                                       max_duration=opts["max_dur"], num_threads=opts["num_threads"],
                                       extra_vars={"dynType": dyn_folder_type_from_dynamic(dynamic), "dynamicId": str(dynamic.get("id", ""))},
                                       target_page=page, use_stage=True, cache_root=opts["cache_root"],
                                       max_pages=opts["max_pages"])
        if params.get("target") != "local":
            dyn_hist_id = f"{dynamic.get('id')}#P{page}" if page else dynamic.get("id")
            vid_hist_id = f"{dynamic['bvid']}#P{page}" if page else dynamic["bvid"]
            db.add_to_history(data_dyid=dyn_hist_id, bvid=vid_hist_id,
                              title=_dyn_title[:30],
                              up_uid=params.get("uid", ""), up_name=params.get("username", ""), user=owner)
    else:
        out_files = api.download_dynamic(dynamic, save_dir, task_id, qn=opts["qn"],
                                         folder_template=opts["folder_tpl"], file_template=opts["file_tpl"],
                                         uid=str(params.get("uid", "")), up_name=params.get("username", ""),
                                         use_stage=True, cache_root=opts["cache_root"])
        if params.get("target") != "local":
            db.add_to_history(data_dyid=dynamic.get("id"), bvid="0",
                              title=_dyn_title,
                              up_uid=params.get("uid", ""), up_name=params.get("username", ""), user=owner)
    return out_files


_RETRYABLE_ERROR_CODES = frozenset({"CURL 7", "CURL 28", "CURL 92", "CURL 18", "CURL 35", "CURL 56", "CURL 6",
                                     "TIMEOUT", "CONN",
                                     "HTTP 500", "HTTP 502", "HTTP 503",
                                     "BILI -352", "HTTP 412", "BILI -509", "BILI -799",
                                     # 风控验证页（200+HTML）：与 412 同类，属临时性拦截，退避重试有效
                                     "BLOCKED_HTML"})
_MAX_AUTO_RETRIES = 3
_RETRY_DELAYS = (30, 60, 120)


def _dl_schedule_retry(task_id, kind, params, retry_count, delay, reason, exc):
    """标记 retrying 并在 delay 秒后重新入队（复用同一个 task_id）。"""
    update_task(task_id, "retrying", 0,
                f"下载失败，{delay}秒后自动重试 ({retry_count}/{_MAX_AUTO_RETRIES})：{reason}",
                error_code=_classify_error(exc)[0], error_detail=_safe_error_detail(exc))
    try:
        db.queue_set_status(task_id, "retrying")
    except Exception:
        pass
    with tasks_lock:
        t = download_tasks.get(task_id, {})
        t["retry"] = retry_count
        download_tasks[task_id] = t

    def _retry(task_id=task_id, kind=kind, params=params):
        with tasks_lock:
            if is_cancelled(task_id):
                auto_log(f"任务 {task_id[:8]} 已取消，跳过自动重试")
                update_task_if(task_id, ("retrying", "queued"), "cancelled", 0, "已取消（重试等待期）")
                clear_cancel(task_id)
                db.queue_drop(task_id)
                return
            cur = download_tasks.get(task_id, {})
            if cur.get("status") not in ("retrying", "queued"):
                # 状态已被外部改动（取消/删除/手动重试）；同样在锁内判断，不覆盖终态。
                clear_cancel(task_id)
                if cur.get("status") in ("cancelled", "done", "error"):
                    db.queue_drop(task_id)
                return
            # 条件迁移与取消标记消费放在同一临界区，取消接口的标记+状态更新也在同锁内。
            if not update_task_if(task_id, ("retrying", "queued"), "queued", 0,
                                  f"正在重试 ({retry_count}/{_MAX_AUTO_RETRIES})..."):
                return
            clear_cancel(task_id)
        try:
            db.queue_set_status(task_id, "queued")
        except Exception:
            pass
        try:
            _run_download_limited(get_concurrency_semaphore(), task_id, kind, params)
        except Exception:
            pass  # 已由 _run_download 自身处理

    t = threading.Timer(delay, _retry)
    t.daemon = True
    t.start()


def _dl_handle_failure(task_id, kind, params, exc):
    """下载异常处理：可恢复错误按退避重试，否则标 error。"""
    code, reason = _classify_error(exc)
    with tasks_lock:
        t = download_tasks.get(task_id, {})
        retry_count = t.get("retry", 0)
        _title = str(t.get("title") or "")[:80]
        _upname = str(t.get("upname") or "")[:60]
        _ttype = str(t.get("type") or kind)
    detail = _safe_error_detail(exc)
    # 失败必须落文件日志：以前只写内存任务 error_detail，任务被清空/进程重启后
    # 完全没有记录可查。日志只用脱敏后的 detail，不写 cookie/params。
    _log_tail = (f"task={task_id[:8]} type={_ttype} up={_upname} title={_title} "
                 f"code={code} reason={reason} detail={detail}")
    # 本地转存不做 30~120 秒的自动重试等待：直接把明确原因呈现给用户，便于手动重试。
    if (code in _RETRYABLE_ERROR_CODES and retry_count < _MAX_AUTO_RETRIES
            and params.get("target") != "local"):
        delay = _RETRY_DELAYS[retry_count] if retry_count < len(_RETRY_DELAYS) else 120
        try:
            _logger.warning("[下载失败] %s；%s秒后自动重试(%d/%d)",
                            _log_tail, delay, retry_count + 1, _MAX_AUTO_RETRIES)
        except Exception:
            pass
        _dl_schedule_retry(task_id, kind, params, retry_count + 1, delay, reason, exc)
        return
    if retry_count >= _MAX_AUTO_RETRIES:
        detail = f"[已重试{_MAX_AUTO_RETRIES}次] " + detail
    try:
        _logger.error("[下载失败] %s（重试 %d 次后放弃）", _log_tail, retry_count)
    except Exception:
        pass
    update_task(task_id, "error", 0, f"下载失败：{reason}", error_code=code, error_detail=detail)


def _run_download(task_id, kind, params):
    """在 executor 线程中真正执行下载。取消/失败都会被正确标记。"""
    is_local = str(params.get("target") or "") == "local"
    try:
        if is_cancelled(task_id):
            update_task(task_id, "cancelled", 0, "已取消")
            clear_cancel(task_id)
            return
        owner = params.get("user") or DEFAULT_USER
        if not is_local and _dl_precheck(task_id, kind, params, owner):
            return
        cookie = params.get("cookie", "")
        # 线程池里没有 handler，请求上下文不会自动带上用户；显式指定 owner
        cfg = load_config()
        try:
            bilibili.set_ffmpeg_timeout(cfg.get("ffmpeg_timeout", 600))
        except Exception:
            pass
        opts = _dl_config_options(cfg)
        # 缓存中转：优先放数据目录旁的 .cache（与 data/ 同盘，通常是真磁盘；/tmp 可能是 tmpfs）
        opts["cache_root"] = os.path.join(os.path.dirname(db.DB_PATH), ".cache")
        api = BilibiliAPI(cookie, proxy=cfg.get("proxy", ""), speed_limit=cfg.get("speed_limit", 0)) if cookie else BilibiliAPI(proxy=cfg.get("proxy", ""), speed_limit=cfg.get("speed_limit", 0))
        if is_local:
            acct_dir = os.path.join(_LOCAL_STAGE_ROOT, task_id)
            os.makedirs(acct_dir, exist_ok=True)
            try:
                free = shutil.disk_usage(acct_dir).free
            except OSError:
                free = 0
            if free and free < 2 * 1024 * 1024 * 1024:
                raise RuntimeError("服务器磁盘剩余空间不足（低于 2GB），无法暂存本地文件")
        else:
            acct_dir = _dl_acct_dir(params, owner, cookie, api)
        if kind == "video":
            out_files = _dl_run_video(task_id, params, owner, api, opts, acct_dir)
        else:
            out_files = _dl_run_dynamic(task_id, params, owner, api, opts, acct_dir)
        if is_local:
            update_task(task_id, "done", 100, "已准备完成，正在保存到本机", target="local")
        else:
            # 下载成功：唤醒网盘同步（异步扫描上传，不阻塞下载线程）
            _kick_sync(out_files)
    except DownloadCancelled:
        update_task(task_id, "cancelled", 0, "已取消")
        clear_cancel(task_id)
    except Exception as e:
        _dl_handle_failure(task_id, kind, params, e)
    finally:
        clear_cancel(task_id)


class Handler(_sync_mixin.SyncMixin, _live_mixin.LiveMixin,
              _qr_mixin.QrMixin, _auto_mixin.AutoMixin, _misc_mixin.MiscMixin,
              _history_mixin.HistoryMixin, _config_mixin.ConfigMixin,
              _download_mixin.DownloadMixin, _auth_mixin.AuthMixin,
              _bili_query_mixin.BiliQueryMixin, BaseHandler):
    """HTTP 请求处理器 = 10 个业务 mixin + BaseHandler 框架层的组合。

    所有方法体已按职责迁入 blbl/web/*.py；这里只保留组装关系。
    路由表用字符串反射（getattr(self, name)），方法名与迁移前完全一致。
    """


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """客户端在请求行/响应前断开连接属正常网络抖动，不打整段 traceback。

    BaseHTTPRequestHandler 内部能捕获的断连已在 _json / _serve_static 里处理；
    但 socketserver 在 process_request_thread 里抛出的 ConnectionResetError 等
    会走 handle_error 打印到控制台（面板 error.log 会被刷屏）。这里只静默
    这几类无害异常，其它异常仍交给父类完整输出。
    """

    _QUIET_ERRORS = (ConnectionResetError, ConnectionAbortedError,
                     BrokenPipeError, TimeoutError)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, self._QUIET_ERRORS):
            return
        super().handle_error(request, client_address)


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


def _run_auth_boot(cfg, host, mode):
    """启动时鉴权初始化：按 BILI_DL_AUTH 模式决定是否启用并处理凭据。"""
    if mode == "on" or (mode == "auto" and not _is_loopback_host(host)):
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
            print("        cd <程序目录> && python3 -c \"from blbl import db;c=db.load_user_config();"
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
        STATE.AUTH_ENABLED = True
        if mode == "on" and _is_loopback_host(host):
            print(f"[安全] 已按 BILI_DL_AUTH=on 对回环监听 {host}:{STATE.PORT} 强制启用账号密码登录（反代部署应如此）。")
        else:
            print(f"[安全] 正在监听非回环地址 {host}:{STATE.PORT}，已启用账号密码登录。")
        print(f"       浏览器：打开站点后用账号/口令登录（账号 {_lu}；口令为你设置的那一个，库里只存 PBKDF2 哈希，无法反查）。")
        print("       脚本/CLI：请求头带 X-Access-Token 或查询串 ?token=，令牌由账号与库内口令哈希派生。")
        if _lp == DEFAULT_LOGIN_PASSWORD:
            print("[安全] 当前口令仍是默认值 admin，公网部署请立刻在「设置 → 修改密码」里改掉。")
        return True
    if mode == "off":
        print(f"[安全] 已按 BILI_DL_AUTH=off 关闭鉴权（{host}:{STATE.PORT}）。仅限完全可信的内网使用。")
    return False


def main():
    # LIVEREC 必须在这里声明为 global：否则 `LIVEREC = liverecord.LiveRecorder(...)`
    # 只会创建一个 main() 的局部变量，模块级那个仍是 None ——
    # 表现为所有 /api/live/* 接口都返回「直播录制模块未初始化」。

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    # 初始化下载历史数据库（SQLite），首次运行自动建表 + 迁移
    db.init_db()
    try:
        # 本地转存暂存目录：启动清掉上次进程遗留，后台线程定期清理超时孤儿目录
        LOCAL_RELAY.cleanup_startup()
        LOCAL_RELAY.start_gc()
    except Exception as _e:
        _logger.warning("[本地暂存] 初始化清理失败：%s", _e)
    cfg = load_config()
    # 根据配置初始化 TLS 校验开关（默认 insecure_tls=true → 不校验，兼容代理/抓包）
    bilibili.VERIFY_SSL = not cfg.get("insecure_tls", False)
    # 全局 HTTP 代理：BilibiliAPI 构造时默认读取（搜索/动态/直播/预检/扫码等统一生效）
    bilibili.set_proxy(cfg.get("proxy", ""))
    # 端口：env BILI_DL_PORT > config["port"] > 8000
    STATE.PORT, port_src = _resolve_port(cfg)
    # 监听地址：优先用环境变量 BIND_HOST（compose 中设为 0.0.0.0，供同网络 Caddy 反代）；
    # 未设置时回落配置 host，再回落 127.0.0.1（本地开发默认只监听本机，安全）
    _env_host = (os.environ.get("BIND_HOST") or "").strip()
    host = _env_host or cfg.get("host") or "127.0.0.1"
    STATE.EFFECTIVE_HOST = host
    STATE.EFFECTIVE_HOST_FROM_ENV = bool(_env_host)
    # 库内 host 与实际生效值不一致时明确告警：这是最容易让人怀疑「配置没保存」的地方
    if str(cfg.get("host") or "127.0.0.1") != host:
        print(f"[配置] 库内 host={cfg.get('host')!r} 未生效，实际按环境变量 BIND_HOST={host} 监听"
              f"（host 不参与热更新，也不在可写键内）。")
    # 云端同步：后台线程，默认 disabled（库内 sync_config 的 enabled=true 才真正上传）
    STATE.SYNC = cloudsync.CloudSync(BASE_DIR, _sync_download_roots, db,
                                heavy_io_getter=get_heavy_io_semaphore)
    STATE.SYNC.start()
    # 直播录制器：配置读写都走 load_config，与其它模块口径一致
    STATE.LIVEREC = liverecord.LiveRecorder(BASE_DIR, load_config, db)
    try:
        server = _QuietThreadingHTTPServer((host, STATE.PORT), Handler)
    except OSError as e:
        print(f"[启动失败] 无法监听 {host}:{STATE.PORT} — {e}")
        print("  端口被占用时可用环境变量 BILI_DL_PORT 或配置里的 port 换一个。")
        raise SystemExit(1)
    # 以真实绑定端口回填（port=0 或绑定异常时也能拿到正确值，供内部自调用使用）
    STATE.PORT = server.server_address[1]
    # 鉴权开关：默认仍按监听地址推断（回环=本机开发，不设门）；反代
    # 场景必须用 BILI_DL_AUTH=on 显式打开 —— 反代后应用只看到 127.0.0.1，
    # 靠地址推断会把公网访客当成"本机"，等于没有登录门。
    _mode = _auth_mode()
    _want_auth = _run_auth_boot(cfg, host, _mode)
    print("=" * 50)
    print("  B站下载器 已启动！")
    print(f"  浏览器打开: http://localhost:{STATE.PORT}  (端口来源: {port_src})")
    print(f"  下载目录:   {get_download_base()}")
    print("  按 Ctrl+C 停止服务器")
    print("=" * 50)
    # 启动定时检查调度器（若配置启用）
    start_auto_scheduler()
    # 独立直播检测定时器：不依赖「定时检查」开关，只要录播总开关打开
    # 且 UP 标了「录播」，开播后最多 90 秒内自动开录。
    try:
        if STATE.LIVEREC is not None:
            STATE.LIVEREC.start_scheduler()
    except Exception as _e:
        _logger.warning("[直播] 启动直播检测定时器失败：%s", _e)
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
        if STATE.LIVEREC is not None:
            try:
                STATE.LIVEREC.stop_scheduler()
            except Exception:
                pass
        if STATE.SYNC is not None:
            try:
                STATE.SYNC.stop()
            except Exception:
                pass
        try:
            LOCAL_RELAY.stop_gc()
        except Exception:
            pass
        # 录制进程必须先收尾：它们各自跑着 ffmpeg，进程被杀会留下没有文件尾的
        # flv（无法 seek、duration=0）。shutdown 会给每个 ffmpeg 发 q 并等它退出。
        if STATE.LIVEREC is not None:
            try:
                STATE.LIVEREC.shutdown()
            except Exception:
                pass
        if _LOCAL_EXECUTOR is not None:
            _LOCAL_EXECUTOR.shutdown(wait=False)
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


# ========================================================
# mixin 依赖绑定（拆分后的注入点）
# ========================================================
# 各 web/*.py mixin 的方法体直接引用本模块的顶层名字（STATE、_logger 等）。
# 它们不能 import server（循环导入），所以在模块顶层对象全部定义完之后，
# 把命名空间注入进去。必须位于 main() 之前、所有顶层定义之后。
_sync_mixin.bind(globals())
_live_mixin.bind(globals())
_qr_mixin.bind(globals())
_auto_mixin.bind(globals())
_misc_mixin.bind(globals())
_history_mixin.bind(globals())
_config_mixin.bind(globals())
_download_mixin.bind(globals())
_auth_mixin.bind(globals())
_bili_query_mixin.bind(globals())
_autodl_mod.bind(globals())
_auth_core.bind(globals())


if __name__ == "__main__":
    main()
