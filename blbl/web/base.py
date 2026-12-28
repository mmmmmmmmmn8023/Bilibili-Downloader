# -*- coding: utf-8 -*-
"""base.py - HTTP 基础设施层（原 server.py 的 Handler 框架方法）。

从 server.py 搬出：
  * 15 个框架方法：end_headers / do_GET / do_POST / _dispatch / _json / _guard /
    _read_body / _serve_static / _client_ip / _check_same_origin /
    _preflight_check / log_message / _page_arg / _download_owner / _task_bvid
  * 它们依赖的模块级辅助：静态文件缓存、_BILI_ROUTES、_TOKEN_EXEMPT、
    _log_internal_error、_is_loopback_host、STATIC_DIR

业务方法（_api_* 等）已按模块拆到 blbl/web/*.py 的 mixin，由 Handler 多继承获得。
Handler 改为继承 BaseHandler，所有框架方法经由继承获得，方法名一字未改
——路由表用字符串反射调用，名字不能动。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from ..bilibili import BilibiliAPI
from ..db import DEFAULT_USER
from ..core.state import STATE
from .routes import GET_ROUTES, POST_ROUTES

# 程序根目录：blbl/web/base.py -> blbl/web -> blbl -> 根
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# 静态资源压缩缓存：{文件路径: (etag, 原始字节, gzip字节)}
# 文件不变时复用上次的 gzip 结果，避免每次请求都重新压缩（全部静态文件压缩一次约几十 ms）。
# 只缓存压缩产物，不缓存响应头；ETag 变化即视为换了文件，自动重算。
_STATIC_GZ_CACHE = {}
_STATIC_GZ_CACHE_LOCK = threading.Lock()
_STATIC_GZ_CACHE_MAX = 32   # 静态文件就十来个，32 足够，防异常膨胀

# B站登录态预检结果短缓存：{登录态哈希: (检查时刻, 错误文案或 None)}
# 每次提交下载都新建 BilibiliAPI 并打 3 次 B 站接口（spi+nav+nav），
# 批量提交 10 个任务时会把提交拖到秒级、还会触发风控；60 秒内复用同一次结果。
_PREFLIGHT_CACHE = {}
_PREFLIGHT_INFLIGHT = {}
_PREFLIGHT_LOCK = threading.Lock()
_PREFLIGHT_TTL = 60.0
_PREFLIGHT_CACHE_MAX = 64

# 需要 B 站登录态（扫码登录）才能用的接口：未配置时走 412 提示
_BILI_ROUTES = frozenset({
    "/api/search",
    "/api/videos",
    "/api/dynamics",
    "/api/video_pages",
    "/api/video_page_counts",
    "/api/self",
    "/api/watchlater",
    "/api/favorites",
    "/api/download/video",
    "/api/download/dynamic",
    "/api/auto/status",
    "/api/auto/check",
})

# 免访问令牌的接口：健康探针与 /api/me（前端据此决定是否弹口令框）。
_TOKEN_EXEMPT = frozenset({"/api/health", "/api/me", "/api/login", "/api/image"})


def _log_internal_error(method, path, exc):
    """记录 5xx 的真实原因到 stderr（服务器日志里能查），但不回吐给客户端。"""
    try:
        print(f"[500] {method} {path} -> {type(exc).__name__}: {exc}")
    except Exception:
        pass


def _is_loopback_host(host):
    """监听地址是否只对本机开放。非回环（0.0.0.0 / 局域网 IP）需要 token 鉴权。"""
    h = (host or "").strip().lower()
    return h in ("127.0.0.1", "localhost", "::1", "")


class BaseHandler(BaseHTTPRequestHandler):
    """HTTP 框架层基类。

    只放「所有业务 mixin 共用」的框架方法；业务方法（_api_*）由 Handler 通过
    多继承混入。子类只需把 Handler 继承自它即可，方法名与行为保持不变。
    """

    # HTTP/1.1 启用连接复用（keep-alive）。
    # BaseHTTPRequestHandler 默认 HTTP/1.0 = 每个请求新建并关闭一条 TCP，
    # 实测单请求 3ms 里有 2ms 是握手/拆除开销；改 1.1 后同一连接复用。
    # 前提是每个响应都带正确的 Content-Length —— 本文件所有响应都满足。
    protocol_version = "HTTP/1.1"

    # 所有响应统一补的安全响应头（nginx 已加 HSTS，这里补应用层能控制的三项）
    _SECURITY_HEADERS = (
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("X-Frame-Options", "SAMEORIGIN"),
    )

    def end_headers(self):
        # 在响应头结束前统一追加安全头：_json / _serve_static / 404 等所有路径都覆盖
        try:
            for _k, _v in self._SECURITY_HEADERS:
                self.send_header(_k, _v)
        except Exception:
            pass
        super().end_headers()

    # 关掉 Nagle 算法。HTTP/1.1 的 keep-alive 下，响应头/write 若被拆成多个小包，
    # 内核会把小包攒着等对端 ACK —— 实测直接引入 40ms 固定延迟（比 HTTP/1.0 慢十几倍）。
    # TCP_NODELAY 让小包立即发出。这个坑很隐蔽：协议版本改对了反而更慢，就是因为它。
    disable_nagle_algorithm = True

    def do_GET(self):
        """处理 GET 请求（网页访问 + API 查询）"""
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        try:
            if not self._guard(path):
                return
            if path in ("/", "/index.html"):
                self._serve_static("index.html", "text/html")
            elif path.startswith("/static/"):
                # 带 ?v=<版本> 的静态资源按内容寻址：版本号一改 URL 就变，可放心长缓存
                self._serve_static(path[8:], cache_key=(params.get("v") or [""])[0])
            else:
                self._dispatch(GET_ROUTES, parse_qs(parsed.query))
        except Exception as e:
            _log_internal_error("GET", path, e)
            self._json({"error": "服务器内部错误"}, 500)
    def do_POST(self):
        """处理 POST 请求（扫码登录、保存设置、发起下载）"""
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if not self._guard(path):
                # 鉴权/登录门拒绝时请求体尚未读取；HTTP/1.1 长连接必须关闭，
                # 否则剩余 body 会被当成下一条请求行解析。
                self.close_connection = True
                return
            # 跨站请求伪造防护：浏览器对「跨源 + 非简单请求」会先发预检，
            # 但 text/plain 这种简单请求不预检、直接发出，且响应头里没有 CORS 头时
            # 攻击者读不到回包——可它照样「生效」了（写配置、清历史都是副作用）。
            # 所以必须自己校验来源：带 Origin/Referer 的，主机必须和请求的 Host 一致。
            if not self._check_same_origin():
                self.close_connection = True
                self._json({"error": "拒绝跨站请求"}, 403)
                return
            body = self._read_body()
            try:
                data = json.loads(body) if body else {}
            except json.JSONDecodeError:
                self._json({"error": "请求体不是合法 JSON"}, 400)
                return
            if not isinstance(data, dict):
                self._json({"error": "请求体必须是 JSON 对象"}, 400)
                return
            self._dispatch(POST_ROUTES, data)
        except ValueError as e:
            # 可预期的输入错误（如请求体过大）：给出明确文案，但不回吐 traceback
            self._json({"error": str(e)}, 400)
        except Exception as e:
            # 内部异常不再把原始文本回吐给客户端：以前 ?page=abc 会返回
            # {"error": "invalid literal for int() with base 10: 'abc'"}，
            # 这类文本会泄露实现细节（函数名、变量名、路径）。
            _log_internal_error("POST", path, e)
            self._json({"error": "服务器内部错误"}, 500)
    def _dispatch(self, routes, payload):
        """按路由表分发；未命中返回 404（与旧行为一致）。"""
        name = routes.get(urlparse(self.path).path)
        if not name:
            self._json({"error": "Not found"}, 404)
            return
        getattr(self, name)(payload)
    def _download_owner(self, data):
        """单用户版：所有下载归属固定为 DEFAULT_USER。"""
        return DEFAULT_USER
    def _guard(self, path):
        """访问控制：非 /api/ 直接放行；/api/ 先过令牌门，再过 B站登录门。

        返回 False 表示已拒绝并已写出错误响应。
        """
        if not path.startswith("/api/"):
            return True
        if path in _TOKEN_EXEMPT:
            return True
        if STATE.AUTH_ENABLED and not self._has_valid_token():
            self._json({"error": "unauthorized", "hint": "请先登录（账号口令见部署时设置的凭据）"}, 401)
            return False
        if path in _BILI_ROUTES and not self._bili_login_ready():
            # 搜索是唯一「入参本身可能非法」的路由。用户输一串乱码时，如果先报
            # 「请扫码登录」，他会去折腾登录，实际该改的是搜索词。
            if path == "/api/search":
                q = (parse_qs(urlparse(self.path).query).get("query") or [""])[0]
                if q.strip() and not BilibiliAPI.parse_uid(q):
                    self._json({
                        "error": "无法解析 UID：请填 UP 主 UID（纯数字）或 space.bilibili.com/数字 的主页链接",
                        "code": "bad_uid",
                    }, 400)
                    return False
            self._json({
                "error": "未扫码登录 B站，请先到「设置 → 账号设置」扫码登录",
                "code": -101,
                "need_bili_login": True,
            }, 412)
            return False
        return True
    def _check_same_origin(self):
        """POST 的同源校验（防 CSRF）。

        规则：请求带了 Origin 或 Referer 时，其主机名必须与本次请求的 Host 一致；
        两者都没带（curl、脚本、部分老客户端）则放行——这些客户端本来就不受
        浏览器同源策略约束，拦了没有安全收益，只会把 CLI 弄坏。

        为什么不能只靠「没有 CORS 头就安全」：攻击页可以用 text/plain
        发简单请求，不触发预检；攻击者读不到回包，但请求已经执行了。
        """
        # 浏览器会带 Sec-Fetch-Site；cross-site 的写请求一律拒绝，
        # 即使攻击页用 text/plain 简单请求绕过 CORS 预检也过不了这一关。
        # curl / 脚本不带该头，行为不变（本地 CLI 仍可正常调用）。
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return False
        raw = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if not raw:
            return True
        try:
            src = urlparse(raw).netloc.lower()
        except Exception:
            return False
        if not src:
            return False
        # Host 头可能带端口；比较时把端口也算进去，避免 a.com:8080 冒充 a.com
        mine = (self.headers.get("Host") or "").lower()
        if not mine:
            return True
        if src == mine:
            return True
        # 反代场景：Host 可能是内网地址，而 Origin 是公网域名。
        # 这时靠 X-Forwarded-Host 兜底（Caddy 会带）。
        fwd = (self.headers.get("X-Forwarded-Host") or "").lower()
        if fwd and src == fwd:
            return True
        # 不再放行「同主机不同端口」：服务器部署下任意本地进程都能借这条绕过同源校验。
        return False
    def _serve_static(self, filename, content_type=None, cache_key=""):
        """读取并返回 static 目录下的文件（支持 gzip + 版本化长缓存 / ETag 协商）。

        性能要点：
        - gzip：static/ 下 11 个 JS 合计约 250KB，压缩后约 114KB；文本类资源必压。
        - 带 ?v= 版本参数的资源返回 immutable 长缓存（版本号一改 URL 就变）；
          index.html 与无版本参数的请求走 ETag 协商（按 mtime+size 生成，未改动时 304）。
        - 304 分支只有几十字节响应头，比重传整个文件快两个数量级。
        """
        # 防止路径穿越攻击
        filename = os.path.basename(filename)
        filepath = os.path.join(STATIC_DIR, filename)
        if not os.path.isfile(filepath):
            self.send_error(404)
            return
        # 带版本号参数的静态资源可长缓存（?v= 变了 URL 就变，浏览器自然拉新文件）；
        # index.html 与无版本参数的请求仍走 no-cache 协商，避免改动后用到旧文件。
        cache_control = ("public, max-age=31536000, immutable"
                         if cache_key else "no-cache")

        ext = os.path.splitext(filename)[1].lower()
        types = {
            ".html": "text/html",
            ".css": "text/css",
            ".js": "application/javascript",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
            ".webp": "image/webp",
        }
        ct = content_type or types.get(ext, "application/octet-stream")

        try:
            st = os.stat(filepath)
        except OSError:
            self.send_error(404)
            return
        # ETag 用 mtime+size：文件一改（哪怕是同大小改内容，mtime 也会变）就换值
        etag = '"%x-%x"' % (int(st.st_mtime_ns), st.st_size)

        # 协商缓存：客户端带了相同 ETag 就直接 304，不读文件、不压缩、不传 body
        inm = self.headers.get("If-None-Match")
        if inm and etag in inm:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return

        with open(filepath, "rb") as f:
            content = f.read()

        # 只压缩文本类资源；图片/字体本身已压缩，再 gzip 反而变大变慢
        _compressible = ct.startswith("text/") or ct in (
            "application/javascript", "application/json",
            "application/xml", "image/svg+xml")
        accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = _compressible and "gzip" in accept_enc and len(content) > 1024

        body = content
        encoding = None
        if use_gzip:
            # 先查缓存：同 ETag 的 gzip 结果直接复用，省掉重复压缩的 10ms
            cached = None
            try:
                with _STATIC_GZ_CACHE_LOCK:
                    hit = _STATIC_GZ_CACHE.get(filepath)
                if hit and hit[0] == etag:
                    cached = hit[2]
            except Exception:
                cached = None
            if cached is not None:
                body, encoding = cached, "gzip"
            else:
                try:
                    gz = gzip.compress(content, compresslevel=6)  # 6=速度/压缩比平衡点
                    if len(gz) < len(content):
                        body, encoding = gz, "gzip"
                        try:
                            with _STATIC_GZ_CACHE_LOCK:
                                if len(_STATIC_GZ_CACHE) >= _STATIC_GZ_CACHE_MAX:
                                    _STATIC_GZ_CACHE.clear()
                                _STATIC_GZ_CACHE[filepath] = (etag, content, gz)
                        except Exception:
                            pass
                except Exception:
                    body, encoding = content, None

        self.send_response(200)
        self.send_header("Content-Type", f"{ct}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        # no-cache = 每次用前先协商（发 If-None-Match），命中就 304，未命中才重传。
        # 比 no-store 快得多，又不会像 max-age 那样改动后还用旧文件。
        self.send_header("Cache-Control", cache_control)
        if _compressible:
            self.send_header("Vary", "Accept-Encoding")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.end_headers()
        self.wfile.write(body)
    def _json(self, data, code=200, extra_headers=None):
        try:
            content = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            # API 响应（尤其 config/backup/status）一律不缓存，避免浏览器/代理残留敏感数据
            self.send_header("Cache-Control", "no-store")
            for h, v in (extra_headers or []):
                self.send_header(h, v)
            self.end_headers()
            self.wfile.write(content)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            # 客户端在响应写完前断开连接（如刷新/关闭页面/取消请求），
            # 属正常网络抖动，静默忽略，不刷 traceback
            pass
    def _page_arg(self, params, default=1):
        """安全读取 ?page= 参数。

        以前是 int(params.get("page", ["1"])[0])，前端/爬虫传 ?page=abc 就抛
        ValueError，被外层 except 包成 500 并把原始异常文本回吐给客户端
        （实测：{"error": "invalid literal for int() with base 10: 'abc'"}）。
        """
        raw = params.get("page", [str(default)])[0]
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return default
        return val if val > 0 else default
    def _read_body(self):
        # 上限 8 MB：本服务的接口只收 JSON 配置/参数，正常请求远小于这个量级。
        # 以前按 Content-Length 无上限读取，一个 Content-Length: 999999999 的请求
        # 就能把进程内存吃光（而且 int() 遇到非数字还会直接抛异常变成 500）。
        _MAX_BODY = 8 * 1024 * 1024
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return ""
        if length > _MAX_BODY:
            self.close_connection = True
            raise ValueError("请求体过大（上限 8 MB）")
        return self.rfile.read(length).decode("utf-8", "replace")
    def _client_ip(self):
        """真实来访 IP：优先取反代下发的 X-Real-IP / X-Forwarded-For。

        为什么必须这么做：反代部署是 nginx → 127.0.0.1:8000，`client_address`
        恒为 127.0.0.1，于是节流桶变成**全站共享**——任意访客连打 5 次错密码，
        就能把管理员一起锁在门外（实测：同一秒内正确密码也返回 429）。
        nginx 侧已经下发了 X-Real-IP / X-Forwarded-For，这里直接用。

        安全边界：只有**来自回环**的请求才信任这些头。否则攻击者直连时随手伪造
        X-Forwarded-For 就能换桶绕过限速（头是客户端可任意设置的）。
        取 XFF 最右一段：它是最近一跳反代写入的值，左侧全是客户端可伪造的。
        """
        peer = self.client_address[0] if getattr(self, "client_address", None) else "?"
        if not _is_loopback_host(peer):
            return peer
        real = (self.headers.get("X-Real-IP") or "").strip()
        if real:
            return real
        xff = (self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            last = xff.split(",")[-1].strip()
            if last:
                return last
        return peer
    def _task_bvid(self, t):
        """从任务对象提取去重键（video 取 bvid；dynamic 取 bvid 或动态 id）。"""
        params = t.get("params") or {}
        if t.get("type") == "video":
            return params.get("bvid") or ""
        dyn = params.get("dynamic") or {}
        return dyn.get("bvid") or str(dyn.get("id") or "")
    def _preflight_check(self, cookie):
        """下载前预检 B站登录态有效性。
        返回错误提示字符串（应直接拦截下载）；返回 None 表示可继续。
        仅当明确判定为『未登录/过期』(-101 或 nav 成功但 isLogin=False) 才拦截，
        风控类错误(-352/-412 等)不拦截，留给实际下载流程处理。

        结果按 cookie 内容哈希做 60 秒短缓存：批量提交时 10 个请求并发进来，
        每个都新建 BilibiliAPI 打 3 次 B 站接口既慢又容易触发风控；而且
        真正有效的登录态在 60 秒内不可能变成过期，复用检查结果安全。
        """
        if not cookie:
            return None
        try:
            ck = hashlib.sha256(str(cookie).encode("utf-8", "ignore")).hexdigest()[:32]
        except Exception:
            ck = ""
        now = time.time()
        wait_event = None
        is_owner = True
        if ck:
            with _PREFLIGHT_LOCK:
                hit = _PREFLIGHT_CACHE.get(ck)
                if hit and (now - hit[0]) < _PREFLIGHT_TTL:
                    return hit[1]
                # 单飞（single-flight）：同 cookie 的并发预检只让第一个请求去问 B 站，
                # 其余等待它把结果写进缓存后直接复用；否则批量 10 并发会同时打 10 次 checkLogin。
                wait_event = _PREFLIGHT_INFLIGHT.get(ck)
                if wait_event is None:
                    wait_event = threading.Event()
                    _PREFLIGHT_INFLIGHT[ck] = wait_event
                else:
                    is_owner = False
        if not is_owner:
            wait_event.wait(timeout=20)
            with _PREFLIGHT_LOCK:
                hit = _PREFLIGHT_CACHE.get(ck)
            if hit and (time.time() - hit[0]) < _PREFLIGHT_TTL:
                return hit[1]
            return None
        err = None
        try:
            try:
                st = BilibiliAPI(cookie).check_login()
                if not st.get("login") and st.get("code") in (-101, 0):
                    err = (f"B站登录已失效或过期（{st.get('msg', '')}），"
                           f"请在右上角「设置 → 账号设置」重新扫码登录后再下载。")
            except Exception:
                err = None
            if ck:
                with _PREFLIGHT_LOCK:
                    if len(_PREFLIGHT_CACHE) >= _PREFLIGHT_CACHE_MAX:
                        _PREFLIGHT_CACHE.clear()
                    _PREFLIGHT_CACHE[ck] = (now, err)
            return err
        finally:
            if ck:
                with _PREFLIGHT_LOCK:
                    if _PREFLIGHT_INFLIGHT.get(ck) is wait_event:
                        _PREFLIGHT_INFLIGHT.pop(ck, None)
                wait_event.set()
    def log_message(self, *args):
        pass
