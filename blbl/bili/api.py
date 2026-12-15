# -*- coding: utf-8 -*-
"""api.py - BilibiliAPI 类组装（B.3）。

46 个方法按功能拆到各 mixin：
  client / user / dynamic / video / login / favorite / stream / downloader

本模块只负责多继承组装，方法实现都在对应 mixin 文件里。
bilibili.py 兼容门面 re-export 本类的 BilibiliAPI。
"""

from __future__ import annotations

from .client import ClientMixin
from .user import UserMixin
from .dynamic import DynamicMixin
from .video import VideoMixin
from .login import LoginMixin
from .favorite import FavoriteMixin
from .stream import StreamMixin
from .downloader import DownloaderMixin


class BilibiliAPI(ClientMixin, UserMixin, DynamicMixin, VideoMixin,
                  LoginMixin, FavoriteMixin, StreamMixin, DownloaderMixin):
    """B站 API 封装类。每个实例可以带不同的 cookie（SESSDATA）。"""


__all__ = ["BilibiliAPI"]
