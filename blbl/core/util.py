# -*- coding: utf-8 -*-
"""util.py - 跨模块共用的小工具函数。"""

from __future__ import annotations


def _as_bool(v):
    """正确转换前端/手改配置里的字符串布尔值（bool("false") 是 True 的陷阱）。"""
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("false", "0", "no", "off", "", "none", "null"):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
    return bool(v)


def parse_bili_cookie(raw):
    """解析 B站 Cookie 输入，返回 (SESSDATA 值, bili_jct 值)。

    支持两种输入：
      - 完整 Cookie 字符串（SESSDATA=...; bili_jct=...; DedeUserID=...）
      - 纯 SESSDATA 值
    只提取需要的两个字段；值不做 URL 解码（由 BilibiliAPI 设置 cookie 时处理）。
    """
    s = str(raw or "").strip()
    if not s:
        return "", ""
    if "SESSDATA=" not in s and ";" not in s and "=" not in s:
        return s, ""
    cookies = {}
    for part in s.replace("\r", "").replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, _, v = part.partition("=")
        k = k.strip()
        if k:
            cookies[k] = v.strip()
    return cookies.get("SESSDATA", ""), cookies.get("bili_jct", "")


# 备份导出/导入与百度网盘自动备份共用的应用配置白名单；
# 三处必须一致，否则恢复时会出现「导出有、导入丢」或「网盘备份少字段」。
BACKUP_CONFIG_KEYS = (
    "download_dir", "folder_template", "file_template", "qn",
    "max_duration", "download_threads", "max_concurrent", "max_pages",
    "speed_limit", "proxy", "download_types", "ffmpeg_timeout", "insecure_tls",
    "auto_uids", "auto_cutoff_date", "auto_schedule_enabled", "auto_interval",
    "auto_cooldown_minutes",
    "auto_batch_limit",
    "live_record_enabled", "live_qn", "live_segment_minutes",
    "live_reconnect_delay", "live_max_retry",
    "fav_ups", "sessdata", "bili_jct", "wecom_webhook", "download_target",
)

__all__ = ["_as_bool", "parse_bili_cookie", "BACKUP_CONFIG_KEYS"]
