"""
bilibili.py - B站 API 封装 + 下载逻辑
=====================================
这个文件负责和B站服务器通信，包括：
  1. WBI 签名（B站 API 的安全验证，不签名会报错）
  2. 获取UP主信息、视频列表、动态列表
  3. 下载视频（DASH格式，用FFmpeg合并音视频）
  4. 下载图文动态（图片+文字）
"""

import os
import re
import json
import time
import uuid
import hashlib
import logging
import threading
import subprocess
import urllib.parse
import tempfile
import shutil

from curl_cffi import requests, CurlOpt

# ========================================================
# 全局状态
# ========================================================

# TLS 证书校验开关：默认 False（不校验，兼容代理/抓包/部分网络环境）。
# 在不受信任的网络上建议置为 True（通过 server 配置 insecure_tls=false 控制）。
VERIFY_SSL = False

# ffmpeg 转码/合并超时（秒）。原先写死 600 秒：低配机器合并大文件、或源站
# 限速时会被硬杀，表现成一句模糊的「合并失败」。改为可配置（库内 ffmpeg_timeout），
# 由 server 在每次任务开始前 set_ffmpeg_timeout() 同步。
FFMPEG_TIMEOUT = 600


def set_ffmpeg_timeout(seconds):
    """设置 ffmpeg 超时秒数，夹到 [60, 7200] 之间。返回实际生效值。"""
    global FFMPEG_TIMEOUT
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return FFMPEG_TIMEOUT
    FFMPEG_TIMEOUT = max(60, min(7200, value))
    return FFMPEG_TIMEOUT

# 模块级 logger（与 server.py 的 "bili-dl" 同名，日志统一进 logs/server.log）
_logger = logging.getLogger("bili-dl")

# 所有下载任务的状态存在这里，前端可以轮询查询进度
download_tasks = {}
# 保护 download_tasks 的读写锁：下载线程池/Web 线程/自动下载线程/重试定时器
# 都会访问该字典，复合操作（遍历+pop、判阈值+清理、快照）必须持锁，避免
# "dictionary changed size during iteration" 与并发写覆盖。
tasks_lock = threading.Lock()

# WBI 签名密钥（缓存，1小时刷新一次）
_wbi_keys = None
_wbi_keys_time = 0
_wbi_lock = threading.Lock()
# 只允许一个线程去网络拉 WBI key；其余线程立刻降级返回旧值而不是排队等网络。
_wbi_fetch_lock = threading.Lock()

# 分P信息缓存：{bvid: (timestamp, data)}，减少重复请求与被风控风险
_PAGES_CACHE = {}


def _valid_video_file(path, min_bytes=8192):
    """判定「已下载」不能只看存在：0 字节 / 残留截断文件必须视为不存在，否则永远不会被重下。

    阈值取 8192 字节：正常视频（哪怕几秒）都远大于此；明显截断的残片强制重下。
    用 ffprobe/解封装精确校验代价过高且需外部依赖，故以「合理最小体积」作为稳健近似。
    """
    try:
        if not os.path.isfile(path):
            return False
        return os.path.getsize(path) >= min_bytes
    except OSError:
        return False

def _free_bytes(path):
    """返回 path 所在文件系统的可用字节数；取不到时返回 None（不阻断下载）。"""
    try:
        probe = path
        # 目标可能还没创建：往上找到第一个存在的祖先目录再问
        while probe and not os.path.exists(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        return shutil.disk_usage(probe or ".").free
    except OSError:
        return None


def _ensure_disk_space(path, need_bytes, task_id=None):
    """下载前预检磁盘空间：不够就立刻失败，避免下到一半才报错留一地残片。

    need_bytes 为 None / 0 或查询失败时直接放行 —— 宁可少拦一次，也不要因为
    文件系统不支持 statvfs 就把正常下载误判为失败。
    """
    if not need_bytes or need_bytes <= 0:
        return
    free = _free_bytes(path)
    if free is None:
        return
    # 留 64MB 余量给分段写入、封面、ffmpeg 合并产生的中转文件
    if free < need_bytes + 64 * 1024 * 1024:
        msg = (
            "磁盘空间不足：需要约 %.1f MB，当前仅剩 %.1f MB，已中止下载"
            % (need_bytes / 1048576.0, free / 1048576.0)
        )
        if task_id:
            update_task(task_id, "failed", 0, msg)
        raise Exception(msg)


# 浏览器伪装头（B站会检查这些，缺了就拒绝请求）
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

# WBI 混淆表 —— B站前端源码里的一组固定数字，用于打乱密钥顺序
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


# ========================================================
# 辅助函数
# ========================================================
# 项目内置 ffmpeg 目录（Windows 单机版自带）；本分支没有该目录时，
# 由下面的 find_ffmpeg() 经 PATH 回退到系统 ffmpeg，功能不受影响。
# 服务器版走 PATH 里的 ffmpeg；这里的回退目录相对【程序根目录】，
# 因为本文件已在 blbl/ 包内，直接取 __file__ 会少算一层。
_FFMPEG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ffmpeg")
_FFMPEG_PATH = os.path.join(_FFMPEG_DIR, "ffmpeg.exe")


def find_ffmpeg():
    """返回 FFmpeg 可执行文件路径，找不到返回 None。

    查找顺序（服务器上系统包管理器不一定装得上 ffmpeg，故支持手工放置）：
      1. 环境变量 BILI_DL_FFMPEG —— 指向任意位置的 ffmpeg，优先级最高
      2. 项目内 ffmpeg/ffmpeg.exe（Windows 单机版自带）
      3. 项目内 ffmpeg/ffmpeg    （Linux 静态包，手工放置）
      4. 系统 PATH 中的 ffmpeg   （apt/yum 安装）
    """
    for p in (
        (os.environ.get("BILI_DL_FFMPEG") or "").strip(),
        _FFMPEG_PATH,
        os.path.join(_FFMPEG_DIR, "ffmpeg"),
        os.path.join(_FFMPEG_DIR, "ffmpeg-static"),
    ):
        if p and os.path.isfile(p):
            return p
    # 跨平台回退：Linux/macOS 等环境使用系统 ffmpeg
    sys_ff = shutil.which("ffmpeg")
    return sys_ff or None


# Windows 保留设备名（用作文件名/目录名会直接触发 [WinError 123]）
_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


def _sort_cdn_urls(urls):
    """按 CDN 节点可达性排序候选下载地址。

    B站 playurl 每个流会返回多个候选地址（baseUrl + backupUrl）。
    - `upos-*` 节点走标准端口(80/443)，家庭网络/防火墙通常放行 -> 优先；
    - `mcdn*` 节点走非标准端口(8082/8084)，家庭网络常被拦截 -> 垫后。
    这样遇到 mcdn 连不上的情况时，会优先用 upos 源，连不上再回退到 mcdn。
    """
    def score(u):
        try:
            host = u.split("//", 1)[1].split("/", 1)[0].lower()
        except Exception:
            host = u.lower()
        if host.startswith("upos"):
            return 0
        if "mcdn" in host:
            return 2
        return 1
    return sorted(urls, key=score)


def _is_conn_error(e):
    """判断是否为网络层连接/超时类错误（可换源重试）；
    鉴权/风控/文件类错误则不重试直接抛出。"""
    msg = str(e)
    patterns = (
        "curl: (7)", "curl: (28)", "Could not connect", "Connection refused",
        "ConnectionError", "ConnectTimeout", "ReadTimeout", "timed out",
        "Failed to connect",
        # HTTP/2 流被服务端/代理中途重置，以及其它传输层错误（间歇性，可重试）
        "curl: (92)", "INTERNAL_ERROR", "HTTP/2",
        "curl: (18)", "curl: (56)", "connection reset", "reset by peer",
    )
    return any(p in msg for p in patterns)


def _classify_error(e):
    """把下载异常归类成 (error_code, friendly_reason)。
    error_code: 简短错误码，用于前端徽章展示（如 CURL 7 / HTTP 403 / WIN 123 / BILI -352）。
    friendly_reason: 给用户看的中文原因（不含整坨堆栈/URL）。
    原始异常文本由调用方存到 task['error_detail'] 供 hover 查看。
    """
    msg = str(e)
    # 0) 风控验证页（200 + HTML）：必须在下面「HTTP 状态码」之前判掉。
    # 它的文案里含 status=200，若先走到通用分支会被归成 "HTTP 200" ——
    # 既不在可重试集合里，理由也变成没意义的「HTTP 错误 (200)」。
    if "响应不是 JSON" in msg:
        return "BLOCKED_HTML", "B站 返回了风控验证页（非 JSON 响应），请稍后重试或更换网络/代理"
    # 1) curl 传输错误码：curl: (N)
    m = re.search(r"curl:\s*\((\d+)\)", msg)
    if m:
        n = m.group(1)
        cur_map = {
            "7": "下载源连接被拒绝（CDN 节点不可达，多为 mcdn:8082 被网络/防火墙拦截）",
            "28": "连接超时（网络较慢或 CDN 节点响应慢）",
            "92": "HTTP/2 流被重置（多线程分段下载时服务端中断）",
            "18": "传输被提前关闭（文件不完整）",
            "35": "SSL/TLS 握手失败",
            "56": "接收数据失败（连接被对端重置）",
            "6": "无法解析域名（DNS 失败）",
        }
        reason = cur_map.get(n, f"curl 传输错误 ({n})")
        return f"CURL {n}", reason
    # 2) Windows 系统错误码：[WinError NNN]
    m = re.search(r"\[WinError\s*(\d+)\]", msg)
    if m:
        n = m.group(1)
        win_map = {
            "123": "文件名/目录名含非法字符（如换行、/、: 等）",
            "2": "文件或目录不存在（路径错误或并发写冲突）",
            "32": "文件被占用（可能被其它程序打开）",
            "5": "拒绝访问（权限不足）",
        }
        reason = win_map.get(n, f"Windows 系统错误 ({n})")
        return f"WIN {n}", reason
    # 3) HTTP 状态码：HTTP 403 / 403 Forbidden / HTTPError: 403 / status=403
    m = re.search(r"(?:HTTP|HTTPError)[^\d]*(\d{3})", msg) or re.search(r"status[=:\s]+(\d{3})", msg)
    if m:
        n = m.group(1)
        http_map = {
            "403": "无权限：视频需大会员 / SESSDATA 失效 / 区域限制",
            "404": "资源不存在（视频可能已下架或地址失效）",
            "412": "请求被 B站 拦截（风控 / 请求过于频繁）",
            "452": "版权限制，禁止下载",
            "480": "未登录或登录态失效",
            "500": "B站 服务器内部错误，请稍后重试",
            "502": "网关错误（CDN 节点异常）",
            "503": "服务不可用（CDN 限流）",
        }
        reason = http_map.get(n, f"HTTP 错误 ({n})")
        return f"HTTP {n}", reason
    # 4) B站 业务码：{"code": -352} / code: -352 / -352 等
    m = re.search(r"code[\"'\s:=:]+(-?\d+)", msg)
    if m:
        n = m.group(1)
        bili_map = {
            "-101": "未登录（SESSDATA 缺失或过期）",
            "-352": "风控拦截（请求被 B站 判定为异常）",
            "-412": "请求被风控拦截（频率过高，请稍后重试）",
            "-403": "访问被拒绝（可能需要大会员 / 区域限制）",
            "-404": "资源不存在",
            "-509": "请求过于频繁，请稍后重试",
            "-799": "请求过于频繁，请稍后重试",
        }
        if n in bili_map:
            return f"BILI {n}", bili_map[n]
    # 5) 已知关键字兜底
    low = msg.lower()
    if "timed out" in low or "timeout" in low:
        return "TIMEOUT", "请求超时（网络较慢或 CDN 不稳定）"
    if "could not connect" in low or "connection refused" in low:
        return "CONN", "连接被拒绝（CDN 节点不可达）"
    if "no such file" in low or "视频流文件不存在" in msg:
        return "FS", "文件/路径不存在（并发写冲突或路径非法）"
    if "ffmpeg" in low:
        return "FFMPEG", "音视频合并失败（FFmpeg 报错）"
    if "命名模板渲染失败" in msg:
        return "TEMPLATE", "命名模板渲染失败（模板语法错误）"
    if "超过设置上限" in msg or "所有分P均超过" in msg:
        return "SKIP_DUR", "已跳过：超过时长上限设置"
    if "大会员" in msg or "付费" in msg:
        return "PAY", "视频需大会员 / 付费专享"
    # 6) 业务流程类文案（download_video / download_dynamic 抛出的已知业务异常）
    if "缺少BV号" in msg:
        return "NOBVID", "视频动态缺少BV号（动态数据异常，无法下载）"
    if "没有可用的视频流" in msg:
        return "NOSTREAM", "没有可用的视频流（可能需要登录或视频受限）"
    # 注意顺序：必须排在下面「没有可下载的分P」之前。新文案以该串开头，
    # 若放在后面就会被通用分支吃掉，永远走不到。
    if "个分P缺少 cid" in msg:
        return "NOPAGE", "视频信息不完整（分P缺少 cid），未下载任何内容"
    if "没有下载到任何分P" in msg:
        return "NOPAGE", "没有下载到任何分P（全部被跳过或已失效）"
    if "没有可下载的分P" in msg:
        return "NOPAGE", "没有可下载的分P"
    if "未找到第" in msg and "集" in msg:
        return "NOPAGE", "指定的分P不存在（页码超出范围）"
    if "未找到前" in msg and "集内容" in msg:
        return "NOPAGE", "max_pages 上限内无可下载内容"
    if "暂不支持下载此类型动态" in msg:
        return "BADTYPE", "暂不支持下载此类型动态"
    if "无法获取下载地址" in msg:
        return "NOURL", "无法获取下载地址（可能需要登录B站）"
    return "UNKNOWN", "未知下载错误"


def sanitize_filename(name):
    """清理文件名/目录名，去掉 Windows 不允许的字符，避免 [WinError 123]。

    处理范围：
    - 控制字符 0x00-0x1F：含换行 \\n、回车 \\r、制表符 \\t、空字符等。
      这些是不可见字符，但 Windows 路径一律拒绝（图文/动态标题常带 \\n）。
    - 文件名非法字符（半角）：\\ / : * ? " < > |
    - 全角标点（网盘常拒、Windows 允许）：： ？ ＊ ＂ ＇ ＜ ＞ ｜ ＼ ／
    - 额外符号（OneDrive 等会拒）：# % &
    - 全角空格（　）与不间断空格（\\xa0）：部分同步盘按空白处理会异常
    - 每个路径段尾部的 '.' 和空格（Windows 不允许名称以 . 或空格结尾）
    - 保留设备名（CON/PRN/AUX/NUL/COM1..9/LPT1..9）加后缀避免冲突
    """
    name = str(name)
    # 1) 控制字符 + 全角空格/不间断空格 -> 下划线
    name = re.sub(r"[\x00-\x1f\u3000\xa0]", "_", name)
    # 2) 文件名非法字符（半角 + 全角标点 + #%&）-> 下划线
    name = re.sub(r'[\\/:*?"<>|#%&：？＊＂＇＜＞｜＼／]', "_", name)
    # 3) 逐路径段清理尾部 '.'/空格，并防护保留设备名
    out_parts = []
    for p in name.split("/"):
        p = p.rstrip(". ").strip()
        if not p:
            p = "_"
        base = p.split(".")[0].upper()
        if base in _RESERVED_NAMES:
            p = p + "_"
        out_parts.append(p)
    name = "/".join(out_parts)
    return name.strip("/")[:100]  # 限制长度，避免路径太长


# 画质代码 → 标签：**唯一数据源**，顺序即请求播放地址时的降级顺序（高 → 低）。
# 以前 QN_LABEL 与 get_play_url 里的 DASH_QNS 各写一份，改一处漏一处会导致
# 「标签显示了 1080P60 但实际只请求了 720P」这类隐性错位；现统一从这里派生。
QN_TABLE = (
    (127, "最高画质"),
    (120, "4K"),
    (116, "1080P60"),
    (112, "1080P+"),
    (80, "1080P"),
    (64, "720P"),
    (32, "480P"),
    (16, "360P"),
)
QN_LABEL = dict(QN_TABLE)
# 降级请求顺序：高画质 → 低画质（get_play_url 使用）
DASH_QNS = [qn for qn, _ in QN_TABLE]


def _looks_like_real_name(name):
    """判断抓来的 UP 主名是否像个人名，滤掉 B 站空模板页的页面文案。

    UID 不存在时 space.bilibili.com 返回的是 200 + 一张空模板页，<title> 内层是
        "的个人空间-个人主页-哔哩哔哩视频"
    名字为空，正则 `^(.*?)的个人空间` 的捕获组就是空串——这是要拦的主要情形。
    但只靠「非空」还不够：不同页面骨架下捕获组可能吃到标签或固定文案，
    所以再挡一次 HTML 结构字符与模板后缀。黑名单刻意只管结构性垃圾，
    不含 bilibili/哔哩哔哩 这类词——真有 UP 主就叫这种名字。
    """
    if not name:
        return False
    name = name.strip()
    if not name:
        return False
    # 真名字不会含 HTML 结构字符；含了说明已经把标签吃进来了
    if any(ch in name for ch in "<>\"'\n\r\t"):
        return False
    # 空模板页的固定后缀整段漏出来
    for kw in ("的个人空间", "个人主页", "meta ", "content="):
        if kw in name:
            return False
    return True


def _resolve_quality_label(play_data, chosen_id):
    """把清晰度 id 解析成可读标签：优先用 B站官方描述(accept_description)，
    其次 QN_LABEL，最后 {id}P 兜底。保证绝不返回空字符串，避免前端画质标签缺失。"""
    if chosen_id:
        _pd = play_data or {}
        aq = _pd.get("accept_quality") or []
        ad = _pd.get("accept_description") or []
        try:
            idx = aq.index(chosen_id)
            if 0 <= idx < len(ad) and ad[idx]:
                return str(ad[idx])
        except Exception:
            pass
        if chosen_id in QN_LABEL:
            return QN_LABEL[chosen_id]
        return f"{chosen_id}P"
    return ""


def _qn_label_from_play(play_data):
    """从播放地址数据里提取清晰度标签（用于任务面板显示）。"""
    if "dash" in play_data:
        _videos = play_data["dash"].get("video", [])
        if _videos:
            _vid = max(_videos, key=lambda x: x.get("id", 0))
            return _resolve_quality_label(play_data, _vid.get("id", 0))
    elif "durl" in play_data:
        # FLV/durl 分支：优先按官方描述解析实际画质，其次按 qn 查表，兜底 FLV
        _q = play_data.get("qn")
        if _q is None:
            _durls = play_data.get("durl") or []
            if _durls:
                _q = _durls[0].get("qn")
        label = _resolve_quality_label(play_data, _q) if _q is not None else ""
        return label or QN_LABEL.get(_q, "FLV")
    return ""


def _redact_error_text(text):
    """脱敏错误文案：剔除 URL/敏感 query 参数，避免签名链接写进 error_detail。"""
    text = str(text)
    # 抹掉整条 URL（签名 URL 常带鉴权 query，直接整条移除最稳妥）
    text = re.sub(r"https?://\S+", "<URL>", text)
    # 单独兜住残留的敏感参数（如裸 query 或日志片段）
    for key in ("SESSDATA", "buvid3", "buvid4", "buvid", "bili_jct", "DedeUserID",
                "access_key", "refresh_token", "wts", "w_rid"):
        text = re.sub(key + r"=[^&\s\)\]\}']+", key + "=<REDACTED>", text, flags=re.I)
    return text[:500]


def update_task(task_id, status, progress, message, quality=None,
                title=None, upname=None, task_type=None, params=None,
                error_code=None, error_detail=None, file_path=None):
    """更新下载任务状态，前端通过轮询 /api/status 来获取这些信息。
    所有扩展字段（quality/title/upname/task_type/params/error_code/error_detail/file_path）为
    None 时保留原有值（保留式更新），让下载全过程不丢失元信息。"""
    if task_id:
        with tasks_lock:
            t = download_tasks.get(task_id, {})
            t["status"] = status
            t["progress"] = progress
            t["message"] = message
            _now = time.time()
            t["time"] = _now
            # created_at 只在首次创建时写入，之后一律不覆盖。
            # 前端排序必须用它（而不是 time）：time 每次进度更新都会变，
            # 拿它排序会让同组任务的位置每轮轮询都跳动，视觉上就是「列表闪烁」。
            if "created_at" not in t:
                t["created_at"] = _now
            # _v：单调递增的版本号，供 /api/status 增量下发使用。
            # 客户端记住上次拿到的 _v，下次只要 _v 更大的任务 —— 150 个任务里
            # 通常只有 1~2 个在变，能省掉 98% 的 JSON 序列化与传输。
            t["_v"] = int(t.get("_v") or 0) + 1
            if quality is not None:
                t["quality"] = quality
            if error_code is not None:
                t["error_code"] = error_code
            if error_detail is not None:
                t["error_detail"] = error_detail
            if title is not None:
                t["title"] = title
            if upname is not None:
                t["upname"] = upname
            if task_type is not None:
                t["type"] = task_type
            if params is not None:
                t["params"] = params
            if file_path is not None:
                t["file_path"] = file_path
            download_tasks[task_id] = t


# ========================================================
# 任务状态访问层
#   server.py 统一通过这些函数读写 download_tasks，不再到处 dict(download_tasks)
#   或持锁遍历。好处：快照永远剔除敏感字段（params 里带 cookie 和完整动态 JSON）、
#   字段集合只有一处定义，前端/重试/清理三处不会各写一份。
# ========================================================
# 允许下发给前端的任务字段（params 故意不在列：里面有 SESSDATA 和整包动态数据）
TASK_PUBLIC_FIELDS = (
    "status", "progress", "message", "time", "title", "upname", "type",
    "quality", "error_code", "error_detail", "file_path", "retry", "created_at", "_v",
)

# 未结束的任务状态（用于并发去重 / 面板判定）
TASK_ACTIVE_STATUS = ("queued", "downloading", "merging", "cancelling", "retrying")


def get_task(task_id):
    """取一条任务的浅拷贝。"""
    with tasks_lock:
        t = download_tasks.get(task_id)
        if not t:
            return None
        return dict(t)


def snapshot_tasks(public=True):
    """返回全部任务快照。

    public=True（默认）：只保留 TASK_PUBLIC_FIELDS，剔除 params（含 cookie）等敏感数据，
    供 /api/status 直接下发；public=False：内部使用，返回完整深拷贝。
    """
    with tasks_lock:
        items = [(tid, dict(t)) for tid, t in download_tasks.items()]
    if not public:
        return {tid: t for tid, t in items}
    out = {}
    for tid, t in items:
        view = {k: t[k] for k in TASK_PUBLIC_FIELDS if k in t}
        view.setdefault("status", "")
        view.setdefault("progress", 0)
        out[tid] = view
    return out


def snapshot_tasks_incremental(since_versions):
    """增量任务快照：只返回版本号比客户端已知值更大的任务。

    since_versions: {task_id: 客户端已知的 _v}
    返回 (changed, removed, next_versions)：
      changed       仅包含有变化的公开字段
      removed       客户端有、服务端已没有的 task_id 列表
      next_versions 全量 {task_id: _v}，客户端直接整体替换本地版本表

    目的：150 个任务、1.5 秒一轮时，全量下发是 61KB/轮 ≈ 143MB/小时。
    实际通常只有 1~2 个任务在变，增量后每轮只有几百字节。
    """
    try:
        since_versions = since_versions or {}
    except Exception:
        since_versions = {}
    with tasks_lock:
        now_ids = {}
        changed = {}
        for tid, t in download_tasks.items():
            v = int(t.get("_v") or 0)
            now_ids[tid] = v
            prev = since_versions.get(tid)
            try:
                prev_v = int(prev) if prev is not None else -1
            except (TypeError, ValueError):
                prev_v = -1
            if prev_v < 0 or v > prev_v:
                view = {k: t[k] for k in TASK_PUBLIC_FIELDS if k in t}
                view.setdefault("status", "")
                view.setdefault("progress", 0)
                view["_v"] = v
                changed[tid] = view
    removed = [tid for tid in since_versions.keys() if tid not in now_ids]
    return changed, removed, now_ids


def cleanup_finished_tasks(max_total=150, keep=50):
    """任务数超过 max_total 时，删掉最旧的已结束任务，只保留最近 keep 条。

    只清理 done/error/cancelled，绝不动未结束的任务（原实现同样如此）。
    顺手清掉这些任务在 _cancel_tasks 里的残留标记：任务都被删了，
    取消标记再留着就是纯泄漏（该集合只增不减，长期运行会缓慢堆积）。
    """
    with tasks_lock:
        if len(download_tasks) <= max_total:
            return 0
        finished = [(tid, t) for tid, t in download_tasks.items()
                    if t.get("status") in ("done", "error", "cancelled")]
        finished.sort(key=lambda kv: kv[1].get("time") or 0)
        removed = 0
        for tid, _ in finished[:max(0, len(finished) - keep)]:
            download_tasks.pop(tid, None)
            _cancel_tasks.discard(tid)   # 同步清理取消标记，防集合泄漏
            removed += 1
        return removed


# ========================================================
# 下载取消机制
#   服务端 /api/download/cancel 往 _cancel_tasks 标记；
#   下载循环定期检查，一旦命中即抛 DownloadCancelled 中断。
# ========================================================
_cancel_tasks = set()


class DownloadCancelled(Exception):
    """下载被用户取消时抛出，由 server.run 捕获后标记为 cancelled。"""
    pass


def cancel_task(task_id):
    if task_id:
        _cancel_tasks.add(task_id)


def is_cancelled(task_id):
    return bool(task_id) and task_id in _cancel_tasks


def clear_cancel(task_id):
    if task_id:
        _cancel_tasks.discard(task_id)


def render_template(template, variables):
    """渲染下载命名模板。支持：
    - 裸变量名：avTitle, UpName, bvid, qn, pubdate, pubtime, dynamicId, dynType
    - 条件替换：(:变量名 默认值) —— 变量为空时用默认值（默认值可含/，如 视频/:avTitle）
    - / 或 \\ 作为子文件夹分隔符
    示例：UpName/avTitle → {UpName}/{avTitle}.mp4
    空模板 → 默认「视频/avTitle」
    """
    import re as _re
    if not template or not template.strip():
        template = "视频/avTitle"
    # 变量值（来自B站标题/bvid/UP名等）里可能含 Windows 文件名非法字符：
    # 例如标题「【(G)I-DLE】[M/V] - 'TOMBOY'」里的 "/" 会被误导成子文件夹
    # 分隔符造成多建目录；标题里的 ":" "*" "?" 等虽不造目录，但进入最终文件名
    # 会让 Windows 拒绝创建文件(WinError 123)。故替换进模板前先把值里的这些
    # 字符都换成 "_" —— 与 BilibiliDown 思路一致：变量值层清理完整非法集。
    # 清理范围对齐 sanitize_filename：控制字符 + 全角空格/不间断空格 + 半角非法集
    # + 全角标点（：？＊＂＇＜＞｜＼／）+ # % &（网盘安全命名，避免上传失败）。
    # 模板字面量里的 / \（用户设计的子文件夹结构）不受影响，仍作分隔符。
    def _safe_val(v):
        s = str(v) if v is not None else ""
        s = _re.sub(r"[\x00-\x1f\u3000\xa0]", "_", s)
        s = _re.sub(r'[\\/:*?"<>|#%&：？＊＂＇＜＞｜＼／]', "_", s)
        # 方案二：命名模板变量层把 emoji 替换为字面符号 [emoji]
        # （仅影响进入文件名/目录名的变量值；用户名/收藏夹名目录前缀走 sanitize_filename，不受影响）
        # 注意：心形符号由 U+2764 + U+FE0F 两个码点组成，必须「基础字符 + 跟随修饰符(VS16/ZWJ/肤色)」
        # 整体匹配一次替换为一个 [emoji]，否则变体选择符会被当成第二个 emoji
        s = _re.sub(
            r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2190-\u21FF\u2B00-\u2BFF][\uFE0F\u200D\U0001F3FB-\U0001F3FF]*",
            "[emoji]", s)
        # 清理孤立的变体选择符 / 零宽连接符（前面没有基础 emoji、单独出现的情况）
        s = _re.sub(r"[\uFE0F\u200D]", "", s)
        return s
    # 单遍 re.sub + 单词边界，避免旧循环 replace 导致标题中的变量子串被二次替换
    _token_re = _re.compile(
        r'\(:(\w+)\s+(.+?)\)'                                       # 条件替换 (:var 默认)
        r'|(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])'  # 裸变量名(单词边界)
    )
    def _repl(m):
        if m.group(1):  # 条件替换分支
            var = m.group(1).strip()
            default = m.group(2).strip()
            val = variables.get(var, "")
            # 默认值里的 / 保留（作者设计的子文件夹结构），仅变量实际值做清理
            return _safe_val(val) if val else str(default)
        name = m.group(3)  # 裸变量名分支
        if name in variables:
            return _safe_val(variables[name])
        return name  # 未识别的标识符原样保留
    template = _token_re.sub(_repl, template)
    # 标准化路径分隔符
    template = template.replace("\\", "/").strip("/")
    # 清理每段路径中的非法文件名字符
    parts = template.split("/")
    safe = [sanitize_filename(p) for p in parts if p.strip()]
    return "/".join(safe) if safe else sanitize_filename(variables.get("avTitle", "video"))


# ========================================================
# BilibiliAPI —— 核心类
# ========================================================

class BilibiliAPI:
    """B站 API 封装类。每个实例可以带不同的 cookie（SESSDATA）。"""

    def __init__(self, sessdata="", proxy="", speed_limit=0):
        """
        sessdata: B站 SESSDATA cookie 值
        proxy: HTTP 代理地址，如 http://127.0.0.1:7890
        speed_limit: 下载限速（KB/s），0=不限速；限速时自动降为单线程
        """
        if sessdata:
            sessdata = urllib.parse.unquote(sessdata)
        self.sessdata = sessdata
        self.speed_limit = max(0, int(speed_limit or 0))  # KB/s
        # 用 curl_cffi 模拟 Chrome 浏览器 TLS 指纹
        self.session = requests.Session(impersonate="chrome", verify=VERIFY_SSL,
                                          curl_options={CurlOpt.HTTP_VERSION: 2})
        self.session.headers.update(DEFAULT_HEADERS)
        # 代理设置（如配置了 proxy 则生效）
        if proxy and proxy.strip():
            self.session.proxies = {"http": proxy.strip(), "https": proxy.strip()}
        if sessdata:
            self.session.cookies.set("SESSDATA", sessdata, domain=".bilibili.com")
        self._init_fingerprint_cookies()
        if sessdata:
            self._init_login_cookies()

    def _init_fingerprint_cookies(self):
        """获取 buvid3/buvid4 等浏览器指纹 cookie，绕过B站风控"""
        try:
            resp = self.session.get(
                "https://api.bilibili.com/x/frontend/finger/spi", timeout=10, verify=VERIFY_SSL
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                self.session.cookies.set("buvid3", data["data"]["b_3"], domain=".bilibili.com")
                self.session.cookies.set("buvid4", data["data"]["b_4"], domain=".bilibili.com")
        except Exception:
            pass  # 获取失败不阻塞，后续请求可能仍能工作
        # 生成其他辅助 cookie
        self.session.cookies.set("b_lsid", uuid.uuid4().hex[:24].upper(), domain=".bilibili.com")
        self.session.cookies.set("_uuid", str(uuid.uuid4()), domain=".bilibili.com")

    def _init_login_cookies(self):
        """从 nav 接口提取完整登录 Cookie（DedeUserID 等），提高API成功率"""
        try:
            resp = self.session.get(
                "https://api.bilibili.com/x/web-interface/nav", timeout=10, verify=VERIFY_SSL
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                d = data["data"]
                mid = str(d.get("mid", ""))
                if mid:
                    self.session.cookies.set("DedeUserID", mid, domain=".bilibili.com")
                    self.session.cookies.set("DedeUserID__ckMd5", d.get("mid_md5", ""), domain=".bilibili.com")
                    self.session.cookies.set("sid", mid, domain=".bilibili.com")
                # 刷新WBI密钥缓存（持锁，与 _get_wbi_keys 互斥）
                global _wbi_keys, _wbi_keys_time
                if d.get("wbi_img"):
                    wbi = d["wbi_img"]
                    img_key = wbi["img_url"].rsplit("/", 1)[1].split(".")[0]
                    sub_key = wbi["sub_url"].rsplit("/", 1)[1].split(".")[0]
                    with _wbi_lock:
                        _wbi_keys = (img_key, sub_key)
                        _wbi_keys_time = time.time()
        except Exception:
            pass  # 失败不阻塞

    # -------------------- WBI 签名 --------------------

    def _get_wbi_keys(self):
        """从B站获取 WBI 签名密钥（缓存1小时，不用每次请求都拿）。

        网络请求绝不能放在 _wbi_lock 里：nav 接口超时是 10 秒，浏览器同时轮询
        status/history/auto-log 等 5 个接口，每个都要签名，一旦 key 过期，
        5 个请求会排队逐个去拉 key（10s × 5 = 50s），把整个服务堵成 nginx
        60s 超时。改为：
          - 快路径：锁内只读内存缓存，命中就用，不碰网络；
          - 慢路径：只让抢到 _wbi_fetch_lock 的那个线程去拉 key，
            其余线程立刻拿旧值返回（旧 key 通常仍可签名），绝不排队等网络。
        """
        global _wbi_keys, _wbi_keys_time
        with _wbi_lock:
            if _wbi_keys is not None and time.time() - _wbi_keys_time < 3600:
                return _wbi_keys
            stale = _wbi_keys          # 过期但仍可用作降级
        # 已有别的线程在拉 key：不等它，直接用旧值（首次则为空 → 降级为不签名）
        if not _wbi_fetch_lock.acquire(blocking=False):
            return stale or ("", "")
        try:
            # 双检：等锁期间可能已被其他线程刷新
            with _wbi_lock:
                if _wbi_keys is not None and time.time() - _wbi_keys_time < 3600:
                    return _wbi_keys
            now = time.time()
            try:
                resp = self.session.get(
                    "https://api.bilibili.com/x/web-interface/nav", timeout=10, verify=VERIFY_SSL
                )
                # 检查是否返回 JSON
                ct = resp.headers.get("content-type", "")
                if "json" not in ct or resp.status_code != 200:
                    raise Exception(f"Nav API 返回异常 (status={resp.status_code})")
                data = resp.json()
                wbi = data["data"]["wbi_img"]
                # img_url 形如 https://.../abc123.png，取最后一段的文件名部分
                img_key = wbi["img_url"].rsplit("/", 1)[1].split(".")[0]
                sub_key = wbi["sub_url"].rsplit("/", 1)[1].split(".")[0]
                with _wbi_lock:
                    _wbi_keys = (img_key, sub_key)
                    _wbi_keys_time = now
                return (img_key, sub_key)
            except Exception:
                # Nav API 失败：绝不写入缓存（旧值保留、时间戳不动），
                # 否则 ("", "") 会被缓存 1 小时导致所有请求静默跳过签名。
                # _sign_wbi 遇到空键会自行降级为不签名，下一次请求立即重试获取 key。
                with _wbi_lock:
                    return _wbi_keys or ("", "")
        finally:
            _wbi_fetch_lock.release()

    def _sign_wbi(self, params):
        """对请求参数做 WBI 签名（很多B站API必须签名才能用）"""
        img_key, sub_key = self._get_wbi_keys()
        if not img_key or not sub_key:
            # WBI 密钥获取失败，返回带时间戳但不签名的参数
            params = dict(params)
            params["wts"] = round(time.time())
            return params
        # 把两个 key 拼起来，用混淆表重排，取前32位
        raw = img_key + sub_key
        mixin_key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
        # 加上当前时间戳
        params = dict(params)
        params["wts"] = round(time.time())
        # 按参数名排序
        params = dict(sorted(params.items()))
        # 过滤特殊字符（B站要求）
        filtered = {}
        for k, v in params.items():
            filtered[k] = re.sub(r"[ !'()*]", "", str(v))
        # 计算 w_rid（签名值）
        query = urllib.parse.urlencode(filtered)
        w_rid = hashlib.md5((query + mixin_key).encode()).hexdigest()
        filtered["w_rid"] = w_rid
        return filtered

    @staticmethod
    def _friendly_error(data, action):
        """把B站错误码翻译成用户能看懂的提示"""
        code = data.get("code", -1)
        msg = data.get("message", "未知错误")
        hints = {
            -352: "（B站风控拦截，请设置Cookie或在浏览器中操作）",
            -403: "（权限不足，请设置Cookie后重试）",
            -412: "（请求被拦截，请稍后再试或设置Cookie）",
            -799: "（请求过于频繁，请稍后再试）",
            -101: "（账号未登录，请在右上角设置Cookie）",
        }
        hint = hints.get(code, "")
        return f"{action}失败: {msg} {hint}"

    def _api_get(self, url, params=None, extra_headers=None):
        """安全地发起 GET 请求并解析 JSON。

        失败时抛出带状态码的异常，并区分「非 JSON 响应」与「非 200 状态」：
        前者多见于风控返回 HTML 验证页，后者才是真正的 HTTP 错误。
        两者都保留 status=NNN 字样，便于 _classify_error 归类成 HTTP 4xx/5xx
        （不同状态码的可恢复性完全不同：412 风控可重试，403/452 不可重试）。
        """
        # 合并默认头和额外头（curl_cffi 不会自动合并 session headers 和传入的 headers）
        headers = dict(DEFAULT_HEADERS)
        if extra_headers:
            headers.update(extra_headers)
        resp = self.session.get(url, params=params, headers=headers, timeout=15, verify=VERIFY_SSL)
        ct = resp.headers.get("content-type", "")
        status = resp.status_code
        if status != 200:
            raise Exception(f"服务器返回异常 (status={status})，可能是请求过于频繁或该接口已受限")
        if "json" not in ct:
            # B站 风控时常用 200 + HTML 验证页返回，content-type 不是 json。
            # 单独报出来，避免被误判成「接口返回空数据」而走无意义的降级重试。
            raise Exception(
                f"响应不是 JSON (status={status}, content-type={ct or '空'})，"
                f"通常是触发了 B站 风控验证页，请稍后重试或更换网络/代理"
            )
        return resp.json()

    def get_live_status(self, uid):
        """查询某 UP 主当前是否在直播（以 mid 为准，而非房间号）。

        B站 的 UP 主与直播间是「一对多按需开房」关系：没开过播的人可能压根没房间。
        用 room/v1/Room/getRoomInfoOld?mid=xxx 这个按 UID 查的接口，它会顺带返回
        roomid，省掉「先查房间号再查状态」的两次往返。

        返回三态：
          {"live": True,  "roomid":..., "title":..., "cover":..., "online":..., "url":...}  正在直播
          {"live": False, "roomid":...}                                                    有房间但未开播
          None                                                                             无房间 / 查询失败
        区分 None 与 live=False 很重要：前者应「不显示直播卡」，后者可以显示
        「未开播」——否则没直播间的 UP 会一直挂一张灰色卡片。
        """
        mid = str(uid or "").strip()
        if not mid.isdigit():
            return None
        try:
            d = self._api_get(
                "https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld",
                params={"mid": mid},
                extra_headers={"Referer": "https://live.bilibili.com/"},
            )
        except Exception:
            return None
        if not isinstance(d, dict) or d.get("code") != 0:
            return None
        data = d.get("data") or {}
        roomid = data.get("roomid") or 0
        # roomid 为 0 表示该 UID 没有直播间
        if not roomid:
            return None
        live = (data.get("liveStatus") == 1)
        cover = str(data.get("cover") or "")
        # 直播封面同样可能是协议相对 URL
        if cover.startswith("//"):
            cover = "https:" + cover
        elif cover.startswith("http://"):
            cover = "https://" + cover[len("http://"):]
        return {
            "live": live,
            "roomid": roomid,
            "title": str(data.get("title") or "").strip(),
            "cover": cover,
            "online": data.get("online") or 0,
            "url": str(data.get("url") or f"https://live.bilibili.com/{roomid}"),
        }

    def get_up_card(self, uid):
        """按 UID 取 UP 主卡片（头像/昵称），走 B站 web-interface/card 接口。

        这个接口**不需要 SESSDATA**，实测稳定可用；专门用作收藏列表头像兜底：
        get_user_info() 在 SESSDATA 失效时会降级到方案3/4（只有昵称、face 为空），
        前端可拿 card 把头像补回来。偶发 -352 风控时返回 None，由前端冷却重试。
        """
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/card",
                params={"mid": uid, "photo": "true"},
            )
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("code") != 0:
            return None
        card = (data.get("data") or {}).get("card") or {}
        if not card:
            return None
        face = str(card.get("face") or "")
        if face.startswith("http://"):
            face = "https://" + face[len("http://"):]
        if not face.startswith("https://"):
            face = ""
        return {
            "uid": str(card.get("mid") or uid),
            "name": str(card.get("name") or ""),
            "face": face,
        }

    # -------------------- 解析用户输入 --------------------

    @staticmethod
    def parse_uid(query):
        """从用户输入中提取 UID。支持纯数字和主页链接两种格式。"""
        query = str(query).strip()
        if query.isdigit():
            return query
        # 从各种格式中提取 UID。必须 re.I：
        # 用户常写成「UID:50329118」「UID=123」，而原来这条正则区分大小写，
        # 大写 UID 匹配不上 → parse_uid 返回 None → 上层把它当成昵称去搜索，
        # 表现为「明明填了 UID，却跳到了名字搜索」。
        for pattern in [
            r"space\.bilibili\.com/(\d+)",
            r"bilibili\.com/space/(\d+)",
            r"uid\s*[=:：#]\s*(\d+)",   # 兼容 uid:123 / UID=123 / uid：123 / uid#123
        ]:
            m = re.search(pattern, query, re.I)
            if m:
                return m.group(1)
        return None

    def search_users(self, keyword, limit=10):
        """按 UP 主昵称搜索用户，返回候选列表（用于「按名称搜索」）。

        B站 的 web-interface/search/type 搜索接口（search_type=bili_user）：
          需要 search_key 参数，结果在 data.result 里（旧版字段名），
          新版部分响应放在 data.result 或 data.items，两种都兼容。
        返回 [{uid, name, face, sign, fans, videos}]，失败返回空列表
        （让上层决定是提示"没搜到"还是"接口受限"，不在这里抛异常）。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []
        try:
            params = self._sign_wbi({
                "search_type": "bili_user",
                "keyword": kw,
                "page": 1,
                "page_size": max(1, min(50, int(limit or 10))),
            })
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/wbi/search/type",
                params=params,
                extra_headers={"Referer": f"https://search.bilibili.com/all?keyword={urllib.parse.quote(kw)}"},
            )
        except Exception:
            return []
        if not isinstance(data, dict) or data.get("code") != 0:
            return []
        d = data.get("data") or {}
        # 结果字段在两个版本里位置不同，全部兼容
        items = d.get("result") or d.get("items") or []
        if not isinstance(items, list):
            return []
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            # 用户搜索结果里 mid 是 UID；过滤掉视频/专栏等非用户条目
            uid = it.get("mid") or it.get("uid")
            if not uid:
                continue
            uname = str(it.get("uname") or it.get("name") or "").strip()
            face = str(it.get("upic") or it.get("face") or "").strip()
            # B站 搜索接口的 upic 是协议相对 URL（`//i0.hdslb.com/...`），
            # 只替换 "http://" 不会处理它，前端若严格校验协议会拿不到图。
            if face.startswith("//"):
                face = "https:" + face
            elif face.startswith("http://"):
                face = "https://" + face[len("http://"):]
            out.append({
                "uid": str(uid),
                "name": uname,
                "face": face,
                "sign": str(it.get("usign") or it.get("sign") or "").strip(),
                "fans": it.get("fans") or 0,
                "videos": it.get("videos") or 0,
            })
            if len(out) >= limit:
                break
        return out

    # -------------------- API 调用 --------------------

    def get_user_info(self, uid):
        """获取UP主信息：名字、头像、签名、等级、投稿数量等
        B站近期对 /x/space/wbi/acc/info 加了登录限制(-403)，
        该接口一旦受限就取不到 archive_count（投稿数变 0）。
        因此投稿数改为用 /x/space/navnum 的 data.video 作为权威来源
        （navnum 不受 acc/info 那种 -403 封锁，且 code 正常返回）。
        依次尝试：wbi接口 -> 旧接口 -> 主页HTML抓取 -> 最小化返回，
        最后统一用 navnum 补全/校正 archive_count。
        """
        user = None

        # 方案1: wbi 接口（需要 SESSDATA 才能用）
        try:
            params = self._sign_wbi({"mid": uid})
            data = self._api_get(
                "https://api.bilibili.com/x/space/wbi/acc/info",
                params=params,
                extra_headers={"Referer": f"https://space.bilibili.com/{uid}"},
            )
            if data["code"] == 0:
                d = data["data"]
                user = {
                    "uid": d["mid"],
                    "name": d["name"],
                    "face": d["face"].replace("http://", "https://"),
                    "sign": d.get("sign", "这个人很懒什么都没写"),
                    "level": d.get("level", 0),
                    "archive_count": d.get("archive_count", 0),
                    "album_count": 0,
                }
        except Exception:
            pass  # 失败就试下一个方案

        # 方案2: 旧接口（不带 wbi，有些时候还能用）
        if user is None:
            try:
                data = self._api_get(
                    "https://api.bilibili.com/x/space/acc/info",
                    params={"mid": uid, "jsonp": "jsonp"},
                    extra_headers={"Referer": f"https://space.bilibili.com/{uid}"},
                )
                if data["code"] == 0:
                    d = data["data"]
                    user = {
                        "uid": d["mid"],
                        "name": d["name"],
                        "face": d["face"].replace("http://", "https://"),
                        "sign": d.get("sign", "这个人很懒什么都没写"),
                        "level": d.get("level", 0),
                        "archive_count": d.get("archive_count", 0),
                        "album_count": 0,
                    }
            except Exception:
                pass

        # 方案3: 从用户主页 HTML 抓取基本信息
        if user is None:
            try:
                name = self._scrape_space_name(uid)
                if name:
                    user = {
                        "uid": int(uid),
                        "name": name,
                        "face": "",
                        "sign": "",
                        "level": 0,
                        "archive_count": 0,
                        "album_count": 0,
                    }
            except Exception:
                pass

        # 方案4: 全部失败，返回最小化信息
        if user is None:
            user = {
                "uid": int(uid) if str(uid).isdigit() else 0,
                "name": f"UID:{uid}",
                "face": "",
                "sign": "",
                "level": 0,
                "archive_count": 0,
                "album_count": 0,
            }

        # 投稿数量：用 navnum 校正（最权威，且不受 acc/info 的 -403 影响）
        # data.video=视频投稿数，data.album=图文/图集投稿数
        # 取 max(acc_info 的 archive_count, navnum 的 video)，保证任意单源受限都有兜底
        try:
            nav = self._api_get(
                "https://api.bilibili.com/x/space/navnum",
                params={"mid": uid, "jsonp": "jsonp"},
                extra_headers={"Referer": f"https://space.bilibili.com/{uid}"},
            )
            if nav.get("code") == 0:
                nav_data = nav.get("data", {}) or {}
                nav_video = nav_data.get("video", 0) or 0
                if nav_video and nav_video > user.get("archive_count", 0):
                    user["archive_count"] = nav_video
                nav_album = nav_data.get("album", 0) or 0
                if nav_album and nav_album > user.get("album_count", 0):
                    user["album_count"] = nav_album
        except Exception:
            pass

        return user

    def _scrape_space_name(self, uid):
        """从B站用户主页 HTML 中提取用户名"""
        resp = self.session.get(
            f"https://space.bilibili.com/{uid}",
            timeout=10, verify=VERIFY_SSL,
        )
        if resp.status_code != 200:
            return None
        # 主页 <title> 格式: "XXX的个人空间-XXX个人主页-哔哩哔哩视频"
        # 或旧格式: "XXX的个人空间_哔哩哔哩_bilibili"
        # 先把 <title>…</title> 抠出来再匹配名字：直接在整页上跑
        # `(.+?)的个人空间`，遇到「名字为空」的空模板页会越过 </title>
        # 一路吞到后面的 <meta>，得到一段页面源码当名字。
        m = re.search(r"<title>(.*?)</title>", resp.text, re.S)
        if m:
            inner = m.group(1)
            nm = re.search(r"^(.*?)的个人空间", inner)
            if nm and _looks_like_real_name(nm.group(1)):
                return nm.group(1).strip()
        # 备用: 从 __INITIAL_STATE__ 中提取
        m = re.search(r'"name"\s*:\s*"(.+?)"', resp.text[:5000])
        if m and _looks_like_real_name(m.group(1)):
            return m.group(1).strip()
        return None

    def _is_charge_only(self, item):
        """判断视频是否为「充电专属」。

        B站 字段说明（来源 bilibili-API-collect）：
        - 空间/投稿列表(arc/search)的 vlist 里带 `is_charging_arc` 字段（True=充电专属）；
        - 播放器接口(/x/player/wbi/v2)用 `is_upower_exclusive`（True=充电专属）兜底；
        - 动态 feed(web-dynamic/v1/feed/space)的 archive 通常【不带】上面两个字段，
          而是用角标 `archive.badge.text`，精确等于「充电专属」来标识；
          部分情况下 archive 也可能直接带 `is_charging_arc`，所以一并检测。
        老的 `attribute & 16` 是「搜索禁止」而非充电专属，勿用此位判断。
        """
        if not isinstance(item, dict):
            return False
        # 1) 已知布尔字段（投稿列表 / 播放器接口）
        for key in ("is_charging_arc", "is_upower_exclusive"):
            val = item.get(key)
            if val in (True, 1, "1", "true", "True"):
                return True
        # 2) 动态 feed 的角标文案（最常见标记方式）：精确匹配「充电专属」
        badge = item.get("badge")
        if isinstance(badge, dict):
            txt = badge.get("text") or ""
            if txt == "充电专属":
                return True
        return False

    def _has_charge_badge(self, obj, _depth=0):
        if _depth > 12:  # 防止深层嵌套/循环引用导致栈溢出
            return False
        if isinstance(obj, dict):
            for k, v in obj.items():
                # 字符串值精确匹配「充电专属」（收紧，避免标题/正文含"充电宝""专属福利"等误判）
                if isinstance(v, str) and v == "充电专属":
                    return True
                if self._has_charge_badge(v, _depth + 1):
                    return True
            for k in obj:
                # 字段名(key)精确匹配「专属动态」
                if k == "专属动态":
                    return True
        elif isinstance(obj, list):
            for v in obj:
                if self._has_charge_badge(v, _depth + 1):
                    return True
        return False

    def get_user_videos(self, uid, page=1, page_size=10):
        """获取UP主的视频列表（仅用官方视频列表接口，不与动态混用）
        B站近期对 /x/space/wbi/arc/search 加了严格限制(-403)，
        接口受限时直接返回空列表并标记 limited=True，由前端提示用户
        去【动态】标签下载（视频动态同样可下载），保持"视频是视频、
        动态是动态"互不干扰。

        错误分类（避免旧版 except: pass 把瞬时网络抖动永久当成受限）：
        - 风控码(-403/-352/-412 等) / 非0业务码 → 直接 limited（不可重试）；
        - 连接/超时类异常 → 有 SESSDATA 时轻量重试最多3次，仍失败再 limited；
        - 游客(无 SESSDATA) → 不重试，直接 limited。
        """
        # 游客直接返回 limited，避免无谓重试空等
        if not self.sessdata:
            return {"videos": [], "total": 0, "page": page, "source": "limited", "limited": True}

        # 参考 BilibiliDown(INEedBiliAV) 的已知可用请求格式补充参数:
        # tid(分区,0=全部) / keyword(搜索词,空) / platform=web
        # 这几个参数对齐后, 签名与B站服务端预期一致, 可提高请求通过率
        params = self._sign_wbi({
            "mid": uid,
            "tid": 0,
            "pn": page,
            "ps": page_size,
            "keyword": "",
            "order": "pubdate",
            "platform": "web",
        })
        url = "https://api.bilibili.com/x/space/wbi/arc/search"
        referer = f"https://space.bilibili.com/{uid}/video"

        last_reason = ""
        for attempt in range(3):
            try:
                resp_data = self._api_get(url, params=params, extra_headers={"Referer": referer})
                code = resp_data.get("code", -1)
                if code == 0:
                    vlist = resp_data["data"]["list"]["vlist"]
                    videos = []
                    for v in vlist:
                        videos.append({
                            "bvid": v["bvid"],
                            "title": v["title"],
                            "cover": v["pic"],
                            "duration": v.get("length", "??:??"),
                            "created": v.get("created", 0),
                            "description": v.get("description", ""),
                            "charge_only": self._is_charge_only(v),
                        })
                    total = resp_data["data"]["page"]["count"]
                    return {"videos": videos, "total": total, "page": page, "source": "api", "limited": False}
                # 非0业务码：风控类直接放弃；其它也视为受限（不重试，重试也不会变）
                last_reason = f"BILI {code}: {resp_data.get('message', '')}"
                _logger.warning("get_user_videos uid=%s page=%s 接口返回非0: %s", uid, page, last_reason)
                return {"videos": [], "total": 0, "page": page, "source": "limited", "limited": True,
                        "reason": last_reason}
            except Exception as e:
                last_reason = str(e)
                # 连接/超时类错误才重试；其余（签名失败等）不重试
                if _is_conn_error(e) and attempt < 2:
                    _logger.info("get_user_videos uid=%s page=%s 第%d次失败(可重试): %s", uid, page, attempt + 1, last_reason)
                    time.sleep(3)
                    continue
                _logger.warning("get_user_videos uid=%s page=%s 失败: %s", uid, page, last_reason)
                break
        # 重试耗尽或不可重试异常 → limited（带原因，便于前端/日志区分）
        return {"videos": [], "total": 0, "page": page, "source": "limited", "limited": True,
                "reason": last_reason}


    def fetch_dynamics_batch(self, uid, offset=""):
        """按游标(offset)拉取【一批】动态（不一次拉完，避免触发 B站 风控）。
        返回 (parsed_list, next_offset, has_more)。
        parsed_list 中每条已解析；图文动态 type=="image"（用于统计"图文数量"）。

        失败（风控 -412/-799、接口返回非 0）一律 raise，不能返回 has_more=False：
        上层 _ensure_dyn_buffer 见到 has_more=False 就会把该 UID 钉死成「没有更多」，
        直到缓冲 TTL 到期都不再重试 —— 一次临时风控会变成 5 分钟假死。
        """
        data = self._api_get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
            # features=itemOpusStyle: 图文动态以新版 opus 结构返回（含标题）
            params={"host_mid": uid, "offset": offset, "features": "itemOpusStyle"},
            extra_headers={"Referer": f"https://space.bilibili.com/{uid}/dynamic"},
        )
        if data.get("code") != 0:
            code = data.get("code")
            msg = data.get("message") or data.get("msg") or ""
            # 交给上层按「可重试」处理；避免被当成「到底了」
            raise RuntimeError(f"获取动态失败(code={code}): {msg or '接口返回异常'}")
        items = data.get("data", {}).get("items", [])
        next_offset = data.get("data", {}).get("offset", "")
        has_more = data.get("data", {}).get("has_more", False)

        # 预先收集转发 orig 中的 bvid —— 用于去重：
        # B站 feed API 在 UP 转发视频时，除了转发卡片，还会返回一条不带 orig 的
        # DYNAMIC_TYPE_AV 独立卡片（同一 BV 号）。若不跳过，同视频会出现两张卡片
        # （一张来自 orig 合成、一张来自 feed），且 feed 那张无法识别为转发。
        synth_bvids = set()
        for item in items:
            orig = item.get("orig")
            if orig and isinstance(orig, dict):
                try:
                    # 提取 orig 的 bvid（两种路径都兼容）
                    om = (orig.get("modules") or {}).get("module_dynamic") or {}
                    oarch = (om.get("major") or {}).get("archive") or {}
                    obvid = oarch.get("bvid")
                    if not obvid:
                        # 兜底：递归搜整棵 orig 树
                        obvid = (self._find_archive_in_tree(orig) or {}).get("bvid")
                    if obvid:
                        synth_bvids.add(obvid)
                except Exception:
                    pass

        parsed = []
        for item in items:
            p = self._parse_dynamic(item, host_mid=str(uid))
            if not p:
                continue

            # 跳过 feed 中已由 orig 合成覆盖的 DYNAMIC_TYPE_AV（防重复）
            if synth_bvids and p.get("type") == "video" and not (item.get("orig") and isinstance(item.get("orig"), dict)):
                if p.get("bvid") and p["bvid"] in synth_bvids:
                    continue

            # 直播开播提醒不进入动态列表：
            # 用户卡下方已经有 .live-card 专门展示「是否在直播」，
            # 动态流里再出现一条「直播中」属于同一信息重复两次，
            # 而且每开一次播就多一条动态，会把真正的投稿/图文挤下去。
            # 在解析层直接丢弃，类型计数、分页、筛选都会自动保持一致，
            # 不会出现「筛选栏里有个直播分类但永远点不出内容」。
            if p.get("type") == "live":
                continue

            parsed.append(p)
            # 转发动态的 orig 里包含原视频（投稿视频/动态视频），但 feed API 不一定单独返回它，
            # 额外解析出一条独立条目，让前端同时显示转发卡片和原视频卡片。
            # 仅对视频 origin 做此处理：图文/文字的 orig 已经作为独立动态存在 feed 里，不需要合成。
            # 条件放宽为"凡带 orig 子动态"：兼容 B站 偶发把转发视频的 type 标成 DYNAMIC_TYPE_AV。
            if item.get("orig") and isinstance(item.get("orig"), dict):
                try:
                    # 传 host_mid：orig 可能是 DYNAMIC_TYPE_AV 视频卡，作者若非宿主（被转发），
                    # 必须标"转发"而非"投稿视频"（与 feed 独立卡走同一判定，避免合成卡漏判）。
                    orig_parsed = self._parse_dynamic(item["orig"], host_mid=str(uid))
                    if orig_parsed and orig_parsed.get("id") and orig_parsed.get("bvid") \
                       and orig_parsed["id"] != p.get("id"):
                        # 关键去重：转发卡片自身可能已被解析成 type=video 并带上了 orig 的
                        # bvid（_parse_forward_body 会改写 type）。此时再合成一条 orig 卡，
                        # 同一 BV 就会出现两张卡 —— 实测 14 条里两个 BV 各重复一次。
                        # 判据用 bvid 而非 id：id 本来就不同（转发动态 id ≠ 原动态 id），
                        # 只有 bvid 相同才说明「两张卡指的是同一个视频」。
                        if orig_parsed.get("bvid") and orig_parsed["bvid"] == p.get("bvid"):
                            continue
                        parsed.append(orig_parsed)
                except Exception:
                    pass  # orig 解析失败不影响转发本身
        return parsed, next_offset, has_more


    def _classify_dyn_video(self, pub_action):
        """根据 module_author.pub_action 区分动态视频/投稿视频。
        对应B站动态时间模块文本：'发布了动态视频' / '投稿了视频'。
        返回 '动态视频' / '投稿视频'（无法判定时默认归为投稿视频，避免退化为裸'视频'标签）。
        """
        pa = pub_action or ""
        if "动态视频" in pa:
            return "动态视频"
        if "投稿" in pa:  # 含 "投稿了视频"
            return "投稿视频"
        return "投稿视频"



    def _extract_text_from_desc(self, desc):
        """从 module_dynamic.desc 提取文字。

        兼容两种结构：
        - 常规：desc.text 直接是纯文字；
        - 纯表情/特殊动态：desc.text 可能为空，真正的"文字+表情"在
          desc.rich_text_nodes 里（text 节点给文字，emoji 节点给 [表情名]）。
        这样即使动态只有表情、没有普通文字，也能拼出可见内容。
        """
        if not isinstance(desc, dict):
            return ""
        # 1) 直接文字
        t = desc.get("text")
        if isinstance(t, str) and t.strip():
            return t.strip()
        # 2) 富文本节点拼装（表情动态常只有 rich_text_nodes 而缺 text）
        nodes = desc.get("rich_text_nodes") or []
        if isinstance(nodes, list) and nodes:
            parts = []
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if n.get("type") == "RICH_TEXT_NODE_TYPE_EMOJI":
                    emoji = n.get("emoji") or {}
                    nm = emoji.get("name") or n.get("text") or ""
                    if nm:
                        parts.append("[%s]" % nm)
                else:
                    nt = n.get("text") or ""
                    if nt:
                        parts.append(nt)
            joined = "".join(parts).strip()
            if joined:
                return joined
        return ""

    def _extract_emoji_map(self, desc_like):
        """从 desc / opus.summary 的 rich_text_nodes 里提取表情映射。

        返回 {"[表情名]": icon_url}，供前端把文字里的 [表情名] 占位符
        替换成真正的表情图片 <img>。desc.text 本身就用 [表情名] 占位，
        所以无论 text 来自哪一路，都能用这个映射还原表情。
        """
        emap = {}
        if not isinstance(desc_like, dict):
            return emap
        nodes = desc_like.get("rich_text_nodes") or []
        if not isinstance(nodes, list):
            return emap
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if n.get("type") != "RICH_TEXT_NODE_TYPE_EMOJI":
                continue
            emoji = n.get("emoji") or {}
            nm = emoji.get("name") or n.get("text") or ""
            url = emoji.get("icon_url") or ""
            if nm and url:
                # name 本身通常已带方括号（如 "[妙]"）；统一补齐成 [名] 形式
                key = nm if nm.startswith("[") else "[%s]" % nm
                emap[key] = url
        return emap

    def _extract_duration(self, archive):
        """从动态/视频 archive 提取时长。B站 不同接口字段名不一致：
        - 动态 feed 的 major.archive 常用 `duration`（秒，数字或字符串）
        - 视频列表接口（arc/search）常用 `length`
        - 个别接口直接给格式化好的 `duration_text`（如 "3:21"）
        统一返回原始值（交给前端 formatDuration 处理）。"""
        if not isinstance(archive, dict):
            return 0
        for key in ("duration", "length", "duration_text"):
            val = archive.get(key)
            if val not in (None, "", 0, "0"):
                return val
        return 0

    def _find_archive_in_tree(self, node):
        """在动态 JSON 树里递归查找第一个含有效 bvid 的 archive 字典。"""
        if isinstance(node, dict):
            if node.get("bvid"):
                return node
            for v in node.values():
                r = self._find_archive_in_tree(v)
                if r:
                    return r
        elif isinstance(node, list):
            for v in node:
                r = self._find_archive_in_tree(v)
                if r:
                    return r
        return None

    @staticmethod
    def _is_pinned(modules):
        """判断动态是否为置顶。

        B站 space 动态列表把置顶项放在首条，并在 modules.module_tag 里写
        {"text": "置顶"}。早期版本还用过 module_tag.text / module_tag.type 两种
        形态，因此这里做三种兼容；取不到一律按非置顶处理（不能因为字段缺失把
        普通动态标成置顶）。
        """
        tag = (modules or {}).get("module_tag")
        if not tag:
            return False
        if isinstance(tag, str):
            return "置顶" in tag
        if isinstance(tag, dict):
            for key in ("text", "type", "name"):
                val = tag.get(key)
                if isinstance(val, str) and "置顶" in val:
                    return True
        return False

    def _parse_dynamic(self, item, host_mid=None):
        """解析单条动态，提取类型、文字、图片、BV号等。

        host_mid: 可选，宿主UP的UID。非空时触发转发检测：若 DYNAMIC_TYPE_AV 的
                  module_author.mid ≠ host_mid，说明该视频由其他UP投稿、被宿主转发，
                  应标记为"转发"而非"投稿视频"。
        """
        try:
            dtype = item.get("type") or ""
            did = item.get("id_str") or ""
            modules = item.get("modules") or {}
            # 转发判定已移到下方 if/elif 链首位（is_forward）：凡带 orig 子动态一律按转发解析，
            # 兼容 B站 偶发把"转发视频"的 type 标成 DYNAMIC_TYPE_AV 的异常（仍带 orig）。
            mod_author = modules.get("module_author") or {}
            mod_dynamic = modules.get("module_dynamic") or {}

            # 提取文字（兼容纯表情动态：text 为空时从 rich_text_nodes 拼装）
            desc = mod_dynamic.get("desc")
            desc_text = self._extract_text_from_desc(desc)
            text_parts = [desc_text] if desc_text else []

            major = mod_dynamic.get("major") or {}
            major_type = major.get("type", "")

            result = {
                "id": did,
                "type": "",
                "type_label": "未知",
                "text": "\n".join(text_parts).strip(),
                "images": [],
                "bvid": "",
                "title": "",
                "cover": "",
                "timestamp": mod_author.get("pub_ts", 0),
                "time_str": "",
                "dyn_video_type": "",
                "charge_only": False,
                # 置顶标记：B站 在 modules.module_tag.text 里给置顶动态写「置顶」，
                # 非置顶动态没有这个 key（或为空）。前端据此画置顶角标。
                "pinned": self._is_pinned(modules),
                # [表情名] -> icon_url 映射，前端据此把占位符渲染成表情图片
                "emoji_map": self._extract_emoji_map(desc),
            }

            # ---- 转发动态（优先判定：B站 偶发把"转发视频"的 type 标成 DYNAMIC_TYPE_AV，但仍带 orig）----
            is_forward = dtype == "DYNAMIC_TYPE_FORWARD" or (
                bool(item.get("orig")) and isinstance(item.get("orig"), dict)
            )
            if is_forward:
                self._parse_forward_body(item, result)
            # ---- 视频动态 ----
            elif dtype == "DYNAMIC_TYPE_AV":
                # 作者UID ≠ 宿主UP的UID → 这是一条被转发的视频
                # （B站 feed API 在 UP 转发时会额外生成一条不带 orig 的 DYNAMIC_TYPE_AV
                #   卡片，module_author.mid 仍是原视频作者而非宿主UP，据此识别转发）
                author_mid = str(mod_author.get("mid", ""))
                if host_mid and author_mid and author_mid != str(host_mid):
                    result["type_label"] = "转发"
                else:
                    result["type_label"] = "视频"
                result["type"] = "video"
                archive = major.get("archive", {})
                result["bvid"] = archive.get("bvid", "")
                result["title"] = archive.get("title", "")
                result["cover"] = archive.get("cover", "")
                result["duration"] = self._extract_duration(archive)
                result["charge_only"] = self._has_charge_badge(archive) or self._has_charge_badge(item)
                # 区分 动态视频 / 投稿视频（封面右上角角标用）
                result["dyn_video_type"] = self._classify_dyn_video(mod_author.get("pub_action"))
                if archive.get("desc"):
                    ad = archive["desc"].strip()
                    # 避免视频简介与动态配文/标题重复拼入 dy-text
                    if ad and ad not in text_parts:
                        text_parts.append(ad)
                        result["text"] = "\n".join(text_parts).strip()

            # ---- 图文 / 文字 / 专栏文章动态（新版 opus 格式）----
            # DYNAMIC_TYPE_ARTICLE 是「专栏文章」：B站 已把专栏合并进 opus 体系，
            # major.type 同样是 MAJOR_TYPE_OPUS，字段结构与图文一致
            # （opus.title / opus.summary.text / opus.pics）。
            # 以前没有这个分支 → type 留空、type_label 停在默认 "未知"，
            # 表现为「一堆叫未知的视频卡，既不能下载也没有正文」。
            # 这里把它归入 opus 家族，type 用 "article"，单独给一个类型标签。
            # ---- 直播开播提醒（DYNAMIC_TYPE_LIVE_RCMD）----
            # UP 开播时 B站 会生成一条这种动态。此前没有这个分支，于是它落到
            # 「未知」类型：卡片只有一行「未知 + 时间 + 直达」，既没有封面也没有
            # 直播标题，用户完全看不出这是直播提醒。
            # 数据结构特殊：真正的内容在 major.live_rcmd.content 里，是个 JSON
            # **字符串**（需要二次 json.loads），字段形如：
            #   {"live_play_info": {"room_id", "title", "cover", "online",
            #                       "area_name", "live_status", ...}}
            elif dtype == "DYNAMIC_TYPE_LIVE_RCMD" or major_type == "MAJOR_TYPE_LIVE_RCMD":
                result["type"] = "live"
                result["type_label"] = "直播"
                info = {}
                try:
                    raw = (major.get("live_rcmd") or {}).get("content") or ""
                    if isinstance(raw, str) and raw.strip():
                        parsed = json.loads(raw)
                        info = parsed.get("live_play_info") or {}
                    elif isinstance(raw, dict):
                        # 少数情况下接口直接给对象而非字符串
                        info = (raw.get("live_play_info") or raw)
                except Exception:
                    info = {}
                if info:
                    result["title"] = str(info.get("title") or "").strip()
                    cover = str(info.get("cover") or "")
                    if cover.startswith("//"):
                        cover = "https:" + cover
                    elif cover.startswith("http://"):
                        cover = "https://" + cover[len("http://"):]
                    result["cover"] = cover
                    result["live_room_id"] = info.get("room_id") or 0
                    result["live_online"] = info.get("online") or 0
                    result["live_area"] = str(info.get("area_name") or "")
                    result["live_status"] = info.get("live_status")
                # 直播动态没有 bvid，去重键依赖 dynamic id（已由通用逻辑填好）

            elif dtype in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_ARTICLE"):
                if dtype == "DYNAMIC_TYPE_ARTICLE":
                    result["type"] = "article"
                    result["type_label"] = "专栏"
                elif dtype == "DYNAMIC_TYPE_DRAW":
                    result["type"] = "image"
                    result["type_label"] = "图文"
                else:
                    result["type"] = "text"
                    result["type_label"] = "文字"
                # 充电专属检测：递归搜索整个动态 JSON 树里任意 badge.text 含"充电"/"专属"
                charge = self._has_charge_badge(item)
                result["charge_only"] = charge
                if major_type == "MAJOR_TYPE_OPUS":
                    opus = major.get("opus", {})
                    for pic in opus.get("pics", []):
                        url = pic.get("url") or pic.get("src", "")
                        if url:
                            result["images"].append(url)
                    # 新版 opus 图文自带独立标题（前端 opus-module-title__text 元素），
                    # 有的动态文字/emoji 只写在标题里而 summary/desc 全空，必须单独提取。
                    # title 可能是字符串，也可能是 {"text": "..."} 结构，两种都兼容。
                    opus_title = opus.get("title")
                    if isinstance(opus_title, dict):
                        opus_title = opus_title.get("text", "")
                    if opus_title and str(opus_title).strip():
                        result["title"] = str(opus_title).strip()
                    summary = opus.get("summary") or {}
                    # opus 的表情节点在 summary.rich_text_nodes，合并进映射
                    result["emoji_map"].update(self._extract_emoji_map(summary))
                    opus_text = summary.get("text", "") if isinstance(summary, dict) else ""
                    if opus_text and opus_text.strip():
                        # opus 以 summary 为准；但若与 desc 重复/更短则保留较长的，避免丢字
                        if not desc_text or len(opus_text.strip()) > len(desc_text):
                            result["text"] = opus_text.strip()
                elif major_type == "MAJOR_TYPE_DRAW":
                    draw = major.get("draw", {})
                    for pic in draw.get("items", []):
                        url = pic.get("src") or pic.get("url", "")
                        if url:
                            result["images"].append(url)
                elif major_type == "MAJOR_TYPE_BLOCKED":
                    # 充电专属图文/文字动态：未充电用户看不到实际内容，
                    # B站 返回屏蔽占位结构（blocked.hint_message 提示文案）。
                    # 提取提示文案作为 text，避免前端渲染出空白卡片。
                    blocked = major.get("blocked", {})
                    hint = blocked.get("hint_message") or ""
                    if isinstance(hint, str) and hint.strip():
                        if not desc_text or len(hint.strip()) > len(desc_text):
                            result["text"] = hint.strip()
                else:
                    # feed/space 对未充电的专属动态：module_dynamic 全空（desc/major 皆 null），
                    # 唯一标记是 basic.is_only_fans=true。此时给通用提示文案，避免空白卡片。
                    if (item.get("basic") or {}).get("is_only_fans"):
                        hint = "专属动态：加入当前UP主的包月充电即可解锁观看"
                        if not desc_text or len(hint) > len(desc_text):
                            result["text"] = hint

            # 转发动态的处理已抽到 _parse_forward_body（见上方 if is_forward 分支调用）

            # 格式化时间（B站API返回的pub_ts可能是字符串，需转int）
            ts = result.get("timestamp", 0)
            if ts:
                try:
                    result["time_str"] = time.strftime(
                        "%Y-%m-%d %H:%M", time.localtime(int(ts))
                    )
                except (ValueError, TypeError, OSError):
                    result["time_str"] = ""
            return result
        except Exception:
            # 动态解析失败不阻塞其他动态的处理，静默跳过
            return None

    def _parse_forward_body(self, item, result):
        """填充转发动态内容（被转发的内容在 item.orig 里）。

        兼容 orig 位于 mod_dynamic.orig 或 item.orig 顶层两种结构；
        orig 解析异常时不影响转发外壳（至少保留转发者评论/标题）。
        """
        result["type"] = "forward"
        result["type_label"] = "转发"
        modules = item.get("modules") or {}
        mod_dynamic = modules.get("module_dynamic") or {}
        # B站 转发的 orig 位置不固定：标准在 mod_dynamic.orig，部分动态(如该 UP 的
        # 转发视频)会把完整 orig 放到 item.orig 顶层。两者兼容，否则取到 None 整段
        # 视频提取/原文拼接全部落空，转发视频只剩转发者评论、无封面。
        orig = mod_dynamic.get("orig") or item.get("orig") or {}
        if not orig:
            return
        try:
            orig_modules = orig.get("modules") or {}
            orig_mod_dynamic = orig_modules.get("module_dynamic") or {}
            orig_desc = orig_mod_dynamic.get("desc") or {}
            # 转发的原动态里的表情也合并进映射
            result["emoji_map"].update(self._extract_emoji_map(orig_desc))
            orig_text = orig_desc.get("text", "")
            if orig_text:
                result["text"] += f"\n\n[转发内容]\n{orig_text}"
            # 提取转发的视频：标准路径取 orig.modules.module_dynamic.major.archive
            orig_major = orig_mod_dynamic.get("major") or {}
            orig_archive = orig_major.get("archive") or {}
            if not orig_archive.get("bvid"):
                # 兜底：整棵 orig 树递归找第一个含 bvid 的 archive
                # （兼容结构异常 / 嵌套转发 / major.type 非标准）
                orig_archive = self._find_archive_in_tree(orig) or {}
            if orig_archive.get("bvid"):
                result["bvid"] = orig_archive["bvid"]
                result["title"] = orig_archive.get("title", "")
                result["cover"] = orig_archive.get("cover", "")
                result["duration"] = self._extract_duration(orig_archive)
                result["type"] = "video"
                # 转发视频保留 type_label="转发"，与转发(文字/图文)统一归类，
                # 避免 TAB 栏出现多余的「视频(转发)」胶囊、且「转发」计数恒为 0。
                result["type_label"] = "转发"
                # 转发的是视频时，也从原动态判定 动态视频/投稿视频（用于命名模板 dynType 分类）
                orig_author = orig_modules.get("module_author") or {}
                result["dyn_video_type"] = self._classify_dyn_video(
                    orig_author.get("pub_action")
                )
            else:
                # 转发的是 OPUS（图文/文字）：提取标题、正文、图片
                orig_major = orig_mod_dynamic.get("major") or {}
                if orig_major.get("type") == "MAJOR_TYPE_OPUS":
                    opus = orig_major.get("opus", {})
                    for pic in opus.get("pics", []):
                        url = pic.get("url") or pic.get("src", "")
                        if url:
                            result.setdefault("images", []).append(url)
                    opus_title = opus.get("title")
                    if isinstance(opus_title, dict):
                        opus_title = opus_title.get("text", "")
                    if opus_title and str(opus_title).strip():
                        result["title"] = str(opus_title).strip()
                    summary = opus.get("summary") or {}
                    result["emoji_map"].update(self._extract_emoji_map(summary))
                    opus_text = summary.get("text", "") if isinstance(summary, dict) else ""
                    if opus_text and opus_text.strip():
                        result["text"] += f"\n\n[转发内容]\n{opus_text.strip()}"
        except Exception:
            # orig 解析异常不影响转发外壳（至少保留转发者评论/标题）
            pass

    # -------------------- 视频下载 --------------------

    def get_video_info(self, bvid):
        """获取视频信息（cid 是下载必需的参数）"""
        data = self._api_get(
            "https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid}
        )
        if data["code"] != 0:
            raise Exception(self._friendly_error(data, "获取视频信息"))
        return data["data"]

    def get_video_pages(self, bvid):
        """获取视频的分P列表（供前端展示集数、逐集下载）。
        返回 {bvid, title, count, pages:[{page,cid,part,duration}]}"""
        info = self.get_video_info(bvid)
        pages = info.get("pages") or []
        result = []
        for p in pages:
            result.append({
                "page": p.get("page", 0),
                "cid": p.get("cid"),
                "part": p.get("part", "") or "",
                "duration": int(p.get("duration", 0) or 0),
            })
        return {"bvid": bvid, "title": info.get("title", bvid), "count": len(result), "pages": result}

    def get_video_infos_batch(self, bvids, max_items=100):
        """批量按 BV 号取视频基本信息，供「输入 BV 号直接出视频卡」使用。

        与 get_video_pages_batch 同样的容错策略：单个失败不影响其余，
        失败项不进入结果（前端据 missing 列表提示哪几个没取到）。
        返回 (infos, missing)：
          infos   = [{bvid,title,cover,duration,created,owner_name,owner_mid,charge_only,pages_count}]
          missing = [失败的 bvid ...]  保持输入顺序，便于前端逐条提示
        """
        infos, missing = [], []
        seen = set()
        for bvid in (bvids or []):
            bvid = str(bvid or "").strip()
            if not bvid or bvid in seen:
                continue
            seen.add(bvid)
            if len(infos) >= max_items:
                break
            try:
                d = self.get_video_info(bvid)
            except Exception:
                missing.append(bvid)
                continue
            owner = d.get("owner") or {}
            pages = d.get("pages") or []
            # duration：view 接口给总时长（秒）；多P视频这里仍是整条视频的总时长
            infos.append({
                "bvid": bvid,
                "title": d.get("title", bvid),
                "cover": d.get("pic", ""),
                "duration": d.get("duration", 0),
                "created": d.get("pubdate", 0),
                "owner_name": owner.get("name", ""),
                "owner_mid": str(owner.get("mid", "") or ""),
                "pages_count": len(pages) or 1,
                # view 接口不带充电专属标记，这里只做基础展示；下载时后端会再判
                "charge_only": False,
            })
        return infos, missing

    @staticmethod
    def extract_bvids(text):
        """从一段文本里提取所有 BV 号（去重保序）。

        支持：纯 BV 号、逗号/空格/换行/分号分隔、混杂着分享链接
        （如 https://www.bilibili.com/video/BV1xx411c7mD/?spm=...）。
        BV 号为 "BV" + 10 位 base58 字符（大小写字母与数字，不含 0/O/I/l）。
        """
        raw = str(text or "")
        out, seen = [], set()
        for m in re.finditer(r"BV[1-9A-HJ-NP-Za-km-z]{10}", raw):
            bv = m.group(0)
            if bv not in seen:
                seen.add(bv)
                out.append(bv)
        return out

    def get_video_pages_batch(self, bvids):
        """批量获取多个视频的分P列表（一次 HTTP 往返判断哪些是多P）。

        返回 {bvid: {bvid,title,count,pages}}，单个视频失败不影响其它（不出现在结果里）。
        前端据此决定是否显示「分P」按钮——只有 count>1 才显示。
        带 60s 内存缓存（_PAGES_CACHE），减少重复请求与被风控的风险。
        """
        result = {}
        now = time.time()
        # 容量上限 + 淘汰：超限时按写入时间丢弃最旧的项，避免缓存无限增长
        if len(_PAGES_CACHE) > 256:
            for _k in sorted(_PAGES_CACHE, key=lambda k: _PAGES_CACHE[k][0])[:len(_PAGES_CACHE) - 256]:
                _PAGES_CACHE.pop(_k, None)
        to_fetch = []
        for bvid in (bvids or []):
            bvid = (bvid or "").strip()
            if not bvid:
                continue
            cached = _PAGES_CACHE.get(bvid)
            if cached and (now - cached[0]) < 60:
                result[bvid] = cached[1]
            else:
                to_fetch.append(bvid)
        for bvid in to_fetch:
            try:
                data = self.get_video_pages(bvid)
                result[bvid] = data
                _PAGES_CACHE[bvid] = (now, data)
            except Exception:
                # 单个失败不影响整体；前端查不到该 bvid 信息时按"单P"处理（不显示按钮）
                continue
        return result

    def check_login(self):
        """检查当前 SESSDATA 是否有效（调用 nav 接口）。

        返回 dict: {"login": bool, "uname": str, "code": int, "msg": str, "reason": str}
        reason 取值（供前端精确区分提示，避免把网络/风控错误误报成"已过期"）：
          - "ok"      : 已登录
          - "empty"   : 根本没设置 SESSDATA
          - "expired" : 真的登录态失效（cookie 存在但 nav 返回未登录 / isLogin=false）
          - "blocked" : 风控/网络受限（-352/-412/-509 等），并非 cookie 本身过期
          - "error"   : 请求异常（超时/TLS/解析失败等），无法判定
        """
        if not self.sessdata:
            return {"login": False, "uname": "", "code": -101, "msg": "未设置 SESSDATA", "reason": "empty"}
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/nav",
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
            code = data.get("code")
            # 风控/网络受限类错误码：这些不是 cookie 过期，不应提示"已过期"
            risk_codes = {-352, -412, -509, -799}
            if code == 0 and data.get("data"):
                d = data["data"]
                if bool(d.get("isLogin")):
                    return {
                        "login": True,
                        "uname": d.get("uname", ""),
                        "code": 0,
                        "msg": d.get("uname", ""),
                        "reason": "ok",
                    }
                # cookie 存在但 isLogin=false —— 真正失效（过期/被踢）
                return {
                    "login": False,
                    "uname": "",
                    "code": -101,
                    "msg": "登录态已失效",
                    "reason": "expired",
                }
            if code in risk_codes:
                return {
                    "login": False,
                    "uname": "",
                    "code": code,
                    "msg": data.get("message", "风控拦截，暂时无法验证"),
                    "reason": "blocked",
                }
            # 其它非 0 码（如 -101 未登录、-400 请求错误等）一律视为登录态失效
            return {
                "login": False,
                "uname": "",
                "code": code if code is not None else -1,
                "msg": data.get("message", "登录态校验失败"),
                "reason": "expired" if code == -101 else "blocked",
            }
        except Exception as e:
            return {"login": False, "uname": "", "code": -1, "msg": str(e), "reason": "error"}

    def get_self_info(self):
        """获取当前登录用户的完整信息（nav 接口）。
        返回 dict: {login, uid, name, face, level}
        未登录或请求失败时 login=False。
        """
        if not self.sessdata:
            return {"login": False, "uid": 0, "name": "", "face": "", "level": 0}
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/nav",
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
            if data.get("code") == 0 and data.get("data"):
                d = data["data"]
                return {
                    "login": bool(d.get("isLogin")),
                    "uid": d.get("mid", 0),
                    "name": d.get("uname", ""),
                    "face": (d.get("face", "") or "").replace("http://", "https://"),
                    "level": (d.get("level_info") or {}).get("current_level", 0),
                }
        except Exception:
            pass
        return {"login": False, "uid": 0, "name": "", "face": "", "level": 0}

    # -------------------- 扫码登录（二维码）--------------------

    def qr_generate(self):
        """生成 B站 二维码登录票据。

        调用 passport 的 qrcode/generate 接口拿到：
          - qrcode_key：32位密钥（轮询时用，180秒超时）
          - url：二维码内容（需编码成图片给用户扫）
        返回 dict: {qrcode_key, url}
        失败抛出 Exception（含友好原因）。
        """
        try:
            resp = self.session.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                timeout=10, verify=VERIFY_SSL,
            )
            data = resp.json()
        except Exception as e:
            raise Exception(f"获取登录二维码失败（网络错误）: {e}")
        if data.get("code") != 0:
            raise Exception(f"获取登录二维码失败: {data.get('message', '未知错误')}")
        d = data.get("data") or {}
        key = d.get("qrcode_key")
        url = d.get("url")
        if not key or not url:
            raise Exception("获取登录二维码失败：返回数据缺少 qrcode_key / url")
        return {"qrcode_key": key, "url": url}

    def qr_poll(self, qrcode_key):
        """轮询扫码状态。

        code 含义：
          0    成功（data.url 里含登录态 cookie，从响应头 set-cookie 提取完整 cookie 串）
          86038 二维码已失效（需重新生成）
          86090 已扫码，待确认
          86101 未扫码
        返回 dict:
          {code(int), status(str: 'scanning'|'confirming'|'expired'|'success'|'unknown'),
           message(str), cookie(str|None)}
        cookie 仅在成功时返回完整 cookie 串（SESSDATA;bili_jct;DedeUserID...）。
        """
        try:
            resp = self.session.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                params={"qrcode_key": qrcode_key},
                timeout=10, verify=VERIFY_SSL,
            )
            data = resp.json()
        except Exception as e:
            raise Exception(f"轮询扫码状态失败（网络错误）: {e}")
        code = data.get("code")
        msg = data.get("message", "")
        # 从响应头 set-cookie 提取完整 cookie 串（仅成功时服务端会下发）
        cookie = None
        if code == 0:
            cookie = _extract_cookie_from_headers(resp.headers)
            # 关键收紧：B站 在部分情况下（如已登录态复用、仅下发 buvid 指纹）
            # 即便未真正扫码确认也会返回 code=0，但 cookie 里没有 SESSDATA。
            # 必须以“拿到 SESSDATA 登录态”作为成功判据，否则视为未扫码继续轮询。
            if not cookie or "SESSDATA=" not in cookie:
                code = 86101  # 回退为“未扫码”，继续轮询
                cookie = None
        # 状态码 → 友好分类（与官方定义一致）
        if code == 0:
            status = "success"
        elif code == 86090:
            status = "confirming"
        elif code == 86038:
            status = "expired"
        elif code == 86101:
            status = "scanning"
        else:
            status = "unknown"
        return {"code": code, "status": status, "message": msg, "cookie": cookie}

    def get_watch_later(self, page_size=40):
        """获取登录用户的『稍后再看』列表（需登录）。
        返回标准化视频列表：[{aid,bvid,title,cover,duration,owner_name,owner_mid,pubdate,view,progress}]
        """
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/v2/history/toview",
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"获取稍后再看失败: {e}")
        if data.get("code") != 0:
            raise Exception(self._friendly_error(data, "获取稍后再看"))
        items = (data.get("data") or {}).get("list", []) or []
        result = []
        for it in items[:page_size]:
            if not isinstance(it, dict):
                continue
            owner = it.get("owner") or {}
            result.append({
                "aid": it.get("aid"),
                "bvid": it.get("bvid", ""),
                "title": it.get("title", ""),
                "cover": it.get("pic", ""),
                "duration": it.get("duration", 0),
                "owner_name": owner.get("name", ""),
                "owner_mid": owner.get("mid", ""),
                "pubdate": it.get("pubdate", 0),
                "view": (it.get("stat") or {}).get("view", 0),
                "progress": it.get("progress", 0),
            })
        return result

    def get_favorites(self):
        """获取登录用户创建的收藏夹列表，每个收藏夹附带其全部资源（需登录）。
        逐个收藏夹翻页拉取（B站 fav/resource/list 的 ps 上限为 20），直到拉完全部或达安全上限。
        返回 [{id,title,media_count,cover,items:[...]}]，items 结构与稍后再看一致（含 bvid/title/cover/duration 等）。
        """
        self_info = self.get_self_info()
        up_mid = self_info.get("uid")
        if not up_mid:
            raise Exception("未获取到登录用户UID，请确认 SESSDATA 有效")
        # 1) 列出该用户创建的收藏夹
        try:
            fparams = self._sign_wbi({"up_mid": up_mid, "type": 0})
            fdata = self._api_get(
                "https://api.bilibili.com/x/v3/fav/folder/created/list-all",
                params=fparams,
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"获取收藏夹列表失败: {e}")
        if fdata.get("code") != 0:
            raise Exception(self._friendly_error(fdata, "获取收藏夹列表"))
        folders = (fdata.get("data") or {}).get("list", []) or []
        result = []
        for f in folders:
            fid = f.get("id")
            folder_items = []
            # 2) 逐个收藏夹翻页拉取全部资源
            #    B站 fav/resource/list 的 ps 上限为 20，故以 ps=20 分页，pn 递增直到拉完或达安全上限。
            media_count = f.get("media_count", 0)
            pn = 1
            while True:
                try:
                    rparams = self._sign_wbi({
                        "media_id": fid,
                        "pn": pn,
                        "ps": 20,
                        "platform": "web",
                    })
                    rdata = self._api_get(
                        "https://api.bilibili.com/x/v3/fav/resource/list",
                        params=rparams,
                        extra_headers={"Referer": f"https://space.bilibili.com/{up_mid}/favlist"},
                    )
                    if rdata.get("code") != 0:
                        break
                    medias = (rdata.get("data") or {}).get("medias", []) or []
                    if not medias:
                        break
                    for m in medias:
                        if not isinstance(m, dict):
                            continue
                        upper = m.get("upper") or {}
                        folder_items.append({
                            "aid": m.get("id"),
                            "bvid": m.get("bvid", ""),
                            "title": m.get("title", ""),
                            "cover": m.get("cover", ""),
                            "duration": m.get("duration", 0),
                            "owner_name": upper.get("name", ""),
                            "owner_mid": upper.get("mid", ""),
                            "pubtime": m.get("pubtime", 0),
                            "collect": (m.get("cnt_info") or {}).get("collect", 0),
                        })
                    # 拉完条件：已达声明的 media_count，或本页不足 20 条（说明已到末页）
                    if (media_count and len(folder_items) >= media_count) or len(medias) < 20:
                        break
                    pn += 1
                    if pn > 50:  # 安全上限，避免极端情况下死循环
                        break
                except Exception:
                    break  # 单个收藏夹某页失败不阻断其余
            result.append({
                "id": fid,
                "title": f.get("title", ""),
                "media_count": f.get("media_count", 0),
                "cover": f.get("cover", ""),
                "items": folder_items,
            })
        return result

    def get_play_url(self, bvid, cid, qn=80):
        """获取视频播放地址。带多级降级，尽量保证能拿到可用流：
           DASH 1080P → DASH 720P → DASH 480P → FLV 480P(单文件兜底)。
           每次请求都检测返回的数据是否真的含可用视频流，全部失败才报错。
        """
        # (fnval, qn, 说明) —— DASH(fnval=16)画质最好但需合并；
        # 最后的 FLV(fnval=1) 单文件无需合并，且风控相对宽松，作为兜底。
        # qn 为用户选择的"期望最高画质"，实际返回受账号等级（大会员等）限制；
        # 按从高到低逐级降级请求，保证拿到账号可达的最高画质且不超过所选上限。
        # fnval=4048 = DASH(16)|4K(64)|HDR(128)|Dolby(256)|DolbyAudio(512)|臻彩(1024)|8K(2048)
        # DASH_QNS 已提升为模块级常量（与 QN_LABEL 同一数据源，见文件开头 QN_TABLE）
        chosen = qn if qn in QN_LABEL else 80
        dash_qns = [q for q in DASH_QNS if q <= chosen] or [16]
        attempts = [(4048, q, f"DASH {QN_LABEL.get(q, q)}") for q in dash_qns]
        # FLV 单文件兜底（无需合并、风控宽松）；画质不超过所选上限（最低 480P）
        flv_qn = min(chosen, 32)
        flv_label = "FLV 480P" if flv_qn >= 32 else f"FLV {QN_LABEL.get(flv_qn, flv_qn)}"
        attempts.append((1, flv_qn, flv_label))
        last_err = None
        for fnval, q, label in attempts:
            try:
                data = self._api_get(
                    "https://api.bilibili.com/x/player/playurl",
                    params={"bvid": bvid, "cid": cid, "qn": q,
                            "fnval": fnval, "fourk": 1},
                    extra_headers={"Referer": "https://www.bilibili.com/"},
                )
                if data.get("code") != 0:
                    last_err = self._friendly_error(data, f"获取播放地址[{label}]")
                    continue
                d = data.get("data") or {}
                # 必须真的含可用流才算成功：空 dash/durl 不能当成功，否则 FLV 兜底永不执行
                dash = d.get("dash")
                durl = d.get("durl")
                has_stream = bool(
                    (dash and (dash.get("video") or dash.get("durl")))
                    or durl
                )
                if has_stream:
                    return d
                last_err = f"接口返回空数据[{label}]（可能是未登录或视频受限）"
            except Exception as e:
                # 原始异常可能含签名 URL（SESSDATA/buvid 等敏感 query），脱敏后再记录
                last_err = _redact_error_text(str(e))
                continue
        raise Exception(
            f"无法获取下载地址：{last_err}。"
            f"请确认：①已设置【有效且未过期】的 SESSDATA；"
            f"②该视频不是大会员/付费专享；③账号未被风控限制。"
        )

    def download_video(self, bvid, base_dir, task_id=None, qn=None,
                       folder_template=None, file_template=None, extra_vars=None,
                       max_duration=0, num_threads=3, target_page=None,
                       use_stage=True, cache_root=None, max_pages=0):
        """下载视频完整流程，支持多P（分P）视频。

        - target_page=None：下载全部分P，每P一个独立文件（修复"只下第一P"）。
        - target_page=N（1-based）：只下载第 N 集。
        - max_duration：单P超长则跳过；多P时跳过该P，单P时整体跳过；0=不限。
        - max_pages：仅下载前 N 集（1-based 截断）；0=不限。用于自动监控防爆盘
          （如监控的 UP 发长番剧，避免一次性下几十 G）。与 target_page 互斥，
          target_page 优先级更高。
        """
        if is_cancelled(task_id):
            raise DownloadCancelled()
        update_task(task_id, "downloading", 0, "正在获取视频信息...")
        os.makedirs(base_dir, exist_ok=True)

        info = self.get_video_info(bvid)
        title_raw = info.get("title", bvid)
        pic = info.get("pic", "")

        # 分P列表（view 接口返回 pages；没有则退化为单P）
        pages = info.get("pages") or []
        if not pages:
            pages = [{"page": 1, "cid": info.get("cid"), "part": title_raw,
                      "duration": info.get("duration", 0)}]
        # 原始是否多P：决定单集下载时是否追加 _P{n} 文件名后缀
        is_multi_source = len(pages) > 1
        # 指定只下某一P（优先级高于 max_pages）
        if target_page:
            pages = [p for p in pages if p.get("page") == int(target_page)]
            if not pages:
                raise Exception(f"未找到第 {target_page} 集")
        elif max_pages and max_pages > 0:
            # 仅下前 N 集（防爆盘，常用于自动监控）
            pages = pages[:int(max_pages)]
            if not pages:
                raise Exception(f"未找到前 {max_pages} 集内容")

        total_pages = len(pages)

        # 时长检查：单P超长->整体异常；多P超长->跳过该P
        if max_duration:
            if total_pages == 1:
                dur_sec = int(pages[0].get("duration", 0) or 0)
                if dur_sec / 60 > max_duration:
                    raise Exception(
                        f"视频时长 {int(dur_sec / 60)} 分 {int(dur_sec % 60)} 秒，"
                        f"超过设置上限 {max_duration} 分钟，已自动跳过"
                    )
            else:
                keep = []
                for p in pages:
                    pdur = int(p.get("duration", 0) or 0)
                    if pdur / 60 > max_duration:
                        update_task(task_id, "downloading", 0, f"P{p.get('page')} 时长超上限，跳过")
                    else:
                        keep.append(p)
                pages = keep
                total_pages = len(pages)
                if total_pages == 0:
                    raise Exception(f"所有分P均超过 {max_duration} 分钟上限，已跳过")

        if total_pages == 0:
            raise Exception("没有可下载的分P")

        # ===== 命名模板渲染（文件夹与基础文件名，对所有P共用）=====
        try:
            owner = info.get("owner", {}) or {}
            pubdate_ts = info.get("pubdate", 0)
            template_vars = {
                "avTitle": title_raw,
                "UpName": owner.get("name", ""),
                "bvid": bvid,
                "qn": str(qn) if qn else "",
                "uid": str(owner.get("mid", "")),
                "dynType": "普通视频",
            }
            if pubdate_ts:
                t = time.localtime(int(pubdate_ts))
                template_vars["pubdate"] = time.strftime("%Y-%m-%d", t)
                template_vars["pubtime"] = time.strftime("%H-%M-%S", t)
            if extra_vars:
                template_vars.update(extra_vars)
            if folder_template == "__FLAT__":
                # 特殊标记：不套子文件夹（用于「我的」来源：稍后再看/收藏夹，目录由调用方组织）
                folder_path = ""
            else:
                folder_path = render_template(folder_template or "视频", template_vars)
            folder_path = folder_path.replace("\\", "/").strip("/")
            file_name = render_template(file_template or "avTitle", template_vars)
            file_name = os.path.basename(file_name.replace("\\", "/").rstrip("/"))
            if not file_name.strip():
                file_name = sanitize_filename(title_raw)
            rel_path = folder_path + "/" + file_name if folder_path else file_name

            out_dir = os.path.join(base_dir, os.path.dirname(rel_path)) if "/" in rel_path else base_dir
            # 统一路径分隔符：render_template 内部用 "/" 拼子目录，os.path.join 用系统分隔符，
            # 不规整会出现 "来源\模板/文件" 混用 \ 与 / 的情况（Windows 能跑但不干净）。
            out_dir = os.path.normpath(out_dir)
            base_name = os.path.basename(rel_path) or sanitize_filename(title_raw)
        except Exception as e:
            raise Exception(f"命名模板渲染失败：{e}")
        os.makedirs(out_dir, exist_ok=True)

        # ===== 缓存中转：分段下载与合并都在临时缓存目录完成，合并成功后才移入最终保存位置 =====
        # 这样保存目录（可能在同步盘上）绝不会出现半成品 .m4s / 不完整 .mp4。
        final_mp4 = os.path.join(out_dir, base_name + ".mp4")
        if _valid_video_file(final_mp4):
            update_task(task_id, "done", 100, f"文件已存在，跳过: {base_name}.mp4")
            return final_mp4
        stage = None
        if use_stage:
            # 并发隔离：无 task_id 的单次下载用 uuid，避免多个任务都落到 "single" 互相删目录
            stage_tag = str(task_id) if task_id else uuid.uuid4().hex
            stage = os.path.join(cache_root or tempfile.gettempdir(),
                                 "bili_cache", stage_tag)
            os.makedirs(stage, exist_ok=True)

        # 下载主体（封面 + 逐P）统一包在 try/finally 中：成功则把合并好的文件从缓存移入保存位置，
        # 失败/取消则清理缓存目录，保证保存目录始终零残留。
        try:
            # 下载封面图（仅一次，第一P）
            if pic:
                try:
                    cover_path = os.path.join(out_dir, f"{base_name}_封面.jpg")
                    if stage:
                        cover_stage = os.path.join(stage, f"{base_name}_封面.jpg")
                        self._download_file_simple(pic, cover_stage)
                        shutil.move(cover_stage, cover_path)
                    else:
                        self._download_file_simple(pic, cover_path)
                except Exception:
                    pass

            # 逐P下载
            downloaded_files = []
            skipped_no_cid = []   # 缺失 cid 被跳过的分P（用于兜底判定，绝不能静默当成功）
            for idx, p in enumerate(pages):
                if is_cancelled(task_id):
                    raise DownloadCancelled()
                page_no = p.get("page", idx + 1)
                cid = p.get("cid")
                if not cid:
                    # 以前直接 continue：所有分P都缺 cid 时循环空转，随后无条件标记 done
                    # 并写入历史 —— 任务显示「下载完成：共 0 个分P」，磁盘上只有一个空目录，
                    # 而且历史已记录导致此后再也提交不了。这里记下来，循环结束后兜底抛错。
                    skipped_no_cid.append(page_no)
                    continue
                part = p.get("part", "") or ""
                # 本P文件名（多P源追加 _P{n} 与分集标题；单集下载多P视频时也加后缀）
                page_base = base_name
                if is_multi_source:
                    suffix = f"_P{page_no}"
                    if part and part != title_raw:
                        suffix += f"_{sanitize_filename(part)}"
                    page_base = base_name + suffix
                # 已下载则跳过（按最终保存路径判断，缓存模式同样适用）
                final_out_path = os.path.join(out_dir, page_base + ".mp4")
                if _valid_video_file(final_out_path):
                    downloaded_files.append(final_out_path)
                    continue
                # 进度区间（按页码均分 0-100）
                p_base = int(100 * idx / total_pages)
                p_span = int(100 / total_pages)

                update_task(task_id, "downloading", p_base, f"正在获取播放地址… [P{page_no}/{total_pages}]")
                play_data = self.get_play_url(bvid, cid, qn=qn)
                qn_label = _qn_label_from_play(play_data)

                update_task(task_id, "downloading", p_base,
                            f"正在下载 P{page_no}/{total_pages}" + (f" {part}" if part else ""),
                            quality=qn_label or None)
                stage_dir = stage if stage else out_dir
                if "dash" in play_data:
                    out = self._download_dash(play_data["dash"], stage_dir, page_base, task_id,
                                              num_threads, progress_base=p_base, progress_span=p_span)
                elif "durl" in play_data:
                    out = self._download_durl(play_data["durl"], stage_dir, page_base, task_id,
                                              num_threads, progress_base=p_base, progress_span=p_span)
                else:
                    raise Exception(f"P{page_no} 无法获取下载地址，可能需要登录B站")
                if stage:
                    final_out = os.path.join(out_dir, os.path.basename(out))
                    # 保存目录可能被网盘同步的“清理空目录”并发删掉，移入前重建
                    os.makedirs(os.path.dirname(final_out), exist_ok=True)
                    shutil.move(out, final_out)
                    downloaded_files.append(final_out)
                else:
                    downloaded_files.append(out)

            # 一个文件都没产出就不能算成功：否则 server 会照常写历史（标记已下载），
            # 用户看到的是「下载完成」，磁盘上却什么都没有，且永远无法重下。
            if not downloaded_files:
                if skipped_no_cid:
                    raise Exception(
                        f"没有可下载的分P：{len(skipped_no_cid)} 个分P缺少 cid"
                        f"（P{',P'.join(str(n) for n in skipped_no_cid[:5])}"
                        f"{' 等' if len(skipped_no_cid) > 5 else ''}），"
                        f"视频信息可能不完整，请稍后重试"
                    )
                raise Exception("没有下载到任何分P（全部被跳过或已失效），请检查视频是否可访问")

            update_task(task_id, "done", 100,
                        f"下载完成：共 {len(downloaded_files)} 个分P" if total_pages > 1 else "下载完成")
            return downloaded_files[0] if len(downloaded_files) == 1 else downloaded_files
        finally:
            if stage:
                # 只删自己专属的 stage 目录，绝不碰其它并发任务
                shutil.rmtree(stage, ignore_errors=True)

    def _candidate_urls(self, stream):
        """从单个流里收集所有候选下载地址（baseUrl + backupUrl），
        并按可达性排序：upos 节点优先，mcdn 节点垫后。"""
        if not stream:
            return []
        urls = []
        u = stream.get("baseUrl") or stream.get("base_url")
        if u:
            urls.append(u)
        backup = stream.get("backupUrl") or stream.get("backup_url")
        if backup and isinstance(backup, str):
            backup = [backup]
        if isinstance(backup, list):
            for b in backup:
                if b and b not in urls:
                    urls.append(b)
        if len(urls) > 1:
            urls = _sort_cdn_urls(urls)
        return urls

    def _download_dash(self, dash, save_dir, title, task_id, num_threads=3, progress_base=0, progress_span=100):
        """下载 DASH 格式：视频流+音频流分别下载，再用FFmpeg合并。
        progress_base/progress_span：多P时把本P进度映射到整体 0-100 区间。"""
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise Exception("未找到FFmpeg，无法合并音视频流。请确认FFmpeg已安装")

        # 选画质最高的视频流
        videos = dash.get("video", [])
        if not videos:
            raise Exception("没有可用的视频流")
        video_stream = max(videos, key=lambda x: x.get("id", 0))

        # 选码率最高的音频流（原实现恒取第一条=最低码率）
        audios = dash.get("audio", [])
        audio_stream = max(
            audios,
            key=lambda x: int(x.get("bandwidth") or x.get("id") or 0),
        ) if audios else None

        video_url = self._candidate_urls(video_stream)
        audio_url = self._candidate_urls(audio_stream) if audio_stream else []

        video_path = os.path.join(save_dir, f"{title}_video.m4s")
        audio_path = os.path.join(save_dir, f"{title}_audio.m4s")
        output_path = os.path.join(save_dir, f"{title}.mp4")

        # 如果已下载过，跳过
        if _valid_video_file(output_path):
            update_task(task_id, "downloading", progress_base + progress_span, f"文件已存在: {title}.mp4")
            return output_path

        # 下载视频流（进度映射进本P区间）
        vb = progress_base + progress_span * 0.03
        ve = progress_base + progress_span * 0.50
        update_task(task_id, "downloading", int(vb), f"正在下载视频流: {title}")
        self._download_file(video_url, video_path, task_id, "下载视频流", int(vb), int(ve), num_threads)

        if audio_url:
            ab = progress_base + progress_span * 0.50
            ae = progress_base + progress_span * 0.80
            update_task(task_id, "downloading", int(ab), f"正在下载音频流: {title}")
            self._download_file(audio_url, audio_path, task_id, "下载音频流", int(ab), int(ae), num_threads)

            update_task(task_id, "merging", int(progress_base + progress_span * 0.80), f"正在合并音视频: {title}")
            self._merge_av(ffmpeg, video_path, audio_path, output_path, task_id=task_id)

            # 清理临时文件
            for tmp in (video_path, audio_path):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        else:
            # 没有独立音频流：直接把视频流当成品。
            # 这里必须用 shutil.move 而不是 os.rename：save_dir 在缓存中转模式下是
            # tempfile.gettempdir()（多见于 /tmp，常是 tmpfs 或独立分区），而最终保存
            # 目录在下载盘上 —— 跨文件系统时 os.rename 必抛
            # [Errno 18] Invalid cross-device link，导致所有「无独立音轨」的视频必然失败。
            # shutil.move 内部会先尝试 rename，遇 EXDEV 自动退化为 copy+unlink。
            shutil.move(video_path, output_path)

        update_task(task_id, "downloading", progress_base + progress_span, f"完成: {title}.mp4")
        return output_path

    def _merge_av(self, ffmpeg, video_path, audio_path, output_path, task_id=None):
        """用FFmpeg合并视频和音频。

        task_id 只用于给 ffmpeg 日志文件起名，避免并发任务互相覆盖。0f54046 引入
        _log_tag 时漏加了这个形参，函数体里直接引用 task_id 会 NameError——
        而 NameError 不在 RETRYABLE_CODES 里，表现成「未知下载错误」直接失败，
        所有需要合并音视频的下载（即几乎所有 DASH 视频）全部下不动。
        """
        # 检查文件是否存在
        if not os.path.isfile(ffmpeg):
            raise Exception("FFmpeg可执行文件不存在，请检查安装路径")
        if not os.path.isfile(video_path):
            raise Exception("视频流文件不存在")
        if not os.path.isfile(audio_path):
            raise Exception("音频流文件不存在")

        # 删除可能存在的旧输出文件
        if os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass

        # FFmpeg 日志文件（用文件重定向代替管道，避免 Windows/沙箱编码问题）
        # 日志名含唯一标识，避免并发任务互相覆盖（无 task_id 时用 uuid）
        _log_tag = "t%s_%s" % (task_id if task_id else "s", uuid.uuid4().hex[:8])
        log_file = os.path.join(os.path.dirname(output_path), "_ffmpeg_%s.log" % _log_tag)

        # 先尝试直接复制流（最快，不重新编码）
        cmd = [ffmpeg, "-y", "-i", video_path, "-i", audio_path,
               "-c:v", "copy", "-c:a", "copy", output_path]
        try:
            with open(log_file, "w") as errf:
                result = subprocess.run(cmd, stdout=errf, stderr=subprocess.STDOUT, timeout=FFMPEG_TIMEOUT)
        except Exception as e:
            raise Exception(f"FFmpeg启动失败: {e}")

        if result.returncode == 0:
            # 清理日志文件
            try:
                os.remove(log_file)
            except OSError:
                pass
            return

        # 读取第一次失败的日志
        err1 = ""
        try:
            with open(log_file, "r", errors="replace") as f:
                err1 = f.read()[-300:]
        except OSError:
            err1 = "(无法读取日志)"

        # 删除第一次可能产生的部分输出文件
        if os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass

        # 直接复制失败，改用 aac 编码音频
        cmd2 = [ffmpeg, "-y", "-i", video_path, "-i", audio_path,
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", output_path]
        try:
            with open(log_file, "w") as errf:
                result2 = subprocess.run(cmd2, stdout=errf, stderr=subprocess.STDOUT, timeout=FFMPEG_TIMEOUT)
        except Exception as e:
            raise Exception(f"FFmpeg启动失败(第二次): {e}")

        if result2.returncode == 0:
            # 清理日志文件
            try:
                os.remove(log_file)
            except OSError:
                pass
            return

        # 两次都失败，读取错误信息
        err2 = ""
        try:
            with open(log_file, "r", errors="replace") as f:
                err2 = f.read()[-500:]
        except OSError:
            err2 = "(无法读取日志)"
        raise Exception(f"FFmpeg合并失败: {err2}（首次尝试 copy 流也失败: {err1}）")

    def _download_durl(self, durl_list, save_dir, title, task_id, num_threads=3, progress_base=0, progress_span=100):
        """下载旧格式（单文件，不分音视频）。progress_base/progress_span 同 _download_dash。"""
        output_path = os.path.join(save_dir, f"{title}.mp4")
        if _valid_video_file(output_path):
            update_task(task_id, "downloading", progress_base + progress_span, f"文件已存在: {title}.mp4")
            return output_path
        if len(durl_list) == 1:
            urls = self._candidate_urls(durl_list[0])
            self._download_file(urls, output_path, task_id, "下载视频",
                                int(progress_base + progress_span * 0.03),
                                int(progress_base + progress_span * 0.95), num_threads)
        else:
            # 多分段：逐个下载后合并
            seg_paths = []
            for i, seg in enumerate(durl_list):
                seg_path = os.path.join(save_dir, f"{title}_part{i}.mp4")
                urls = self._candidate_urls(seg)
                self._download_file(
                    urls, seg_path, task_id, f"下载第{i+1}段",
                    int(progress_base + progress_span * 0.03),
                    int(progress_base + progress_span * 0.80), num_threads
                )
                seg_paths.append(seg_path)
            # 用FFmpeg合并分段
            ffmpeg = find_ffmpeg()
            if ffmpeg and len(seg_paths) > 1:
                update_task(task_id, "merging", int(progress_base + progress_span * 0.80), "正在合并分段视频")
                cmd = [ffmpeg, "-y", "-i", "concat:" + "|".join(seg_paths), "-c", "copy", output_path]
                _merged = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT)
                if _merged.returncode != 0:
                    _err = _merged.stderr.decode("utf-8", "replace")[-500:] if _merged.stderr else ""
                    raise RuntimeError(f"分段合并失败(ffmpeg returncode={_merged.returncode}): {_err}")
                for sp in seg_paths:
                    try:
                        os.remove(sp)
                    except OSError:
                        pass
            elif len(seg_paths) > 1:
                # 无 ffmpeg 时多分段只留第一段是静默丢数据，明确报错
                raise RuntimeError("多分段视频需要 ffmpeg 才能合并（当前未找到 ffmpeg）")
            elif seg_paths:
                # 单分段：直接转正。用 shutil.move 而非 os.rename：
                # ① 目标已存在时 Windows 的 os.rename 会抛 FileExistsError；
                # ② seg 与最终路径虽同在 save_dir，但 save_dir 自身也可能是挂载点边界，
                #    shutil.move 会自己处理 EXDEV。
                shutil.move(seg_paths[0], output_path)
        update_task(task_id, "downloading", progress_base + progress_span, f"完成: {title}.mp4", quality="480P")
        return output_path

    def _download_file(self, url, filepath, task_id, message, start_pct, end_pct, num_threads=3):
        """下载文件，带进度跟踪与多源回退。
        url 可为单个地址或候选地址列表；列表时优先 upos 节点，
        遇到网络层连接/超时错误（curl 7/28）自动换下一个候选源再试。
        """
        candidates = url if isinstance(url, (list, tuple)) else [url]
        if len(candidates) > 1:
            candidates = _sort_cdn_urls(candidates)
        RETRY = 3  # 每个候选源最多重试次数（应对间歇性 HTTP/2 流错误 curl (92) 等）
        last_err = None
        for idx, cur_url in enumerate(candidates, 1):
            for attempt in range(RETRY):
                try:
                    self._download_file_impl(
                        cur_url, filepath, task_id, message,
                        start_pct, end_pct, num_threads, idx, len(candidates),
                    )
                    return
                except Exception as e:
                    last_err = e
                    # 仅网络层连接/超时/传输错误才重试；鉴权/风控/文件类错误直接抛出
                    if not _is_conn_error(e):
                        raise
                    # 连接/传输错误：先同地址重试，用完重试次数再换下一个候选源
                    if task_id:
                        if attempt + 1 < RETRY:
                            update_task(task_id, "downloading", start_pct,
                                        f"{message}（源{idx}/{len(candidates)} 传输中断，重试 {attempt+1}/{RETRY}...）")
                        elif idx < len(candidates):
                            update_task(task_id, "downloading", start_pct,
                                        f"{message}（源{idx}失败，换备用源...）")
        raise Exception(f"{message}失败：下载源连接/传输不稳定，已重试仍失败（{last_err}）")

    def _download_file_impl(self, url, filepath, task_id, message, start_pct, end_pct, num_threads, src_idx, src_total):
        """单地址实际下载（供 _download_file 多源回退调用）。"""
        src_tag = f" [源{src_idx}/{src_total}]" if src_total > 1 else ""
        headers = {**DEFAULT_HEADERS, "Referer": "https://www.bilibili.com/"}
        resp = self.session.get(url, stream=True, headers=headers, timeout=30, verify=VERIFY_SSL)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))

        # 确保输出目录存在（保险，避免并发/子文件夹场景下的 [Errno 2]）
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)

        # 空间预检：分包（多线程）时磁盘要能同时容纳全部分段 + 合并产物
        need = total * 2 if (total and num_threads > 1) else total
        _ensure_disk_space(os.path.dirname(filepath) or ".", need, task_id)

        # 小于 5MB 或单线程或限速 → 直接下载（限速时强制单线程）
        if total < 5 * 1024 * 1024 or num_threads <= 1 or (self.speed_limit > 0):
            if self.speed_limit > 0 and num_threads > 1:
                update_task(task_id, "downloading", 0, "限速模式：已自动切换单线程")
                num_threads = 1
            downloaded = 0
            last_update = 0
            # 速度计量
            speed_samples = []
            speed_bytes_done = 0
            speed_sec_start = time.time()
            with open(filepath, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 512):
                    f.write(chunk)
                    downloaded += len(chunk)
                    # 限速：确保每秒不超过 speed_limit KB
                    if self.speed_limit > 0:
                        speed_bytes_done += len(chunk)
                        elapsed = time.time() - speed_sec_start
                        if elapsed >= 1.0:
                            speed_bytes_done = 0
                            speed_sec_start = time.time()
                        else:
                            target_bytes = self.speed_limit * 1024 * (elapsed + 0.001)
                            if speed_bytes_done > target_bytes:
                                sleep_time = speed_bytes_done / (self.speed_limit * 1024) - elapsed
                                if sleep_time > 0.001:
                                    time.sleep(sleep_time)
                    if is_cancelled(task_id):
                        raise DownloadCancelled()
                    if task_id and total > 0:
                        now = time.time()
                        if now - last_update > 0.5:
                            ratio = downloaded / total
                            progress = round(start_pct + ratio * (end_pct - start_pct))
                            speed_samples.append((now, downloaded))
                            speed_samples = [(ts, db) for ts, db in speed_samples if now - ts <= 2]
                            speed = 0
                            eta = 0
                            if len(speed_samples) >= 2:
                                first_ts, first_db = speed_samples[0]
                                last_ts, last_db = speed_samples[-1]
                                elapsed_sp = last_ts - first_ts
                                if elapsed_sp > 0:
                                    speed = (last_db - first_db) / elapsed_sp
                                    remaining = total - downloaded
                                    eta = remaining / speed if speed > 0 else 0
                            if speed >= 1048576:
                                speed_str = f"{speed/1048576:.1f} MB/s"
                            elif speed >= 1024:
                                speed_str = f"{speed/1024:.0f} KB/s"
                            elif speed > 0:
                                speed_str = f"{speed:.0f} B/s"
                            else:
                                speed_str = ""
                            msg = f"{message}{src_tag} ({progress}%)"
                            if speed_str:
                                msg += f" {speed_str}"
                                if eta > 0:
                                    eta_str = f"{int(eta//60)}分{int(eta%60)}秒" if eta >= 60 else f"{int(eta)}秒"
                                    msg += f" 剩余{eta_str}"
                            update_task(task_id, "downloading", progress, msg)
                            last_update = now
            # 落地字节数校验：HTTP 200 不等于完整下载，正文长度不符视为失败
            if total > 0 and downloaded != total:
                raise RuntimeError(
                    f"下载字节数不符：期望 {total}，实际 {downloaded}（源文件不完整）"
                )
            update_task(task_id, "downloading", end_pct, f"{message}{src_tag} 完成")
            return

        # === 多线程分段下载 ===
        n = min(num_threads, 8)
        chunk_size = total // n
        part_files = []
        threads_list = []
        progress_lock = threading.Lock()
        finished = [0] * n
        total_done = [0]
        err_box = []  # 收集分段线程异常（子线程异常不会自动冒泡到主线程）
        mt_start = time.time()  # 多线程开始时间，用于速度估算

        def _dl_part(i, start, end):
            part_path = filepath + f".part{i}"
            part_files.append(part_path)
            hdrs = {**headers, "Range": f"bytes={start}-{end}"}
            try:
                # 确保分段文件所在目录存在（保险）
                os.makedirs(os.path.dirname(part_path) or ".", exist_ok=True)
                r = self.session.get(url, headers=hdrs, timeout=60, verify=VERIFY_SSL, stream=True)
                r.raise_for_status()
                if r.status_code != 206:
                    raise RuntimeError(f"分段下载失败：期望 HTTP 206，实际 {r.status_code}")
                expect_part = end - start + 1
                part_bytes = 0
                with open(part_path, "wb") as pf:
                    for chunk in r.iter_content(chunk_size=1024 * 512):
                        pf.write(chunk)
                        part_bytes += len(chunk)
                        if is_cancelled(task_id):
                            raise DownloadCancelled()
                if part_bytes != expect_part:
                    raise RuntimeError(
                        f"分段{i}字节数不符：期望 {expect_part}，实际 {part_bytes}"
                    )
                with progress_lock:
                    finished[i] = 1
                    total_done[0] += 1
                    if task_id:
                        pct = round(start_pct + total_done[0] / n * (end_pct - start_pct))
                        done_segs = total_done[0]
                        down_bytes = done_segs * (total // n)
                        elapsed = time.time() - mt_start
                        speed = down_bytes / elapsed if elapsed > 0 else 0
                        remaining = total - down_bytes
                        eta = remaining / speed if speed > 0 else 0
                        msg = f"{message}{src_tag} ({total_done[0]}/{n})"
                        if speed >= 1048576:
                            msg += f" {speed/1048576:.1f} MB/s"
                        elif speed >= 1024:
                            msg += f" {speed/1024:.0f} KB/s"
                        if eta > 0:
                            eta_str = f"{int(eta//60)}分{int(eta%60)}秒" if eta >= 60 else f"{int(eta)}秒"
                            msg += f" 剩余{eta_str}"
                        update_task(task_id, "downloading", pct, msg)
            except DownloadCancelled:
                # 取消必须原样透传：以前它被下面的 except Exception 一起包成普通
                # Exception，主线程 raise 出去后 server 的 except DownloadCancelled
                # 永不命中，用户点「取消」得到的是「下载失败」而不是「已取消」，
                # 还会白白进入自动重试流程。
                err_box.append(DownloadCancelled())
                return
            except Exception as e:
                err_box.append(Exception(f"分段{i}下载失败: {e}"))
                return

        # 启动分段下载线程
        for i in range(n):
            seg_start = i * chunk_size
            seg_end = seg_start + chunk_size - 1 if i < n - 1 else total - 1
            t = threading.Thread(target=_dl_part, args=(i, seg_start, seg_end), daemon=True)
            t.start()
            threads_list.append(t)
        for t in threads_list:
            t.join()
        # 任意分段下载失败 -> 主线程抛出，避免合并出损坏文件（子线程异常不会自动冒泡）
        if err_box:
            raise err_box[0]
        # 任意分段被取消 -> 终止合并，让 DownloadCancelled 冒泡到 server.run
        if task_id and is_cancelled(task_id):
            raise DownloadCancelled()

        # 合并分段
        #
        # 必须分块流式拷贝，**不能** pf.read() 一次性读完：分段大小约为
        # total/n（2 线程下即文件一半），而 B 站高码率视频单个就有数百 MB，
        # 一次读入会让进程内存瞬间涨到「一个分段的大小」。在内存吃紧的机器上
        # （例如 1.7G 小云主机）这一步足以直接触发内核 OOM，表现为下载到
        # 99% 时进程被杀、文件半途而废。改成固定 1MB 分块后，内存占用与文件
        # 大小无关，恒为常数。
        merged_bytes = 0
        with open(filepath, "wb") as out:
            for i in range(n):
                part_path = filepath + f".part{i}"
                with open(part_path, "rb") as pf:
                    while True:
                        data = pf.read(1024 * 1024)
                        if not data:
                            break
                        out.write(data)
                        merged_bytes += len(data)
                try:
                    os.remove(part_path)
                except OSError:
                    pass
        if merged_bytes != total:
            raise RuntimeError(
                f"合并后字节数不符：期望 {total}，实际 {merged_bytes}（下载不完整）"
            )
        update_task(task_id, "downloading", end_pct, f"{message}{src_tag} 完成")

    def _download_file_simple(self, url, filepath):
        """简单下载文件（不跟踪进度，用于小文件如封面图）"""
        headers = {**DEFAULT_HEADERS, "Referer": "https://www.bilibili.com/"}
        resp = self.session.get(url, headers=headers, timeout=30, verify=VERIFY_SSL)
        resp.raise_for_status()
        with open(filepath, "wb") as f:
            f.write(resp.content)

    # -------------------- 图文动态下载 --------------------

    def download_dynamic(self, dynamic_data, save_dir, task_id=None, qn=None,
                          folder_template=None, file_template=None, uid="", up_name="",
                          use_stage=True, cache_root=None):
        """下载动态：图片动态下载图片+文字，视频动态走视频下载流程"""
        os.makedirs(save_dir, exist_ok=True)
        dtype = dynamic_data.get("type", "")
        text = dynamic_data.get("text", "")
        images = dynamic_data.get("images", [])
        title = dynamic_data.get("title", "")
        bvid = dynamic_data.get("bvid", "")

        if dtype == "video":
            # 视频动态 -> 走视频下载
            if bvid:
                update_task(task_id, "downloading", 0, f"正在下载视频动态: {title or bvid}")
                extra = {"dynType": dyn_folder_type_from_dynamic(dynamic_data), "dynamicId": str(dynamic_data.get("id", ""))}
                out = self.download_video(bvid, save_dir, task_id, qn=qn,
                                          folder_template=folder_template,
                                          file_template=file_template, extra_vars=extra,
                                          use_stage=use_stage, cache_root=cache_root)
                # 动态文字保存到视频同一目录下
                if text and out:
                    # download_video 在多 P（同一个 BV 的多个分 P）时返回的是**文件列表**，
                    # 直接 os.path.dirname(list) 会抛 TypeError，导致动态文字永远写不进去。
                    # 这里取第一个文件所在目录（多 P 共用同一目录）。
                    if isinstance(out, (list, tuple)):
                        first = out[0] if out else ""
                    else:
                        first = out
                    if isinstance(first, str) and first.strip():
                        text_path = os.path.join(os.path.dirname(first), "动态文字.txt")
                    else:
                        text_path = os.path.join(save_dir, "动态文字.txt")
                    with open(text_path, "w", encoding="utf-8") as f:
                        f.write(text)
                return out
            raise Exception("视频动态缺少BV号")

        # 专栏文章（article）与图文/文字同为「正文 + 图片」的落盘方式，
        # 走同一条分支：正文存 {file_name}_文字.txt，配图按序号下载。
        if dtype in ("image", "text", "article"):
            # ===== 命名模板：图文/文字/专栏动态也按模板建子目录 =====
            ts = int(dynamic_data.get("timestamp", 0) or 0)
            dyn_vars = {
                "avTitle": sanitize_filename((title or text or str(dynamic_data.get("id", "")))[:50]),
                "UpName": up_name or "",
                "bvid": dynamic_data.get("bvid", ""),
                "qn": "",  # 图文/文字无画质，条件语法 (:qn 默认) 会走默认
                "dynamicId": str(dynamic_data.get("id", "")),
                "dynType": {"image": "图文", "text": "文字", "article": "专栏"}[dtype],
                "uid": str(uid or ""),
            }
            if ts:
                t = time.localtime(ts)
                dyn_vars["pubdate"] = time.strftime("%Y-%m-%d", t)
                dyn_vars["pubtime"] = time.strftime("%H-%M-%S", t)
            try:
                folder_path = render_template(folder_template or "动态", dyn_vars)
                folder_path = folder_path.replace("\\", "/").strip("/")
                file_name = render_template(file_template or "avTitle", dyn_vars)
                file_name = os.path.basename(file_name.replace("\\", "/").rstrip("/"))
                if not file_name.strip():
                    file_name = sanitize_filename(title or text or str(dynamic_data.get("id", "")))
                out_dir = os.path.join(save_dir, folder_path) if folder_path else save_dir
            except Exception as e:
                raise Exception(f"命名模板渲染失败：{e}")
            os.makedirs(out_dir, exist_ok=True)
            # 图文/文字动态 -> 模板命名图片和文字文件
            if text:
                text_path = os.path.join(out_dir, f"{file_name}_文字.txt")
                with open(text_path, "w", encoding="utf-8") as f:
                    f.write(text)

            if not images:
                update_task(task_id, "done", 100, "文字动态已保存")
                return out_dir

            total = len(images)
            for i, img_url in enumerate(images):
                if is_cancelled(task_id):
                    raise DownloadCancelled()
                ext = "jpg"
                m = re.search(r"\.(jpg|jpeg|png|gif|webp)", img_url, re.I)
                if m:
                    ext = m.group(1).lower()
                # 多图加序号，单图不加
                suffix = f"_{i+1:02d}" if total > 1 else ""
                img_path = os.path.join(out_dir, f"{file_name}{suffix}.{ext}")
                update_task(
                    task_id, "downloading",
                    round(i / total * 95),
                    f"正在下载图片 {i+1}/{total}",
                )
                self._download_file_simple(img_url, img_path)

            update_task(task_id, "done", 100, f"图文已保存（{total}张图片）")
            return out_dir

        raise Exception(f"暂不支持下载此类型动态: {dtype}")


def _extract_cookie_from_headers(headers):
    """从响应头的 set-cookie 列表里拼出完整 cookie 字符串。

    解析规则：每条 set-cookie 形如 `NAME=VALUE; Expires=...; Path=/; ...`。
    取「第一个分号 ; 之前」的 NAME=VALUE 作为真实 cookie（Expires 里的
    逗号/ GMT 日期不会被误当成 cookie 名），并丢弃 HttpOnly/Secure/SameSite/
    Path/Domain/Max-Age/Expires 等属性。
    注意：不能用 http.cookies.SimpleCookie——它对含 % * 等特殊字符的
    SESSDATA 值会校验失败整条丢弃。故采用宽松的首段解析。
    优先保留 SESSDATA / bili_jct / DedeUserID 等关键登录态字段。
    """
    try:
        raw = headers.get_all("set-cookie") if hasattr(headers, "get_all") else None
        if not raw:
            # http.client / 兼容：headers 可能是 dict-like，逐行取 set-cookie
            single = headers.get("set-cookie") if hasattr(headers, "get") else None
            raw = [single] if single else []
        cookies = {}
        skip = {"httponly", "secure", "samesite", "path", "domain", "max-age", "expires"}
        for item in raw:
            # 按分号切分属性，第一个片段即 NAME=VALUE
            first = str(item).split(";", 1)[0].strip()
            if not first or "=" not in first:
                continue
            name, _, val = first.partition("=")
            name = name.strip()
            val = val.strip()
            if not name or not val:
                continue
            # 排掉纯属性键（大小写不敏感）
            if name.lower() in skip:
                continue
            cookies[name] = val
        if not cookies:
            return None
        # 关键字段排序靠前（纯美观，便于排查）
        priority = ["SESSDATA", "bili_jct", "DedeUserID", "sid"]
        def _rank(n):
            return priority.index(n) if n in priority else len(priority)
        items = sorted(cookies.items(), key=lambda kv: _rank(kv[0]))
        return "; ".join(f"{k}={v}" for k, v in items)
    except Exception:
        return None


def dyn_folder_type(dyn_video_type):
    """视频动态 -> 命名模板 dynType 取值。

    - '投稿视频'（投稿了视频的动态）归为 '普通视频'，与【投稿视频】Tab 下载保持一致；
    - '动态视频' / 其它（含无法判定）归为 '动态视频'。
    这样「普通视频」动态就不会被误放进「动态视频」文件夹。
    """
    return "普通视频" if dyn_video_type == "投稿视频" else "动态视频"


def dyn_folder_type_from_dynamic(dyn):
    """动态视频下载时 folder 模板 dynType 取值。
    - 充电专属 → 充电专属
    - 转发视频（type_label=='转发'）→ 转发
    - 投稿视频 → 普通视频
    - 动态视频 / 其它 → 动态视频"""
    dyn = dyn or {}
    if dyn.get("charge_only"):
        return "充电专属"
    if dyn.get("type_label") == "转发":
        return "转发"
    return dyn_folder_type(dyn.get("dyn_video_type", ""))
