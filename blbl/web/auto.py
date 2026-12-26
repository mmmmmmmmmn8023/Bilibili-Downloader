# -*- coding: utf-8 -*-
"""auto.py - 自动化下载 的 HTTP 接口 mixin。

方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（与 server.py 共享同一批对象）。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace

_NAMES = ('BilibiliAPI', 'DEFAULT_DOWNLOAD_TYPES', 'DEFAULT_USER', 'LOGS_DIR', 'STATE', '_auto_content_label', '_auto_cutoff_ts', '_auto_log', '_auto_log_lock', '_auto_permanent_fail_keys', '_do_auto_check', '_dyn_buffer_snapshot', '_ensure_dyn_buffer', '_log_internal_error', '_sanitize_auto_uids', 'db', 'json', 'load_config', 'os', 'threading', 'time')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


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
        threading.Thread(target=lambda: _do_auto_check(label="手动检查", force_full=True), daemon=True).start()
        self._json({"ok": True})
    def _api_auto_status(self, data):
        """查询监控UP主的最新内容状态。

        复用动态缓冲(_ensure_dyn_buffer / _DYN_STATE，TTL 5 分钟)，与手动检查/动态页共享，
        前端每切到监控页不会狂打接口（同一 UP 5 分钟内只打一次真实请求）。
        """
        _cfg = load_config()
        if _cfg.get("auto_pause_reason"):
            # 登录失效已暂停：不再向 B站发任何请求
            self._json({})
            return
        uids_data = _sanitize_auto_uids(data.get("uids") or _cfg.get("auto_uids") or [])
        cookie = _cfg.get("sessdata", "")
        types = _cfg.get("download_types") if "download_types" in _cfg else list(DEFAULT_DOWNLOAD_TYPES)
        cutoff_end = _auto_cutoff_ts(_cfg)
        api = BilibiliAPI(cookie, proxy=_cfg.get("proxy", "")) if cookie else BilibiliAPI(proxy=_cfg.get("proxy", ""))
        result = {}
        for u in uids_data:
            # 已停用的监控项不再打 B 站接口（前端会传完整列表）
            if isinstance(u, dict) and u.get("enabled") is False:
                continue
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
                # 与定时检查同口径：已判定永久失败的内容不再计入「未下载」角标，
                # 否则监控胶囊会一直显示有 N 条待下载但自动下载又跳过它。
                _perm_failed = _auto_permanent_fail_keys()
                new = []
                for d in (items or []):
                    # 与手动检查同一份类型映射，保证「胶囊未下载数」和「检查日志」口径一致
                    label = _auto_content_label(d)
                    if label not in types:
                        continue
                    # 与 _auto_process_batch 同一口径：起始日期之前的历史内容不纳入「待下载」
                    if cutoff_end is not None:
                        pub_ts = d.get("timestamp") or 0
                        if not pub_ts or int(pub_ts) < cutoff_end:
                            continue
                    dtype = d.get("type", "")
                    bvid = str(d.get("bvid") or "")
                    if (str(d.get("id", "")) in _perm_failed) or (bvid and bvid in _perm_failed):
                        continue
                    if dtype in ("video", "forward") and bvid:
                        old = (str(d.get("id", "")) in hit_d) or (bvid in hit_b)
                    else:
                        old = str(d.get("id", "")) in hit_d
                    if old:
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
        _cfg = load_config()
        self._json({"logs": logs, "last_id": last_id, "running": running,
                    "paused": bool(_cfg.get("auto_pause_reason")),
                    "pause_reason": str(_cfg.get("auto_pause_reason") or "")})

    def _api_auto_log_export(self, params=None):
        """导出自动下载日志（落盘的 logs/auto.log，最多 8MB；无文件时回落内存缓冲）。"""
        content = ""
        try:
            p = os.path.join(LOGS_DIR, "auto.log")
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    size = os.path.getsize(p)
                    if size > 8 * 1024 * 1024:
                        f.seek(size - 8 * 1024 * 1024)
                    content = f.read().decode("utf-8", "replace")
        except OSError:
            content = ""
        if not content:
            with _auto_log_lock:
                content = "\n".join(
                    "[%s] [%s] %s" % (l.get("ts", ""), str(l.get("level", "info")).upper(), l.get("msg", ""))
                    for l in _auto_log)
        data = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition",
                         'attachment; filename="bili-auto-log-%s.log"' % time.strftime("%Y%m%d"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
