# -*- coding: utf-8 -*-
"""download.py - 下载提交/取消/重试/清理 的 HTTP 接口 mixin。

方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（与 server.py 共享同一批对象）。
"""

from __future__ import annotations

import os
import re
import time
import shutil
import zipfile
import secrets
import threading
from urllib.parse import quote

from ..core.bindutil import bind_namespace

_NAMES = ('DEFAULT_USER', 'LOCAL_RELAY', 'STATE', 'TASK_ACTIVE_STATUS', '_DEFAULT_QN', 'cancel_task', 'clear_cancel', 'db', 'download_tasks', 'get_task', 'load_config', 'snapshot_tasks', 'submit_download', 'tasks_lock', 'update_task', 'update_task_if', '_dyn_type_label')

# 活跃任务去重 + 入队的串行化锁：两个并发请求同时通过去重检查后都入队，
# 会留下两条同目标的任务。只在「再查一次 + submit」这一小段持锁，
# 不包含预检网络请求，避免把提交拖慢。
_DL_SUBMIT_LOCK = threading.Lock()

_LOCAL_ALLOWED_EXT = frozenset({
    ".mp4", ".flv", ".mov", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".txt",
})
_LOCAL_MIME = {
    ".mp4": "video/mp4", ".flv": "video/x-flv", ".mov": "video/quicktime",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".txt": "text/plain; charset=utf-8",
    ".zip": "application/zip",
}
_LOCAL_TICKET_TTL = 1800          # 票据有效期 30 分钟（供下载与 Range 续传重试）
_LOCAL_IDLE_CLEAN_S = 1800        # 中断/未取走的暂存目录空闲 30 分钟清理
_LOCAL_HARD_AGE_S = 6 * 3600      # 暂存目录最长存活 6 小时
_LOCAL_TASK_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")


def _parse_range_header(raw, size):
    """解析单段 bytes Range。返回 (start, end, is_range)；非法/越界返回 None。"""
    if not raw:
        return 0, max(0, size - 1), False
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", str(raw).strip())
    if not m or size <= 0:
        return None
    a, b = m.group(1), m.group(2)
    if not a and not b:
        return None
    if not a:
        suffix = int(b)
        if suffix <= 0:
            return None
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(a)
        end = int(b) if b else size - 1
        end = min(end, size - 1)
    if start < 0 or start > end or start >= size:
        return None
    return start, end, True


def _disposition_header(filename):
    """生成兼容中文名的 Content-Disposition（RFC 5987 + ASCII 兜底）。"""
    ext = os.path.splitext(filename or "")[1] or ".bin"
    ascii_base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(filename or "")[0]).strip("._")
    ascii_name = (ascii_base[:80] or "download") + re.sub(r"[^A-Za-z0-9.]", "", ext).lower()
    return 'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (
        ascii_name, quote(filename or "download", safe=""))


class LocalStageRelay:
    """「下载到本地」暂存与浏览器回传管理器。

    文件只放在 <data>/.local_stage/<task_id>/：
      - 不在网盘同步扫描的 downloads/ 根目录下，也不会被同步上传或清理；
      - 浏览器完整取走后（且无其它并发读取连接）立即删除整个任务暂存目录；
      - 中断/未取走的由空闲 TTL 与硬存活上限兜底清理；启动时清空上次残留。
    取流只认短期票据（不放主 token 到 URL），并强制校验文件 realpath 在暂存目录内。
    """

    def __init__(self, stage_root):
        self.stage_root = os.path.abspath(stage_root)
        self._lock = threading.RLock()
        self._tickets = {}
        self._gc_stop = threading.Event()
        self._gc_thread = None

    def _task_dir(self, task_id):
        tid = str(task_id or "")
        if not _LOCAL_TASK_ID_RE.fullmatch(tid):
            return None
        root_real = os.path.realpath(self.stage_root)
        candidate = os.path.join(root_real, tid)
        if os.path.dirname(os.path.realpath(candidate)) != root_real:
            return None
        return candidate

    def _safe_rmtree(self, task_id):
        d = self._task_dir(task_id)
        if not d:
            return False
        shutil.rmtree(d, ignore_errors=True)
        return True

    def cleanup_task(self, task_id):
        with self._lock:
            tid = str(task_id or "")
            for tk in [k for k, v in self._tickets.items() if v.get("task_id") == tid]:
                self._tickets.pop(tk, None)
        self._safe_rmtree(task_id)

    def cleanup_startup(self):
        """服务启动时清理上次进程遗留的所有本地暂存目录。"""
        try:
            os.makedirs(self.stage_root, exist_ok=True)
            names = os.listdir(self.stage_root)
        except OSError:
            return
        for name in names:
            if _LOCAL_TASK_ID_RE.fullmatch(name):
                self._safe_rmtree(name)

    def collect_files(self, task_id, files_hint=None):
        task_dir = self._task_dir(task_id)
        if not task_dir or not os.path.isdir(task_dir):
            return []
        root_real = os.path.realpath(task_dir)
        candidates = []
        if isinstance(files_hint, (list, tuple)):
            candidates = [p for p in files_hint if isinstance(p, str)]
        else:
            for dp, _, fns in os.walk(task_dir):
                for fn in fns:
                    if fn.startswith(".") or fn.startswith("_ffmpeg_"):
                        continue
                    if fn in ("__bundle.zip", "__bundle.zip.tmp"):
                        continue
                    candidates.append(os.path.join(dp, fn))
        out = []
        seen = set()
        for p in sorted(candidates):
            if os.path.basename(p).startswith("_ffmpeg_"):
                continue
            if os.path.splitext(p)[1].lower() not in _LOCAL_ALLOWED_EXT:
                continue
            real = os.path.realpath(p)
            if not real.startswith(root_real + os.sep):
                continue
            if not os.path.isfile(real) or real in seen:
                continue
            seen.add(real)
            out.append(real)
        return out

    def _build_zip(self, task_dir, files, title):
        zip_path = os.path.join(task_dir, "__bundle.zip")
        tmp_path = zip_path + ".tmp"
        try:
            z_mtime = os.path.getmtime(zip_path) if os.path.isfile(zip_path) else 0
            fresh = z_mtime and all(os.path.getmtime(f) <= z_mtime for f in files)
            if not fresh:
                with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                    for f in files:
                        arc = os.path.relpath(f, task_dir).replace(os.sep, "/")
                        zf.write(f, arcname=arc)
                os.replace(tmp_path, zip_path)
        finally:
            if os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        clean_title = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", str(title or "")).strip()[:60]
        name = (clean_title or "本地文件-" + task_dir.rsplit(os.sep, 1)[-1][:8]) + ".zip"
        return zip_path, name

    def prepare(self, task_id, title="", files_hint=None):
        task_dir = self._task_dir(task_id)
        if not task_dir:
            return {"ok": False, "expired": True, "error": "本地暂存目录无效"}
        files = self.collect_files(task_id, files_hint)
        if not files:
            return {"ok": False, "expired": True,
                    "error": "本地暂存文件已清理或不存在，请重新下载"}
        try:
            if len(files) == 1:
                serve_path, filename, mode = files[0], os.path.basename(files[0]), "file"
            else:
                serve_path, filename = self._build_zip(task_dir, files, title)
                mode = "zip"
        except Exception as e:
            return {"ok": False, "error": "打包本地文件失败：%s" % str(e)[:120]}
        ticket = secrets.token_urlsafe(24)
        now = time.time()
        entry = {
            "task_id": str(task_id), "task_dir": task_dir, "path": serve_path,
            "filename": filename, "created": now, "last_touch": now,
            "expires": now + _LOCAL_TICKET_TTL, "uses": 200, "refs": 0, "done": False,
        }
        with self._lock:
            self._tickets[ticket] = entry
        return {"ok": True, "url": "/api/local_dl?ticket=" + quote(ticket, safe=""),
                "mode": mode, "name": filename, "count": len(files)}

    def _release_ref(self, entry, completed):
        task_id = entry["task_id"]
        remove_dir = False
        with self._lock:
            entry["refs"] = max(0, int(entry.get("refs") or 0) - 1)
            entry["last_touch"] = time.time()
            if completed:
                entry["done"] = True
            group = [v for v in self._tickets.values() if v.get("task_id") == task_id]
            any_reader = any(v.get("refs", 0) > 0 for v in group)
            any_done = any(v.get("done") for v in group)
            if not any_reader and any_done:
                for tk in [k for k, v in self._tickets.items() if v.get("task_id") == task_id]:
                    self._tickets.pop(tk, None)
                remove_dir = True
        if remove_dir:
            self._safe_rmtree(task_id)

    def serve(self, handler, params):
        def _qp(name):
            v = (params or {}).get(name)
            if isinstance(v, (list, tuple)):
                return v[0] if v else ""
            return v or ""

        ticket = str(_qp("ticket") or "").strip()
        now = time.time()
        entry = None
        with self._lock:
            e = self._tickets.get(ticket)
            if e and now >= e.get("expires", 0):
                self._tickets.pop(ticket, None)
                e = None
            if e and int(e.get("uses") or 0) > 0:
                e["uses"] -= 1
                e["refs"] = int(e.get("refs") or 0) + 1
                e["last_touch"] = now
                entry = e
        if entry is None:
            try:
                handler._json({"ok": False, "error": "下载链接已过期或已被使用完，请重新获取"}, 410)
            except Exception:
                pass
            return

        completed = False
        try:
            serve_path = entry["path"]
            task_dir_real = os.path.realpath(entry["task_dir"])
            real = os.path.realpath(serve_path)
            if (os.path.dirname(task_dir_real) != os.path.realpath(self.stage_root)
                    or not real.startswith(task_dir_real + os.sep)
                    or not os.path.isfile(real)):
                handler._json({"ok": False, "error": "本地暂存文件已清理，请重新下载"}, 410)
                return
            size = os.path.getsize(real)
            rng = _parse_range_header(handler.headers.get("Range"), size)
            if rng is None:
                handler.close_connection = True
                handler.send_response(416)
                handler.send_header("Content-Range", "bytes */%d" % size)
                handler.send_header("Content-Length", "0")
                handler.send_header("Connection", "close")
                handler.end_headers()
                return
            start, end, is_range = rng
            length = max(0, end - start + 1)
            ext = os.path.splitext(real)[1].lower()
            ct = _LOCAL_MIME.get(ext, "application/octet-stream")
            handler.close_connection = True
            handler.send_response(206 if is_range else 200)
            handler.send_header("Content-Type", ct)
            handler.send_header("Content-Length", str(length))
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Content-Disposition", _disposition_header(entry["filename"]))
            handler.send_header("Cache-Control", "private, no-store")
            handler.send_header("X-Accel-Buffering", "no")
            handler.send_header("Connection", "close")
            if is_range:
                handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            handler.end_headers()
            try:
                handler.connection.settimeout(60)
            except Exception:
                pass
            sent = 0
            with open(real, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(262144, remaining))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
                    sent += len(chunk)
            # 只有非 Range 的完整文件请求（200）写满才算整个文件已取走；
            # 部分 Range（206，如多线程下载器的探针/分段）完成后必须保留文件供后续分段。
            completed = (not is_range and sent == length)
        except Exception:
            completed = False
        finally:
            self._release_ref(entry, completed)

    def start_gc(self):
        with self._lock:
            if self._gc_thread is not None:
                return
            self._gc_stop.clear()
            t = threading.Thread(target=self._gc_loop, name="bili-local-stage-gc", daemon=True)
            self._gc_thread = t
            t.start()

    def stop_gc(self):
        self._gc_stop.set()

    def _sweep_once(self):
        now = time.time()
        to_remove = []
        with self._lock:
            by_task = {}
            for tk, v in self._tickets.items():
                if now >= v.get("expires", 0) and v.get("refs", 0) == 0:
                    self._tickets.pop(tk, None)
                    continue
                by_task.setdefault(v.get("task_id"), []).append(v)
            for tid, entries in by_task.items():
                if not tid:
                    continue
                if any(v.get("refs", 0) > 0 for v in entries):
                    continue
                last_touch = max(v.get("last_touch", 0) for v in entries)
                created = min(v.get("created", now) for v in entries)
                if now - last_touch > _LOCAL_IDLE_CLEAN_S or now - created > _LOCAL_HARD_AGE_S:
                    for tk in [k for k, v in self._tickets.items() if v.get("task_id") == tid]:
                        self._tickets.pop(tk, None)
                    to_remove.append(tid)
            active_tids = {v.get("task_id") for v in self._tickets.values()}
        # 清理从未生成票据或票据已消失的孤儿暂存目录（按目录最后修改时间计空闲）
        try:
            for name in os.listdir(self.stage_root):
                if not _LOCAL_TASK_ID_RE.fullmatch(name) or name in active_tids:
                    continue
                d = self._task_dir(name)
                if d and now - os.path.getmtime(d) > _LOCAL_IDLE_CLEAN_S:
                    to_remove.append(name)
        except OSError:
            pass
        for tid in set(to_remove):
            self._safe_rmtree(tid)

    def _gc_loop(self):
        while not self._gc_stop.wait(30.0):
            try:
                self._sweep_once()
            except Exception:
                pass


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

    def _find_active_dup(self, target_keys, target="server"):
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
            ot_target = str((ot.get("params") or {}).get("target") or ot.get("target") or "server")
            want_target = "local" if target == "local" else "server"
            if ("local" if ot_target == "local" else "server") != want_target:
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

    def _resolve_download_target(self, data):
        """只供网页手动下载接口调用；自动监控在 _auto_submit 强制传 server。"""
        raw = data.get("target")
        if raw is None or str(raw).strip() == "":
            raw = load_config().get("download_target") or "server"
        return "local" if str(raw).strip().lower() == "local" else "server"

    def _api_local_dl_prepare(self, data):
        """本地转存任务完成后换短期取流票据（走正常 X-Access-Token 鉴权）。"""
        task_id = str((data or {}).get("task_id") or "").strip()
        t = get_task(task_id)
        if not t:
            self._json({"ok": False, "error": "任务不存在或已被清理"}, 404)
            return
        is_local = (t.get("target") == "local"
                    or (t.get("params") or {}).get("target") == "local")
        if not is_local:
            self._json({"ok": False, "error": "该任务不是「下载到本地」任务"}, 400)
            return
        st = t.get("status")
        if st != "done":
            code = 409 if st in TASK_ACTIVE_STATUS else 400
            self._json({"ok": False, "error": "任务尚未成功完成，暂不能下载到本地"}, code)
            return
        res = LOCAL_RELAY.prepare(task_id, title=t.get("title") or "")
        if not res.get("ok"):
            self._json(res, 410 if res.get("expired") else 500)
            return
        self._json(res)

    def _api_local_dl(self, params):
        """凭短期票据取流（支持 Range 与 zip，完整传完自动清理暂存目录）。"""
        LOCAL_RELAY.serve(self, params)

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
        _target = self._resolve_download_target(data)
        if _target != "local" and page:
            # 整视频已下载时，任一分P自然也算已下载；单集记录与整条记录都检查
            if (db.is_downloaded(bvid=f"{bvid}#P{page}", user=_user)
                    or db.is_downloaded(bvid=bvid, user=_user)):
                self._json({"task_id": "", "already_downloaded": True})
                return
        elif _target != "local":
            if db.is_downloaded(bvid=bvid, user=_user):
                self._json({"task_id": "", "already_downloaded": True})
                return

        # 活跃任务去重：同一视频/分P已在排队或下载中时复用原任务，避免重复入队。
        # 也覆盖「请求发出后客户端断开（499）、用户又点一次」的场景。
        _dup_keys = set()
        _suffix = f"#p{page}" if page else ""
        if bvid:
            _dup_keys.add("v:" + str(bvid) + _suffix)
        _dup = self._find_active_dup(_dup_keys, target=_target)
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
            "target": _target,
        }
        with _DL_SUBMIT_LOCK:
            _dup = self._find_active_dup(_dup_keys, target=_target)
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
        _target = self._resolve_download_target(data)
        if _target != "local" and db.is_downloaded(data_dyid=dyn_hist_id, user=_user):
            self._json({"task_id": "", "already_downloaded": True})
            return
        bvid = dynamic.get("bvid", "")
        vid_hist_id = f"{bvid}#P{page}" if (bvid and page) else bvid
        if _target != "local" and bvid and db.is_downloaded(bvid=vid_hist_id, user=_user):
            self._json({"task_id": "", "already_downloaded": True})
            return
        if _target != "local" and page and (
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
        _dup = self._find_active_dup(_dup_keys, target=_target)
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
            "target": _target,
        }
        with _DL_SUBMIT_LOCK:
            _dup = self._find_active_dup(_dup_keys, target=_target)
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
        _retry_target = "local" if params.get("target") == "local" else "server"
        _dup = self._find_active_dup(dup_keys, target=_retry_target)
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
            _dup = self._find_active_dup(dup_keys, target=_retry_target)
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
                    if t.get("target") == "local" or (t.get("params") or {}).get("target") == "local":
                        LOCAL_RELAY.cleanup_task(tid)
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
        if t.get("target") == "local" or (t.get("params") or {}).get("target") == "local":
            LOCAL_RELAY.cleanup_task(task_id)
        self._json({"ok": True, "task_id": task_id})
