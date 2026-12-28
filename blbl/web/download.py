# -*- coding: utf-8 -*-
"""download.py - 下载提交/取消/重试/清理 的 HTTP 接口 mixin。

方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（与 server.py 共享同一批对象）。
"""

from __future__ import annotations

import threading

from ..core.bindutil import bind_namespace

_NAMES = ('DEFAULT_USER', 'STATE', 'TASK_ACTIVE_STATUS', '_DEFAULT_QN', 'cancel_task', 'clear_cancel', 'db', 'download_tasks', 'get_task', 'load_config', 'snapshot_tasks', 'submit_download', 'tasks_lock', 'update_task', 'update_task_if', '_dyn_type_label')

# 活跃任务去重 + 入队的串行化锁：两个并发请求同时通过去重检查后都入队，
# 会留下两条同目标的任务。只在「再查一次 + submit」这一小段持锁，
# 不包含预检网络请求，避免把提交拖慢。
_DL_SUBMIT_LOCK = threading.Lock()


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class DownloadMixin:
    """下载提交/取消/重试/清理 的 HTTP 接口（混入 Handler）。"""

    @staticmethod
    def _dl_dedupe_keys(params, kind):
        """给一条任务的 params 计算「同一目标」去重键集合（含分P，整视频与单集互不影响）。

        video 任务：v:<bvid>[#p<n>]
        dynamic 任务：d:<动态id>[#p<n>]；若带 bvid 再加一个 v:<bvid>[#p<n>]，
        这样动态视频与同 bvid 的视频下载也能互相去重。
        """
        params = params or {}
        page = params.get("page")
        suffix = f"#p{page}" if page else ""
        keys = set()
        if kind == "video" or params.get("task_type") == "video":
            bvid = str(params.get("bvid") or "")
            if bvid:
                keys.add("v:" + bvid + suffix)
            return keys
        dyn = params.get("dynamic") or {}
        did = str(dyn.get("id") or "")
        if did:
            keys.add("d:" + did + suffix)
        bvid = str(dyn.get("bvid") or "")
        if bvid:
            keys.add("v:" + bvid + suffix)
        return keys

    def _find_active_dup(self, target_keys):
        """在活跃任务里找与 target_keys 有交集的同目标任务，返回 task_id 或 ""。"""
        target_keys = set(target_keys or ())
        if not target_keys:
            return ""
        # 持锁直接遍历，避免每次提交都深拷贝全部任务（含整包动态 JSON）
        with tasks_lock:
            items = list(download_tasks.items())
        for tid, ot in items:
            if ot.get("status") not in TASK_ACTIVE_STATUS:
                continue
            ttype = ot.get("type") or ""
            if ttype == "live":
                continue
            kind = "video" if ttype == "video" else "dynamic"
            if kind == "dynamic" and not (ot.get("params") or {}).get("dynamic"):
                continue
            if self._dl_dedupe_keys(ot.get("params") or {}, kind) & target_keys:
                return tid
        return ""

    def _api_download_video(self, data):
        """发起视频下载（进入并发队列）。支持 page 参数只下载指定分P。"""
        bvid = data.get("bvid", "")
        title = str(data.get("title") or "").strip() or bvid
        username = str(data.get("username") or "").strip() or "未知UP主"
        page = data.get("page")  # 可选：只下载指定分P（1-based 整数）
        # 统一使用服务端保存的扫码登录态
        _user = self._download_owner(data)
        cookie = load_config().get("sessdata", "")

        if not bvid:
            self._json({"error": "缺少BV号"})
            return

        # 去重：整视频按 bvid；单集按 bvid#P{n}（互不影响）。按归属用户隔离。
        if page:
            # 整视频已下载时，任一分P自然也算已下载；单集记录与整条记录都检查
            if (db.is_downloaded(bvid=f"{bvid}#P{page}", user=_user)
                    or db.is_downloaded(bvid=bvid, user=_user)):
                self._json({"task_id": "", "already_downloaded": True})
                return
        else:
            if db.is_downloaded(bvid=bvid, user=_user):
                self._json({"task_id": "", "already_downloaded": True})
                return

        # 活跃任务去重：同一视频/分P已在排队或下载中时复用原任务，避免重复入队。
        # 也覆盖「请求发出后客户端断开（499）、用户又点一次」的场景。
        _dup_keys = set()
        _suffix = f"#p{page}" if page else ""
        if bvid:
            _dup_keys.add("v:" + str(bvid) + _suffix)
        _dup = self._find_active_dup(_dup_keys)
        if _dup:
            self._json({"task_id": _dup, "already_active": True})
            return

        # 下载前预检 B站登录态有效性（过期直接提示，避免白等）
        err = self._preflight_check(cookie)
        if err:
            self._json({"error": err})
            return

        params = {
            "bvid": bvid, "title": title, "username": username,
            "cookie": cookie, "uid": data.get("uid", ""),
            "qn": data.get("qn") or _DEFAULT_QN, "task_type": "video", "page": page or None,
            "dynType": data.get("dynType") or "",
            "task_label": data.get("task_label") or ("动态视频" if data.get("dynType") == "动态视频" else "投稿视频"),
            "source": data.get("source") or "",          # watchlater / favorites（我的来源归档）
            "self_name": data.get("self_name") or "",     # B站昵称（下载目录顶层，服务端会用登录态权威复核）
            "fav_name": data.get("fav_name") or "",       # 收藏夹名字（仅 favorites 来源，用于二级子目录）
            "user": DEFAULT_USER,                                # 下载归属用户（历史写入与去重都按它）
        }
        with _DL_SUBMIT_LOCK:
            _dup = self._find_active_dup(_dup_keys)
            if _dup:
                self._json({"task_id": _dup, "already_active": True})
                return
            task_id = submit_download("video", params)
        self._json({"task_id": task_id})
    def _api_download_dynamic(self, data):
        """发起动态下载（进入并发队列）"""
        dynamic = data.get("dynamic", {})
        username = str(data.get("username") or "").strip() or "未知UP主"
        # 统一使用服务端保存的扫码登录态
        _user = self._download_owner(data)
        cookie = load_config().get("sessdata", "")
        dynamic_id = dynamic.get("id", "unknown")
        page = data.get("page")  # 可选：只下载指定分P

        if not dynamic:
            self._json({"error": "缺少动态数据"})
            return

        # 已下载去重：整视频按 dynamic id / bvid；单集按 id#P{n}（互不影响）。按归属用户隔离。
        dyn_hist_id = f"{dynamic_id}#P{page}" if page else dynamic_id
        if db.is_downloaded(data_dyid=dyn_hist_id, user=_user):
            self._json({"task_id": "", "already_downloaded": True})
            return
        bvid = dynamic.get("bvid", "")
        vid_hist_id = f"{bvid}#P{page}" if (bvid and page) else bvid
        if bvid and db.is_downloaded(bvid=vid_hist_id, user=_user):
            self._json({"task_id": "", "already_downloaded": True})
            return
        if page and (
            db.is_downloaded(data_dyid=str(dynamic_id), user=_user)
            or (bvid and db.is_downloaded(bvid=bvid, user=_user))
        ):
            # 整条动态/整视频已下载时，其分P也算已下载
            self._json({"task_id": "", "already_downloaded": True})
            return

        # 活跃任务去重（同视频/同动态/同分P复用原任务）
        _dup_keys = set()
        _suffix = f"#p{page}" if page else ""
        if dynamic_id and dynamic_id != "unknown":
            _dup_keys.add("d:" + str(dynamic_id) + _suffix)
        if bvid:
            _dup_keys.add("v:" + str(bvid) + _suffix)
        _dup = self._find_active_dup(_dup_keys)
        if _dup:
            self._json({"task_id": _dup, "already_active": True})
            return

        # 下载前预检 B站登录态有效性（过期直接提示，避免白等）
        err = self._preflight_check(cookie)
        if err:
            self._json({"error": err})
            return

        # 动态类型 → 任务类型标签（用于前端图标/分类）
        dtype = dynamic.get("type", "")
        type_label = {"video": "dynamic_video", "image": "image", "text": "text"}.get(dtype, "dynamic")
        # 图文/文字动态通常没有 title，只有正文 text；以前用 dict.get("title", text[:30])
        # 在 title 存在但为空串时仍取到 ""，导致任务列表、队列和下载历史标题都是空白。
        _dyn_title = (str(dynamic.get("title") or "").strip()
                      or str(dynamic.get("text") or "").strip()[:30]
                      or str(dynamic_id or ""))
        params = {
            "dynamic": dynamic, "username": username, "cookie": cookie,
            "self_name": data.get("self_name") or "",     # B站昵称（下载目录顶层）
            "uid": data.get("uid", ""), "qn": data.get("qn") or _DEFAULT_QN,
            "title": _dyn_title,
            "task_type": type_label, "page": page or None,
            "task_label": data.get("task_label") or _dyn_type_label(dynamic),
            "user": DEFAULT_USER,                                # 下载归属用户（历史写入与去重都按它）
        }
        with _DL_SUBMIT_LOCK:
            _dup = self._find_active_dup(_dup_keys)
            if _dup:
                self._json({"task_id": _dup, "already_active": True})
                return
            task_id = submit_download("dynamic", params)
        self._json({"task_id": task_id})
    def _api_cancel_task(self, data):
        """取消一条进行中/排队的下载任务。"""
        task_id = data.get("task_id", "")
        t = get_task(task_id)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        status = t.get("status")
        progress = t.get("progress", 0)
        if status in ("done", "error", "cancelled"):
            self._json({"ok": False, "error": "任务已结束，无法取消"})
            return
        # 录播任务：走 LIVEREC.stop 停止录制（task_id 格式 live-<mid>）
        if t.get("type") == "live":
            mid = str(task_id).removeprefix("live-")
            if STATE.LIVEREC is not None and mid:
                r = STATE.LIVEREC.stop(mid)
                self._json({"ok": r.get("ok", False),
                            "error": r.get("error", "") if not r.get("ok") else ""})
                return
            self._json({"ok": False, "error": "录制器未初始化"})
            return
        # 标记取消：下载中的在循环检查点退出。取消标记与状态迁移必须在同一把
        # tasks_lock 下完成，避免与自动重试定时器互相覆盖。
        with tasks_lock:
            cancel_task(task_id)
            if status in ("queued", "retrying"):
                # 还没真正开跑的任务立即变「已取消」；取消标记保留给 worker/重试定时器消费。
                if update_task_if(task_id, ("queued", "retrying"), "cancelled", 0, "已取消"):
                    db.queue_drop(task_id)
                    self._json({"ok": True})
                    return
                t = get_task(task_id) or {}
                status = t.get("status")
                progress = t.get("progress", 0)
            if status in TASK_ACTIVE_STATUS:
                if update_task_if(task_id, TASK_ACTIVE_STATUS, "cancelling", progress, "正在取消..."):
                    self._json({"ok": True})
                    return
            if status in ("done", "error", "cancelled"):
                clear_cancel(task_id)
        self._json({"ok": False, "error": "任务已结束，无法取消"})

    def _api_retry_task(self, data):
        """重试一条失败/已取消的任务（用其保存的 params 重新入队）。"""
        task_id = data.get("task_id", "")
        t = get_task(task_id)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        if t.get("status") not in ("error", "cancelled"):
            self._json({"ok": False, "error": "只有失败或已取消的任务可以重试"})
            return
        params = t.get("params")
        if not params:
            self._json({"ok": False, "error": "该任务缺少重试参数"})
            return
        params = dict(params)
        kind = "video" if t.get("type") == "video" else "dynamic"
        # 去重键含分P与动态 id，和提交接口同一套口径；不能用只取 bvid 的旧键
        dup_keys = self._dl_dedupe_keys(params, kind)
        _dup = self._find_active_dup(dup_keys)
        if _dup:
            self._json({"ok": False, "reason": "active_exists",
                        "message": f"该内容正在下载中（任务 {_dup[:6]}），已跳过重复提交"})
            return
        # 重试前刷新凭据：沿用任务创建时保存的旧登录态可能在重新扫码后已失效
        try:
            _fresh = (load_config().get("sessdata") or "")
            if _fresh:
                params["cookie"] = _fresh
        except Exception:
            pass
        # 与提交接口一致：预检 B站登录态，失效直接拒绝，避免排队后白等失败
        err = self._preflight_check(params.get("cookie", ""))
        if err:
            self._json({"ok": False, "error": err})
            return
        # 用保存的 params 重新入队（新建 task_id，旧任务保留为历史）。
        # 与手动提交共用 _DL_SUBMIT_LOCK：retry 与 download 并发时也不能产生重复任务。
        with _DL_SUBMIT_LOCK:
            _dup = self._find_active_dup(dup_keys)
            if _dup:
                self._json({"ok": False, "reason": "active_exists",
                            "message": f"该内容正在下载中（任务 {_dup[:6]}），已跳过重复提交"})
                return
            new_id = submit_download(kind, params)
        self._json({"ok": True, "task_id": new_id})
    def _api_clear_tasks(self, data):
        """清理任务列表：清掉所有「已结束」的任务（done/error/cancelled 及其它终态）。

        唯一保留的是真正还在跑的：queued/downloading/merging/cancelling/retrying。
        以前只清 done，失败和取消的会一直堆在面板里，得逐条手动处理才干净。
        注意：未结束的任务永远不会被清掉——否则线程还在跑却再也取消不了、
        进度也永远看不到。
        """
        removed = 0
        with tasks_lock:
            _owner = DEFAULT_USER
            for tid in list(download_tasks.keys()):
                t = download_tasks[tid]
                _task_owner = (t.get("params") or {}).get("user") or DEFAULT_USER
                if _task_owner != _owner:
                    continue
                # 活跃态一律保留；其余（done/error/cancelled/未知终态）全部清掉
                if t.get("status") not in TASK_ACTIVE_STATUS:
                    download_tasks.pop(tid, None)
                    clear_cancel(tid)   # 同步清取消标记，防 _cancel_tasks 堆积
                    removed += 1
            active = sum(1 for t in download_tasks.values()
                         if ((t.get("params") or {}).get("user") or DEFAULT_USER) == _owner
                         and t.get("status") in TASK_ACTIVE_STATUS)
        self._json({"ok": True, "removed": removed, "active_kept": active})

    def _api_remove_task(self, data):
        """删除单条已结束任务（失败/取消/完成）；进行中的任务拒绝删除。"""
        task_id = str(data.get("task_id") or "").strip()
        if not task_id:
            self._json({"ok": False, "error": "缺少任务 ID"})
            return
        with tasks_lock:
            t = download_tasks.get(task_id)
            if not t:
                self._json({"ok": False, "error": "任务不存在"})
                return
            _owner = (t.get("params") or {}).get("user") or DEFAULT_USER
            if _owner != DEFAULT_USER:
                self._json({"ok": False, "error": "任务不存在"})
                return
            if t.get("status") in TASK_ACTIVE_STATUS:
                self._json({"ok": False, "error": "进行中的任务不能删除"})
                return
            download_tasks.pop(task_id, None)
            clear_cancel(task_id)
        self._json({"ok": True, "task_id": task_id})
