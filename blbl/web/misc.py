# -*- coding: utf-8 -*-
"""misc.py - 系统状态 / 健康检查 / 日志下载 / 清理历史 的 HTTP 接口 mixin（A.4）。

从 server.py 的 Handler 搬出：4 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（名字与对象完全一致，方法体一字未改）。
"""

from __future__ import annotations

_NAMES = ('DEFAULT_USER', 'LOGS_DIR', '_autoclean_tasks', 'db', 'json', 'os', 'snapshot_tasks', 'snapshot_tasks_incremental', 'time')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    g = globals()
    for name in _NAMES:
        if name in ns:
            g[name] = ns[name]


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
    def _api_logs_download(self, _payload=None):
        """下载日志文件（最多 8MB，避免大日志拖垮服务）"""
        log_path = os.path.join(LOGS_DIR, "server.log")
        if not os.path.isfile(log_path):
            self._json({"error": "日志文件不存在"}, 404)
            return
        _max_bytes = 8 * 1024 * 1024
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            if os.path.getsize(log_path) > _max_bytes:
                f.seek(-_max_bytes, os.SEEK_END)
                content = f.read()
            else:
                content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition",
                         f'attachment; filename="bili-dl-log-{time.strftime("%Y%m%d")}.log"')
        self.send_header("Content-Length", str(len(content.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(content.encode("utf-8"))
    def _api_clear_history(self, data=None):
        data = data or {}
        uid = str(data.get("uid") or "").strip()
        db.clear_history(uid, DEFAULT_USER)
        self._json({"ok": True, "uid": uid or None})
