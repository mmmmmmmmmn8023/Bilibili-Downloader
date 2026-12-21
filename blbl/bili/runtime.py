# -*- coding: utf-8 -*-
"""runtime.py - BilibiliAPI 运行期可调参数。

VERIFY_SSL / FFMPEG_TIMEOUT 以前是 bilibili.py 的模块全局，而且会被外部
（server.py、web/qr.py、web/config.py）重新赋值：

  - VERIFY_SSL：TLS 校验开关（默认 False，兼容代理/抓包）
  - FFMPEG_TIMEOUT：ffmpeg 合并超时秒数（60~7200，默认 600）

拆分后各 mixin 方法搬到独立模块，如果继续用 from-import 读这两个名字，
拿到的只是导入那一刻的快照，外部重绑后不会同步。
因此统一收进这里的 RUNTIME 对象，方法体改用 RUNTIME.verify_ssl /
RUNTIME.ffmpeg_timeout 实时读取。

bilibili.py 兼容门面仍支持旧写法：
  bilibili.VERIFY_SSL = True
  bilibili.set_ffmpeg_timeout(120)
  bilibili.FFMPEG_TIMEOUT
"""

from __future__ import annotations


class BiliRuntime:
    __slots__ = ("verify_ssl", "ffmpeg_timeout", "proxy")

    def __init__(self):
        self.verify_ssl = False       # TLS 证书校验开关
        self.ffmpeg_timeout = 600     # ffmpeg 转码/合并超时（秒）
        self.proxy = ""               # 全局 HTTP 代理（BilibiliAPI 默认使用）

    def set_proxy(self, proxy):
        """设置全局 HTTP 代理；空串表示不使用代理。"""
        self.proxy = str(proxy or "").strip()
        return self.proxy

    def set_ffmpeg_timeout(self, seconds):
        """设置 ffmpeg 超时秒数，夹到 [60, 7200] 之间。返回实际生效值。"""
        try:
            value = int(seconds)
        except (TypeError, ValueError):
            return self.ffmpeg_timeout
        self.ffmpeg_timeout = max(60, min(7200, value))
        return self.ffmpeg_timeout


RUNTIME = BiliRuntime()


def set_ffmpeg_timeout(seconds):
    return RUNTIME.set_ffmpeg_timeout(seconds)


def set_proxy(proxy):
    return RUNTIME.set_proxy(proxy)


__all__ = ["RUNTIME", "BiliRuntime", "set_ffmpeg_timeout", "set_proxy"]
