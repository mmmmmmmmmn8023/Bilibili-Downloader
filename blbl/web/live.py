# -*- coding: utf-8 -*-
"""live.py - 直播录制 的 HTTP 接口 mixin（A.4）。

从 server.py 的 Handler 搬出：6 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（名字与对象完全一致，方法体一字未改）。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace

_NAMES = ('STATE', '_bump_config_version', 'db', 'liverecord')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class LiveMixin:
    """直播录制 的 HTTP 接口（混入 Handler）。"""

    def _live_guard(self):
        """统一的前置检查：录制器未初始化则回 503。"""
        if STATE.LIVEREC is None:
            self._json({"ok": False, "error": "直播录制模块未初始化"}, 503)
            return False
        return True
    def _api_live_status(self, _payload=None):
        """录制会话状态 + 当前配置 + 画质档位（前端轮询这个接口）。"""
        if not self._live_guard():
            return
        self._json(STATE.LIVEREC.status())
    def _api_live_log(self, params):
        """录制实时日志（增量轮询，after 之后的新行）。"""
        if not self._live_guard():
            return
        try:
            after = int((params.get("after") or ["0"])[0])
        except (TypeError, ValueError):
            after = 0
        self._json(STATE.LIVEREC.log_after(after))
    def _api_live_start(self, data):
        """手动开始录制。data: {mid, uname}"""
        if not self._live_guard():
            return
        data = data or {}
        mid = str(data.get("mid") or "").strip()
        uname = str(data.get("uname") or "").strip()
        if not mid.isdigit():
            self._json({"ok": False, "error": "缺少有效的 UP 主 UID"}, 400)
            return
        self._json(STATE.LIVEREC.start(mid, uname))
    def _api_live_stop(self, data):
        """停止录制。data: {mid}"""
        if not self._live_guard():
            return
        mid = str((data or {}).get("mid") or "").strip()
        if not mid:
            self._json({"ok": False, "error": "缺少 mid"}, 400)
            return
        self._json(STATE.LIVEREC.stop(mid))
    def _api_live_config(self, data):
        """保存直播录制配置。只接受 live_* 键，值由 normalize_config 收敛。"""
        if not self._live_guard():
            return
        data = dict(data or {})
        patch = {k: v for k, v in data.items()
                 if k in liverecord.DEFAULT_CONFIG}
        if not patch:
            self._json({"ok": False, "error": "没有可保存的直播设置项"}, 400)
            return
        def _apply(cfg):
            cfg = dict(cfg or {})
            cfg.update(patch)
            # 收敛后再回写，保证库内始终是合法值
            norm = liverecord.normalize_config(cfg)
            cfg.update(norm)
            return cfg
        ok, cfg = db.update_config(_apply)
        if not ok:
            self._json({"ok": False, "error": "写入数据库失败"}, 500)
            return
        _bump_config_version()
        norm = liverecord.normalize_config(cfg)
        # 严格模式：总开关关闭后不能继续录制。保存为关闭时，顺带停掉
        # 正在进行的会话（优雅停止，ffmpeg 会写完文件尾）。
        stopped = 0
        if not norm.get("live_record_enabled"):
            try:
                stopped = STATE.LIVEREC.stop_all_sessions()
            except Exception:
                pass
        out = {"ok": True, "config": norm}
        if stopped:
            out["stopped"] = stopped
        # 打开总开关时立刻做一次直播检测，不用等定时器的下个 90 秒周期
        if norm.get("live_record_enabled"):
            try:
                STATE.LIVEREC.poll_now()
            except Exception:
                pass
        self._json(out)
