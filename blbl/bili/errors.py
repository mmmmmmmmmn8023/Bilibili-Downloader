# -*- coding: utf-8 -*-
"""errors.py - 下载错误分类与文案脱敏。

从 blbl/bilibili.py 搬出的纯函数：

  _is_conn_error(e)         判断是否网络层连接/超时类错误（可换源重试）
  _classify_error(e)        把下载异常归类成 (error_code, friendly_reason)
  _redact_error_text(text)  脱敏错误文案（抹掉 URL 与敏感 query 参数）

这些函数不依赖网络与可变全局，是纯字符串处理。
bilibili.py 保留 re-import，外部引用（server.py 的 bilibili._redact_error_text、
bili_api.py 的 _classify_error）全部不变。
"""

from __future__ import annotations

import re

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
    if any(p in msg for p in patterns):
        return True
    # 传输完整性 / 分段协议错误同样应换备用源：原来这些 RuntimeError 不匹配 curl 模式，
    # 首选节点返回 5xx、不支持 Range 或正文截断时会直接失败，不会尝试 backupUrl。
    if ("字节数不符" in msg or "期望 HTTP 206" in msg
            or any(p in msg for p in ("Server Error", "Bad Gateway", "Service Unavailable",
                                       "Gateway Timeout", "Too Many Requests"))):
        return True
    return False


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
            "403": "无权限：视频需大会员 / 登录态失效 / 区域限制",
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
            "-101": "未扫码登录或登录已过期",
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
    if "磁盘空间不足" in msg or "no space left on device" in low or "enospc" in low:
        return "DISK", "磁盘空间不足，已中止下载（请清理磁盘后重试）"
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


__all__ = ["_is_conn_error", "_classify_error", "_redact_error_text"]
