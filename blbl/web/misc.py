# -*- coding: utf-8 -*-
"""misc.py - 系统状态 / 健康检查 / 日志下载 / 清理历史 的 HTTP 接口 mixin。

从 server.py 的 Handler 搬出：4 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（名字与对象完全一致，方法体一字未改）。
"""

from __future__ import annotations

import hmac
import hashlib
import io
import threading
from urllib.parse import urljoin as _urljoin
from urllib.parse import urlparse as _urlparse

from ..core.bindutil import bind_namespace
from ..core.auth import _derive_image_key

_NAMES = ('DEFAULT_USER', 'LOGS_DIR', 'STATE', '_autoclean_tasks', '_current_access_token', 'db', 'get_download_base', 'json', 'os', 'snapshot_tasks', 'snapshot_tasks_incremental', 'time')

# ========================================================
# 受限图片代理：仅 B站图片域名、并发上限 1；仅头像类可选小磁盘缓存（非头像不缓存）
# ========================================================
_IMG_MAX_FETCH_BYTES = 15 * 1024 * 1024
# 头像回源（首屏会同时拉多个 UP 头像）与非头像图片分开限流：各 2 并发。
# 仍保留总量上限，避免把 B站图床打爆；超时拿不到锁依然 302 回原图。
_AVATAR_SEM = threading.BoundedSemaphore(2)
_IMG_SEM = threading.BoundedSemaphore(2)
_AVATAR_CACHE_MAX_BYTES = 30 * 1024 * 1024
_AVATAR_CACHE_TTL = 7 * 86400
_AVATAR_BROWSER_MAX_AGE = 86400
_AVATAR_CACHE_LOCK = threading.Lock()
_AVATAR_CACHE_BYTES = None
_IMG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _img_url_allowed(raw):
    if not raw or len(raw) > 2048:
        return False
    try:
        pu = _urlparse(raw)
    except Exception:
        return False
    if pu.scheme not in ("http", "https"):
        return False
    if pu.username or pu.password:
        return False
    host = (pu.hostname or "").lower().strip(".")
    if not (host == "hdslb.com" or host.endswith(".hdslb.com")
            or host == "biliimg.com" or host.endswith(".biliimg.com")):
        return False
    if pu.port not in (None, 80, 443):
        return False
    return True


def _img_fetch(url, verify_ssl):
    from curl_cffi import requests as cffi_requests
    sess = cffi_requests.Session(impersonate="chrome", verify=bool(verify_ssl))
    try:
        cur = url
        for _ in range(4):
            if not _img_url_allowed(cur):
                raise RuntimeError("图片地址不在白名单")
            resp = None
            try:
                resp = sess.get(cur, timeout=8, allow_redirects=False, headers={
                    "User-Agent": _IMG_UA,
                    "Referer": "https://www.bilibili.com/",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                })
                status = int(resp.status_code or 0)
                if status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location") or ""
                    if not loc:
                        raise RuntimeError("图片跳转缺少地址")
                    nxt = _urljoin(cur, loc)
                    if not _img_url_allowed(nxt):
                        raise RuntimeError("图片跳转目标不在白名单")
                    cur = nxt
                    continue
                if status != 200:
                    raise RuntimeError("图片源返回 HTTP %s" % status)
                ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if not ct.startswith("image/"):
                    raise RuntimeError("图片源返回非图片内容")
                data = resp.content or b""
                if not data:
                    raise RuntimeError("图片内容为空")
                if len(data) > _IMG_MAX_FETCH_BYTES:
                    raise RuntimeError("图片过大")
                return data, ct
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        raise RuntimeError("图片跳转次数过多")
    finally:
        try:
            sess.close()
        except Exception:
            pass


def _img_convert(data, ct, width):
    """返回 (bytes, content_type, cacheable)；GIF/动图/失败时回退原图。"""
    if ct in ("image/gif", "image/svg+xml"):
        return data, ct, False
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(data))
        if getattr(im, "is_animated", False):
            return data, ct, False
        im = ImageOps.exif_transpose(im)
        if im.width > width:
            nh = max(1, int(round(im.height * width / float(im.width))))
            im = im.resize((width, nh), Image.Resampling.LANCZOS)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        out = io.BytesIO()
        im.save(out, format="WEBP", quality=80, method=4)
        res = out.getvalue()
        if not res:
            raise ValueError("empty webp")
        return res, "image/webp", True
    except Exception:
        return data, ct or "application/octet-stream", False


def _avatar_cache_dir():
    return os.path.join(getattr(db, "_DATA_DIR", "") or "", ".cache", "avatars")


def _avatar_cache_key(url, width):
    return hashlib.sha256(("avatar|%d|%s" % (int(width), str(url))).encode("utf-8")).hexdigest()


def _avatar_cache_path(key):
    return os.path.join(_avatar_cache_dir(), key[:2], key + ".webp")


def _avatar_cache_get(key):
    p = _avatar_cache_path(key)
    try:
        if not os.path.isfile(p):
            return None
        st = os.stat(p)
        if time.time() - st.st_mtime > _AVATAR_CACHE_TTL:
            os.remove(p)
            return None
        os.utime(p, None)
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return None


def _avatar_cache_put(key, data):
    global _AVATAR_CACHE_BYTES
    p = _avatar_cache_path(key)
    with _AVATAR_CACHE_LOCK:
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".%d.tmp" % threading.get_ident()
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, p)
            if _AVATAR_CACHE_BYTES is None:
                n = 0
                for dp, _dn, fns in os.walk(_avatar_cache_dir()):
                    for fn in fns:
                        try:
                            n += os.path.getsize(os.path.join(dp, fn))
                        except OSError:
                            pass
                _AVATAR_CACHE_BYTES = n
            else:
                _AVATAR_CACHE_BYTES += len(data)
            if _AVATAR_CACHE_BYTES > _AVATAR_CACHE_MAX_BYTES:
                files = []
                for dp, _dn, fns in os.walk(_avatar_cache_dir()):
                    for fn in fns:
                        if not fn.endswith(".webp"):
                            continue
                        fp = os.path.join(dp, fn)
                        try:
                            st = os.stat(fp)
                            files.append((st.st_mtime, st.st_size, fp))
                        except OSError:
                            pass
                files.sort(key=lambda x: x[0])
                target = int(_AVATAR_CACHE_MAX_BYTES * 0.8)
                for _mt, sz, fp in files:
                    if _AVATAR_CACHE_BYTES <= target:
                        break
                    try:
                        os.remove(fp)
                        _AVATAR_CACHE_BYTES -= sz
                    except OSError:
                        pass
        except OSError:
            pass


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

    def _img_send(self, body, ct, cacheable=True, max_age=86400):
        try:
            self.send_response(200)
            self.send_header("Content-Type", ct or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            if cacheable:
                self.send_header("Cache-Control", "private, max-age=%d" % int(max_age))
            else:
                self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    def _img_redirect(self, url):
        try:
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    def _api_image(self, params):
        """B站图片缩略/预览代理：域名白名单 + 并发 1 + 无权限时 302 回原图地址。"""
        raw = str((params.get("url") or [""])[0] or "").strip()
        if not _img_url_allowed(raw):
            try:
                self.send_response(400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", "13")
                self.end_headers()
                self.wfile.write(b"bad image url")
            except Exception:
                pass
            return
        if STATE.AUTH_ENABLED:
            expected = _derive_image_key(_current_access_token() or "")
            k = str((params.get("k") or [""])[0] or "")
            if not expected or not k or not hmac.compare_digest(k, expected):
                try:
                    self.send_response(403)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", "12")
                    self.end_headers()
                    self.wfile.write(b"image denied")
                except Exception:
                    pass
                return
        try:
            w = int((params.get("w") or ["320"])[0])
        except Exception:
            w = 320
        w = max(32, min(2048, w))
        avatar = str((params.get("avatar") or [""])[0] or "").strip().lower() in ("1", "true", "yes")
        avatar_key = _avatar_cache_key(raw, w) if avatar else ""
        if avatar:
            cached = _avatar_cache_get(avatar_key)
            if cached is not None:
                self._img_send(cached, "image/webp", True, max_age=_AVATAR_BROWSER_MAX_AGE)
                return
        sem = _AVATAR_SEM if avatar else _IMG_SEM
        if not sem.acquire(timeout=6.0):
            self._img_redirect(raw)
            return
        try:
            try:
                if avatar:
                    cached = _avatar_cache_get(avatar_key)
                    if cached is not None:
                        self._img_send(cached, "image/webp", True, max_age=_AVATAR_BROWSER_MAX_AGE)
                        return
                from ..bili.runtime import RUNTIME
                data, ct = _img_fetch(raw, RUNTIME.verify_ssl)
                out, out_ct, cacheable = _img_convert(data, ct, w)
                if avatar and cacheable:
                    _avatar_cache_put(avatar_key, out)
                self._img_send(out, out_ct, cacheable, max_age=(_AVATAR_BROWSER_MAX_AGE if avatar else 86400))
            except Exception:
                self._img_redirect(raw)
        finally:
            sem.release()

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
