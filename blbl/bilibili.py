# -*- coding: utf-8 -*-
"""bilibili.py - B站 API 门面。

BilibiliAPI 的方法已按功能拆到 blbl/bili/ 下的 mixin：

  client.py      http 内核：会话/指纹 cookies/WBI 签名/_api_get
  user.py        UP主/用户信息/搜索/投稿列表
  dynamic.py     动态拉取与解析
  video.py       视频元信息/分P/批量查询
  login.py       登录态检查/账号信息/扫码登录
  favorite.py    稍后再看/收藏夹
  stream.py      取播放地址
  downloader.py  视频/动态下载与 FFmpeg 合并

本文件只做两件事：
  1. 统一导出 BilibiliAPI 与共享纯函数，保持 server.py / liverecord.py / web/* 的
     import 路径与行为不变；
  2. 用模块级代理兼容会被外部重新赋值的两个全局：
       bilibili.VERIFY_SSL = True
       bilibili.set_ffmpeg_timeout(120)
       bilibili.FFMPEG_TIMEOUT
     它们实际读写的是 blbl/bili/runtime.py 里的 RUNTIME 单例，
     各 mixin 方法实时读取同一对象，不会出现导入快照不同步。
"""

from __future__ import annotations

import sys
import types

from .bili.constants import DEFAULT_HEADERS, MIXIN_KEY_ENC_TAB
from .bili.runtime import RUNTIME, set_ffmpeg_timeout, set_proxy

# ---- 纯函数模块 ----
from .bili.naming import _RESERVED_NAMES, sanitize_filename, render_template
from .bili.errors import _is_conn_error, _classify_error, _redact_error_text
from .bili.labels import (
    QN_TABLE, QN_LABEL, DASH_QNS, _resolve_quality_label, _qn_label_from_play,
    _looks_like_real_name, dyn_folder_type, dyn_folder_type_from_dynamic,
)
from .bili.ffmpeg import _FFMPEG_DIR, _FFMPEG_PATH, find_ffmpeg
from .bili.tasks import (
    download_tasks, tasks_lock, _cancel_tasks,
    TASK_PUBLIC_FIELDS, TASK_ACTIVE_STATUS, DownloadCancelled,
    update_task, update_task_if, get_task, snapshot_tasks, snapshot_tasks_incremental,
    cleanup_finished_tasks, cancel_task, is_cancelled, clear_cancel,
)

# ---- 从 BilibiliAPI 拆出的辅助函数与类 ----
from .bili.files import _valid_video_file, _free_bytes, _ensure_disk_space
from .bili.downloader import _sort_cdn_urls
from .bili.login import _extract_cookie_from_headers
from .bili.video import _PAGES_CACHE
from .bili.api import BilibiliAPI


class _CompatModule(types.ModuleType):
    """让 VERIFY_SSL / FFMPEG_TIMEOUT 的读写代理到共享 RUNTIME。"""

    def __getattr__(self, name):
        if name == "VERIFY_SSL":
            return RUNTIME.verify_ssl
        if name == "FFMPEG_TIMEOUT":
            return RUNTIME.ffmpeg_timeout
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name == "VERIFY_SSL":
            RUNTIME.verify_ssl = bool(value)
            return
        if name == "FFMPEG_TIMEOUT":
            RUNTIME.ffmpeg_timeout = value
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _CompatModule
