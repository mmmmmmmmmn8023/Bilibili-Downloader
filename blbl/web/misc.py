# -*- coding: utf-8 -*-
"""misc.py - 系统状态 / 健康检查 / 日志下载 / 清理历史 的 HTTP 接口 mixin。

从 server.py 的 Handler 搬出：4 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（名字与对象完全一致，方法体一字未改）。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace

_NAMES = ('DEFAULT_USER', 'LOGS_DIR', 'STATE', '_autoclean_tasks', 'db', 'get_download_base', 'json', 'os', 'snapshot_tasks', 'snapshot_tasks_incremental', 'time')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class MiscMixin:
    """系统状态 / 健康检查 / 日志下载 / 清理历史 的 HTTP 接口（混入 Handler）。"""

    def _api_status(self, params=None):
        """查询下载任务状态（前端轮询这个接口获取进度）。

        两种模式：
          1) 无 since 参数 → 全量下发 {"tasks": {...}}（兼容老调用方 & 首次拉取）
          2) 带 since=<JSON> → 增量下发 {"changed", "removed", "versions"}

        增量是性能关键：150 个任务全量约 61KB/轮，1.5 秒一轮就是 143MB/小时；
        而实际通常只有 1~2 个任务在变。客户端传上次的 {"task_id": _v}，
        服务端只回版本号变大的任务，每轮降到几百字节。

        走 snapshot_tasks*()：只下发公开字段，params（含 SESSDATA 与整包动态
        JSON）不会出现在响应里。前端本来也不用 params，重试在服务端用完整字典。
        """
        _autoclean_tasks()

        since_raw = None
        try:
            if isinstance(params, dict):
                v = params.get("since")
                if v:
                    since_raw = v[0] if isinstance(v, (list, tuple)) else v
        except Exception:
            since_raw = None

        if not since_raw:
            self._json({"tasks": snapshot_tasks()})
            return

        # 解析客户端版本表：格式 {"task_id": version, ...}
        try:
            since_versions = json.loads(since_raw) if isinstance(since_raw, str) else since_raw
            if not isinstance(since_versions, dict):
                since_versions = {}
        except Exception:
            # 解析失败就退回全量，不能让一次坏的游标把面板卡死
            self._json({"tasks": snapshot_tasks()})
            return

        changed, removed, versions = snapshot_tasks_incremental(since_versions)
        self._json({"changed": changed, "removed": removed, "versions": versions})
    def _api_health(self, _payload=None):
        """容器健康探针：匿名可访问、不碰任何用户数据，只报存活。"""
        self._json({"ok": True})

    def _api_overview(self, params=None):
        """运行状态摘要（需登录）：任务队列、同步进度、录制会话、磁盘余量、B站风控冷却。"""
        _autoclean_tasks()
        tasks = snapshot_tasks()
        by_status = {}
        for t in tasks.values():
            st = str(t.get("status") or "")
            by_status[st] = by_status.get(st, 0) + 1
        queue_rows = 0
        try:
            queue_rows = len(db.queue_load())
        except Exception:
            pass
        sync = {}
        try:
            if STATE.SYNC is not None:
                _sy = STATE.SYNC
                sync = {
                    "busy": bool(getattr(_sy, "_busy", False)),
                    "progress": dict(getattr(_sy, "_progress", {}) or {}),
                    "last_error": str((getattr(_sy, "_last", {}) or {}).get("error") or ""),
                }
        except Exception:
            pass
        live = {"active": 0, "total": 0}
        try:
            if STATE.LIVEREC is not None:
                _st = STATE.LIVEREC.status()
                _sessions = _st.get("sessions") or []
                live = {
                    "active": sum(1 for s in _sessions if s.get("status") in ("recording", "reconnecting")),
                    "total": len(_sessions),
                }
        except Exception:
            pass
        disk = {}
        try:
            import shutil as _shutil
            _u = _shutil.disk_usage(get_download_base())
            disk = {
                "total": int(_u.total), "free": int(_u.free),
                "used_pct": round((_u.total - _u.free) * 100.0 / _u.total, 1) if _u.total else 0,
            }
        except Exception:
            pass
        cooldown = 0
        try:
            from ..bili.client import bili_cooldown_remaining
            cooldown = int(bili_cooldown_remaining())
        except Exception:
            pass
        self._json({
            "ok": True,
            "time": int(time.time()),
            "tasks": {"total": len(tasks), "by_status": by_status},
            "queue": queue_rows,
            "sync": sync,
            "live": live,
            "disk": disk,
            "bili_cooldown_remaining": cooldown,
        })
    def _api_logs_download(self, _payload=None):
        """下载日志文件（最多 8MB，避免大日志拖垮服务）"""
        log_path = os.path.join(LOGS_DIR, "server.log")
        if not os.path.isfile(log_path):
            self._json({"error": "日志文件不存在"}, 404)
            return
        _max_bytes = 8 * 1024 * 1024
        # 用二进制读取：文本模式 seek(负偏移, SEEK_END) 在 Python 中不允许，
        # 以前日志超过 8MB 时会直接抛异常变成 500
        with open(log_path, "rb") as f:
            size = os.path.getsize(log_path)
            if size > _max_bytes:
                f.seek(size - _max_bytes)
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition",
                         f'attachment; filename="bili-dl-log-{time.strftime("%Y%m%d")}.log"')
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)
    def _api_clear_history(self, data=None):
        data = data or {}
        uid = str(data.get("uid") or "").strip()
        db.clear_history(uid, DEFAULT_USER)
        self._json({"ok": True, "uid": uid or None})
