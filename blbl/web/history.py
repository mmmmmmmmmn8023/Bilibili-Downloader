# -*- coding: utf-8 -*-
"""history.py - 下载历史 的 HTTP 接口 mixin。

从 server.py 的 Handler 搬出：3 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（同一对象，方法体一字未改）。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace

_NAMES = ('DEFAULT_USER', 'db')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class HistoryMixin:
    """下载历史 的 HTTP 接口（混入 Handler）。"""

    def _api_history(self, params=None):
        """下载历史。带 page/page_size 时返回分页对象，否则保持旧的「裸数组」。

        为什么两种形态：老调用方（包括第三方脚本）拿到的直接是 list，直接换结构
        会让它们全崩；但历史涨到 4000+ 条时一次回 700KB，页面每加载一次就全量
        拉一遍。所以新增分页参数，不传时行为保持不变。
        """
        params = params or {}
        def _first(key):
            v = params.get(key)
            if isinstance(v, (list, tuple)):
                return v[0] if v else ""
            return v if v is not None else ""

        page_raw = _first("page")
        size_raw = _first("page_size") or _first("limit")
        uid = _first("uid")
        keyword = str(_first("keyword") or "").strip()[:100]
        if not page_raw and not size_raw:
            # 旧行为：全量数组；但加 5000 条软上限，避免历史继续增长后
            # 旧调用方（脚本/老前端）一次拖走整库。需要更多请用分页参数。
            self._json(db.load_history(DEFAULT_USER, limit=5000, offset=0,
                                       uid=uid or None, order="asc",
                                       keyword=keyword or None))
            return
        try:
            page = max(1, int(page_raw or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            size = max(1, min(200, int(size_raw or 50)))
        except (TypeError, ValueError):
            size = 50
        total = db.count_history(DEFAULT_USER, uid=uid or None, keyword=keyword or None)
        items = db.load_history(DEFAULT_USER, limit=size, offset=(page - 1) * size,
                                uid=uid or None, order="desc", keyword=keyword or None)
        self._json({"items": items, "total": total, "page": page,
                    "page_size": size, "pages": (total + size - 1) // size})
    def _api_history_keys(self, params=None):
        """只回 {data-dyid, bvid}，供首屏标记「已下载」。

        页面初始化只需要判断哪些卡片已下过，却为此拉整份历史（标题/UP名全带上）。
        实测 4037 条时前者约 150KB、后者 700KB。

        支持 ?after_id=N 增量拉取：返回 {items, next_id, count}。
        5638 行全量要 18ms + 约 300KB；增量常态返回 0 行，约 0.1ms。
        """
        after_id = None
        try:
            if isinstance(params, dict):
                _v = params.get("after_id")
                if _v:
                    after_id = _v[0] if isinstance(_v, (list, tuple)) else _v
        except Exception:
            after_id = None
        self._json(db.history_keys(DEFAULT_USER, after_id=after_id))
    def _api_history_remove(self, data):
        dyid = db._norm_val(data.get("dyid") or data.get("id"))
        bvid = db._norm_val(data.get("bvid"))
        if not dyid and not bvid:
            self._json({"error": "missing dyid/bvid"}, 400)
            return
        db.remove_history(dyid, bvid, DEFAULT_USER)
        self._json({"ok": True})
