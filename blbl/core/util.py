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


__all__ = ["_as_bool"]
