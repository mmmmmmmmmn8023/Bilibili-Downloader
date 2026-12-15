# -*- coding: utf-8 -*-
"""download.py - 下载提交/取消/重试/清理 的 HTTP 接口 mixin（A.6）。

从 server.py 的 Handler 搬出：5 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（同一对象，方法体一字未改）。
"""

from __future__ import annotations

_NAMES = ('DEFAULT_USER', 'STATE', 'TASK_ACTIVE_STATUS', '_DEFAULT_QN', 'cancel_task', 'clear_cancel', 'db', 'download_tasks', 'get_task', 'load_config', 'snapshot_tasks', 'submit_download', 'tasks_lock', 'update_task')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    g = globals()
    for name in _NAMES:
        if name in ns:
            g[name] = ns[name]


class DownloadMixin:
    """下载提交/取消/重试/清理 的 HTTP 接口（混入 Handler）。"""

    def _api_download_video(self, data):
        """发起视频下载（进入并发队列）。支持 page 参数只下载指定分P。"""
        bvid = data.get("bvid", "")
        title = data.get("title", bvid)
        username = data.get("username", "未知UP主")
        cookie = data.get("cookie", "")
        page = data.get("page")  # 可选：只下载指定分P（1-based 整数）
        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA，保证下载用登录态
        _user = self._download_owner(data)
        if not cookie:
            cookie = load_config().get("sessdata", "")

        if not bvid:
            self._json({"error": "缺少BV号"})
            return

        # 去重：整视频按 bvid；单集按 bvid#P{n}（互不影响）。按归属用户隔离。
        if page:
            if db.is_downloaded(bvid=f"{bvid}#P{page}", user=_user):
                self._json({"task_id": "", "already_downloaded": True})
                return
        else:
            if db.is_downloaded(bvid=bvid, user=_user):
                self._json({"task_id": "", "already_downloaded": True})
                return

        # 下载前预检 SESSDATA 有效性（过期直接提示，避免白等）
        err = self._preflight_check(cookie)
        if err:
            self._json({"error": err})
            return

        params = {
            "bvid": bvid, "title": title, "username": username,
            "cookie": cookie, "uid": data.get("uid", ""),
            "qn": data.get("qn") or _DEFAULT_QN, "task_type": "video", "page": page or None,
            "dynType": data.get("dynType") or "",
            "source": data.get("source") or "",          # watchlater / favorites（我的来源归档）
            "self_name": data.get("self_name") or "",     # B站昵称（下载目录顶层，服务端会用 SESSDATA 权威复核）
            "fav_name": data.get("fav_name") or "",       # 收藏夹名字（仅 favorites 来源，用于二级子目录）
            "user": DEFAULT_USER,                                # 下载归属用户（历史写入与去重都按它）
        }
        task_id = submit_download("video", params)
        self._json({"task_id": task_id})
    def _api_download_dynamic(self, data):
        """发起动态下载（进入并发队列）"""
        dynamic = data.get("dynamic", {})
        username = data.get("username", "未知UP主")
        cookie = data.get("cookie", "")
        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA
        _user = self._download_owner(data)
        if not cookie:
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

        # 下载前预检 SESSDATA 有效性（过期直接提示，避免白等）
        err = self._preflight_check(cookie)
        if err:
            self._json({"error": err})
            return

        # 动态类型 → 任务类型标签（用于前端图标/分类）
        dtype = dynamic.get("type", "")
        type_label = {"video": "dynamic_video", "image": "image", "text": "text"}.get(dtype, "dynamic")
        params = {
            "dynamic": dynamic, "username": username, "cookie": cookie,
            "self_name": data.get("self_name") or "",     # B站昵称（下载目录顶层）
            "uid": data.get("uid", ""), "qn": data.get("qn") or _DEFAULT_QN,
            "title": dynamic.get("title", dynamic.get("text", "")[:30]),
            "task_type": type_label, "page": page or None,
            "user": DEFAULT_USER,                                # 下载归属用户（历史写入与去重都按它）
        }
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
        # 标记取消：排队中的任务在 run 开头即退出；下载中的在循环检查点退出
        cancel_task(task_id)
        update_task(task_id, "cancelling", progress, "正在取消...")
        self._json({"ok": True})
    def _api_retry_task(self, data):
        """重试一条失败/已取消的任务（用其保存的 params 重新入队）。"""
        task_id = data.get("task_id", "")
        t = get_task(task_id)
        if not t:
            self._json({"ok": False, "error": "任务不存在"})
            return
        params = t.get("params")
        dup_key = self._task_bvid(t) if params else ""
        # 去重：若已有同 bvid/动态 id 的进行中任务，跳过重复提交，避免列表出现重复任务
        if dup_key:
            for tid, ot in snapshot_tasks(public=False).items():
                if tid == task_id:
                    continue
                if ot.get("status") in TASK_ACTIVE_STATUS and self._task_bvid(ot) == dup_key:
                    self._json({"ok": False, "reason": "active_exists",
                                "message": f"该视频正在下载中（任务 {tid[:6]}），已跳过重复提交"})
                    return
        if not params:
            self._json({"ok": False, "error": "该任务缺少重试参数"})
            return
        kind = "video" if t.get("type") == "video" else "dynamic"
        # 用保存的 params 重新入队（新建 task_id，旧任务保留为历史）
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
