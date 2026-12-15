# -*- coding: utf-8 -*-
"""auto.py - 自动化下载 的 HTTP 接口 mixin（A.4）。

从 server.py 的 Handler 搬出：3 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（名字与对象完全一致，方法体一字未改）。
"""

from __future__ import annotations

_NAMES = ('BilibiliAPI', 'DEFAULT_DOWNLOAD_TYPES', 'DEFAULT_USER', 'STATE', '_auto_content_label', '_auto_log', '_auto_log_lock', '_do_auto_check', '_dyn_buffer_snapshot', '_ensure_dyn_buffer', '_log_internal_error', '_sanitize_auto_uids', 'db', 'json', 'load_config', 'threading', 'time')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    g = globals()
    for name in _NAMES:
        if name in ns:
            g[name] = ns[name]


class AutoMixin:
    """自动化下载 的 HTTP 接口（混入 Handler）。"""

    def _api_auto_check(self, _payload=None):
        """手动触发一次检查（后台线程执行，不阻塞响应）。

        前端连点「立即检查」会在 1 秒内起十几个线程抢同一把锁，
        后面的全排队等着，界面却显示一堆「已触发」。这里做 5 秒节流。
        """

        now = time.time()
        if now - STATE.last_auto_check_ts < 5:
            wait = max(1, int(5 - (now - STATE.last_auto_check_ts) + 0.5))
            self.send_response(429)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Retry-After", str(wait))
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": "检查过于频繁，请 %d 秒后再试" % wait,
                                         "retry_after": wait}, ensure_ascii=False).encode("utf-8"))
            return
        STATE.last_auto_check_ts = now
        threading.Thread(target=lambda: _do_auto_check(label="手动检查"), daemon=True).start()
        self._json({"ok": True})
    def _api_auto_status(self, data):
        """查询监控UP主的最新内容状态。

        复用动态缓冲(_ensure_dyn_buffer / _DYN_STATE，TTL 5 分钟)，与手动检查/动态页共享，
        前端每切到监控页不会狂打接口（同一 UP 5 分钟内只打一次真实请求）。
        """
        _cfg = load_config()
        uids_data = _sanitize_auto_uids(data.get("uids") or _cfg.get("auto_uids") or [])
        cookie = _cfg.get("sessdata", "")
        types = _cfg.get("download_types") if "download_types" in _cfg else list(DEFAULT_DOWNLOAD_TYPES)
        api = BilibiliAPI(cookie, proxy=_cfg.get("proxy", "")) if cookie else BilibiliAPI(proxy=_cfg.get("proxy", ""))
        result = {}
        for u in uids_data:
            uid = u.get("uid", u) if isinstance(u, dict) else str(u)
            if not uid: continue
            try:
                # 仅预拉首批（与自动化下载取最新内容的视角一致），命中缓冲则不打接口
                _ensure_dyn_buffer(uid, api, 12, max_batches=1)
                items, _, _, _ = _dyn_buffer_snapshot(uid)
                # 先批量查一次已下载，避免逐条 is_downloaded 打 N 次数据库
                hit_d, hit_b = db.is_downloaded_many(
                    [str(d.get("id", "")) for d in (items or [])],
                    [str(d.get("bvid", "")) for d in (items or []) if d.get("bvid")],
                    user=DEFAULT_USER,
                )
                new = []
                for d in (items or []):
                    # 与手动检查同一份类型映射，保证「胶囊未下载数」和「检查日志」口径一致
                    label = _auto_content_label(d)
                    if label not in types:
                        continue
                    if str(d.get("id", "")) in hit_d or (d.get("bvid") and str(d.get("bvid")) in hit_b):
                        continue
                    new.append(d)
                result[uid] = {"has_new": len(new) > 0, "count": len(new)}
            except Exception as e:
                _log_internal_error("POST", "/api/auto/status", e)
                result[uid] = {"has_new": False, "count": 0, "error": "检查失败，详情见服务端日志"}
        self._json(result)
    def _api_auto_log(self, params):
        """返回 after 之后的新日志，供前端实时轮询展示自动化下载进度"""
        try:
            after = int(params.get("after", ["0"])[0])
        except Exception:
            after = 0
        with _auto_log_lock:
            logs = [x for x in _auto_log if x["id"] > after]
            last_id = _auto_log[-1]["id"] if _auto_log else 0
        running = STATE.auto_busy
        self._json({"logs": logs, "last_id": last_id, "running": running})
