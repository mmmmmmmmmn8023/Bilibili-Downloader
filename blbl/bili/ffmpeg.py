# -*- coding: utf-8 -*-
"""ffmpeg.py - ffmpeg 可执行文件定位。

从 blbl/bilibili.py 搬出的 find_ffmpeg() 与两个路径常量：
  _FFMPEG_DIR / _FFMPEG_PATH / find_ffmpeg()

查找顺序：环境变量 BILI_DL_FFMPEG → 项目内 ffmpeg/ffmpeg.exe →
项目内 ffmpeg/ffmpeg → 系统 PATH 里的 ffmpeg。

为什么不搬 FFMPEG_TIMEOUT / set_ffmpeg_timeout：
它们是会被重新绑定的可变全局（set_ffmpeg_timeout 里 global FFMPEG_TIMEOUT），
bilibili.py 的 3 处 subprocess timeout 直接读它。搬到本模块后若用 from-import，
bilibili 里的副本不会随 set_ffmpeg_timeout 更新 —— 这正是 历史坑。
所以可变全局留在原地，本模块只放只读/无状态的东西。

bilibili.py 保留 re-import（from .bili.ffmpeg import find_ffmpeg），
liverecord.py 的 bilibili.find_ffmpeg() 引用不变。
"""

from __future__ import annotations

import os
import shutil

# 项目内置 ffmpeg 目录（Windows 单机版自带）；本分支没有该目录时，
# 由下面的 find_ffmpeg() 经 PATH 回退到系统 ffmpeg，功能不受影响。
# 服务器版走 PATH 里的 ffmpeg；这里的回退目录相对【程序根目录】。
# 本文件是 blbl/bili/ffmpeg.py（比原 blbl/bilibili.py 深一层），
# 所以要 dirname 三次才到项目根；写两层会错算成 blbl/ffmpeg。
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_FFMPEG_DIR = os.path.join(_ROOT, "ffmpeg")
_FFMPEG_PATH = os.path.join(_FFMPEG_DIR, "ffmpeg.exe")


def _is_runnable(path):
    """文件存在且当前平台可以执行它（Windows 看扩展名，POSIX 看可执行位）。"""
    if not path or not os.path.isfile(path):
        return False
    if os.name == "nt":
        return path.lower().endswith((".exe", ".bat", ".cmd"))
    return os.access(path, os.X_OK)


def find_ffmpeg():
    """返回 FFmpeg 可执行文件路径，找不到返回 None。

    查找顺序（服务器上系统包管理器不一定装得上 ffmpeg，故支持手工放置）：
      1. 环境变量 BILI_DL_FFMPEG —— 指向任意位置的 ffmpeg，优先级最高
      2. 项目内 ffmpeg/ffmpeg.exe（Windows 单机版自带）
      3. 项目内 ffmpeg/ffmpeg    （Linux 静态包，手工放置）
      4. 系统 PATH 中的 ffmpeg   （apt/yum 安装）

    注意：仓库里提交了 Windows 版 ffmpeg/ffmpeg.exe，Linux 上检出后它存在但
    没有执行位。旧逻辑只看 isfile 就返回它，导致 Linux 合并必失败
    （Permission denied）。所以这里晚于平台校验：非本平台可执行的候选跳过。
    """
    for p in (
        (os.environ.get("BILI_DL_FFMPEG") or "").strip(),
        _FFMPEG_PATH,
        os.path.join(_FFMPEG_DIR, "ffmpeg"),
        os.path.join(_FFMPEG_DIR, "ffmpeg-static"),
    ):
        if _is_runnable(p):
            return p
    # 跨平台回退：Linux/macOS 等环境使用系统 ffmpeg
    sys_ff = shutil.which("ffmpeg")
    return sys_ff or None


def low_priority_cmd(cmd):
    """给 ffmpeg 命令加低 CPU/IO 优先级（POSIX）；Windows 或命令不存在时原样返回。"""
    cmd = list(cmd or [])
    if not cmd or os.name != "posix":
        return cmd
    exe = str(cmd[0] or "")
    if not exe or not (os.path.isfile(exe) or shutil.which(exe)):
        return cmd
    prefix = []
    if shutil.which("ionice"):
        prefix += ["ionice", "-c2", "-n7"]
    if shutil.which("nice"):
        prefix += ["nice", "-n", "10"]
    return prefix + cmd if prefix else cmd


__all__ = ["find_ffmpeg", "low_priority_cmd", "_FFMPEG_DIR", "_FFMPEG_PATH"]
