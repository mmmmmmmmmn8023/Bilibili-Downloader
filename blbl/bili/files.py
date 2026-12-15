# -*- coding: utf-8 -*-
"""files.py - 下载文件/磁盘空间辅助函数（B.3）。

从 blbl/bilibili.py 搬出的 3 个无状态辅助函数：

  _valid_video_file(path, min_bytes)  判定文件是否为有效已下载视频
  _free_bytes(path)                   查询所在文件系统可用字节数
  _ensure_disk_space(path, need, id)  下载前磁盘空间预检（不够直接失败）

_ensure_disk_space 会通过 tasks.update_task 回报失败状态（与原实现一致）。
bilibili.py 保留 re-export。
"""

from __future__ import annotations

import os
import shutil

from .tasks import update_task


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


__all__ = ["_valid_video_file", "_free_bytes", "_ensure_disk_space"]
