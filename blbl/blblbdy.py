#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""blblbdy —— B站下载器专用的百度网盘客户端。

本模块按百度现行 xpan 协议自行实现，不依赖任何第三方网盘客户端：

    授权（设备码模式，无需回调地址、无需注册 redirect_uri）
      GET  /oauth/2.0/device/code          取 user_code + device_code
      GET  /oauth/2.0/token (device_token) 轮询换 access_token
      GET  /oauth/2.0/token (refresh_token) 过期后续期

    上传（三段式分片，支持任意大小）
      POST /rest/2.0/xpan/file?method=precreate       提交分片 MD5 换 uploadid
      POST /rest/2.0/pcs/superfile2?method=upload     逐个分片上传
      POST /rest/2.0/xpan/file?method=create          用 block_list 合并

    文件管理
      GET  /rest/2.0/xpan/file?method=list            列目录
      POST /rest/2.0/xpan/file?method=create&isdir=1  建目录
      POST /rest/2.0/xpan/file?method=filemanager     移动/复制/重命名/删除

踩过的坑（都已在这里规避）：

  * filemanager 的 filelist 必须是【对象数组】：
        [{"path": "/apps/x/src", "dest": "/apps/x/dst", "newname": "a.mp4"}]
    只传字符串数组 ["/apps/x/src"] 会得到 errno=2，看起来像"没权限"，
    实际是参数格式不对 —— 只有 delete 恰好接受字符串数组。
  * create 建目录时若目标已存在，百度会静默改名成 xxx_20261212_014823
    并返回 errno=0。所以建目录前必须先 list 父目录确认不存在。
  * 部分响应带 Content-Encoding: gzip 但内容并未压缩，requests 默认解码会
    抛 ContentDecodingError。必须显式 Accept-Encoding: identity。
  * 上传分片/创建文件都要带 openapi=xpansdk 参数，否则部分应用会被拒。
"""

import hashlib
import json
import os
import re
import time
import urllib.parse

__all__ = ["Blblbdy", "AuthError", "UploadError", "retry"]


def _safe_error(value, limit=400):
    """异常文本脱敏：requests 异常会带出完整 URL 查询串。"""
    text = str(value if value is not None else "")
    text = re.sub(
        r"(?i)(access_token|refresh_token|client_secret|client_id|device_code|code)=([^&\s\"']+)",
        r"\1=***", text,
    )
    text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*", r"\1***", text)
    return text[:limit]

# ---- 常量 ----
OPENAPI_MARK = "xpansdk"          # 百度要求第三方 SDK 带这个标识
OAUTH_HOST = "https://openapi.baidu.com"
PAN_HOST = "https://pan.baidu.com"
XPAN_FILE = PAN_HOST + "/rest/2.0/xpan/file"
XPAN_NAS = PAN_HOST + "/rest/2.0/xpan/nas"
XPAN_MULTI = PAN_HOST + "/rest/2.0/xpan/multimedia"
SLICE_HOSTS = (
    "https://c.pcs.baidu.com/rest/2.0/pcs/superfile2",
    "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2",
)

DEFAULT_SLICE = 4 * 1024 * 1024   # 4MB 一片；实测 45MB 文件 11 片约 8 秒传完
APP_DIR_ROOT = "/apps"            # 应用目录固定挂在 /apps 下

# 常见 errno（只列实际会遇到的）
ERRNO_OK = 0
ERRNO_PARAM = 2                   # 参数错误（多为 filelist 格式不对）
ERRNO_NEED_AUTH = (110, 111)      # access_token 失效 / 过期
ERRNO_NO_SPACE = 12               # 源文件不存在（move 时常见，别误判成冲突）
ERRNO_NOT_AUTHORIZED = 31064      # 该文件未授权（多为分片上传中间态）
ERRNO_FILE_EXISTS = 31066         # 目标已存在同名文件


def _auth_errno(j):
    try:
        return j.get("errno") in ERRNO_NEED_AUTH or j.get("error_code") in ERRNO_NEED_AUTH
    except Exception:
        return False


class AuthError(RuntimeError):
    """授权相关失败：token 缺失/过期/被拒。"""


class UploadError(RuntimeError):
    """上传失败：precreate/分片/create 任一阶段出错。"""


def retry(fn, times=3, delay=1.0, backoff=2.0, catch=(Exception,)):
    """简单重试：失败按指数退避。用于网络抖动，不做业务级重试。"""
    last = None
    wait = delay
    for i in range(max(1, times)):
        try:
            return fn()
        except catch as e:
            last = e
            if i == times - 1:
                break
            time.sleep(wait)
            wait *= backoff
    raise last


class Blblbdy:
    """一个实例 = 一个百度应用凭据 + 一个网盘账号。

    用法：

        cli = Blblbdy(app_key="...", secret_key="...", token_file=".token.json")
        cli.ensure_token()                       # 有 token 且未过期就直接用
        cli.upload("/本地/a.mp4", "bilibili/x.mp4")
        cli.list("/apps/myapp")
        cli.mkdir("/apps/myapp/sub")
        cli.move("/apps/myapp/a", "/apps/myapp/b", newname="c")
    """

    # 应用目录：/apps/<app_dir_name>。百度规定 filemanager/meta/download
    # 只能操作应用自己的目录，所以这里要写对。
    app_dir_name = "blblbdy"

    def __init__(self, app_key, secret_key, token_file=None,
                 app_dir_name=None, timeout=120, log=None,
                 speed_limit=0):
        """speed_limit: 上传限速，单位 KB/s，0 或负数表示不限速。"""
        if not app_key or not secret_key:
            raise AuthError("缺少 app_key / secret_key")
        self.app_key = str(app_key).strip()
        self.secret_key = str(secret_key).strip()
        if app_dir_name:
            self.app_dir_name = str(app_dir_name).strip().strip("/")
        self.token_file = token_file or os.path.join(os.getcwd(), ".blblbdy_token.json")
        self.timeout = int(timeout)
        self.speed_limit = max(0, int(speed_limit or 0))  # KB/s
        self._log = log or (lambda *a, **k: None)
        self._session = None
        self._token = None
        self._token_loaded = False
        self._rate_start = 0.0     # 限速窗口起始时间
        self._rate_bytes = 0       # 限速窗口内已传字节数

    # ------------------------------------------------------------------ 基础

    @property
    def app_root(self):
        """本应用在网盘里的根目录，如 /apps/blblbdy。"""
        return APP_DIR_ROOT + "/" + self.app_dir_name

    @property
    def session(self):
        """复用一个 Session：省 TLS 握手，且统一 UA / 编码头。"""
        if self._session is None:
            import requests
            s = requests.Session()
            # Accept-Encoding: identity 是硬性要求，见模块开头"踩过的坑"
            s.headers.update({
                "User-Agent": "pan.baidu.com",
                "Accept-Encoding": "identity",
            })
            self._session = s
        return self._session

    def _request(self, method, url, *, params=None, data=None,
                 files=None, timeout=None, _retry=2):
        """统一请求出口：合并公共参数、注入 token、识别鉴权失效。"""
        p = dict(params or {})
        p.setdefault("openapi", OPENAPI_MARK)
        # OAuth 端点不能注入旧 access_token；异常日志里也不允许带出密钥。
        if (self._token and "access_token" not in p
                and p.get("method") != "uinfo"
                and not str(url or "").startswith(OAUTH_HOST)):
            p["access_token"] = self._token

        def _do():
            return self.session.request(
                method, url, params=p, data=data, files=files,
                timeout=timeout or self.timeout)

        try:
            return retry(_do, times=_retry, delay=0.8, catch=(Exception,))
        except Exception as e:
            raise UploadError(_safe_error(e)) from None

    @staticmethod
    def _json(resp, what=""):
        """解析 JSON 并把网络层错误转成可读结论。"""
        if getattr(resp, "status_code", 0) == 401:
            raise AuthError(f"{what} 返回 HTTP 401，授权已失效，请重新授权")
        try:
            return resp.json()
        except Exception:
            head = (resp.text or "")[:160].replace("\n", " ")
            raise UploadError(f"{what} 返回非 JSON（HTTP {resp.status_code}）：{head}")

    # ------------------------------------------------------------------ 授权

    def _load_token(self):
        if self._token_loaded:
            return self._token
        self._token_loaded = True
        try:
            with open(self.token_file, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("access_token"):
                self._token = d["access_token"]
                self._token_meta = d
        except Exception:
            self._token = None
        return self._token

    def _save_token(self, d):
        self._token = d.get("access_token")
        self._token_meta = d
        try:
            os.makedirs(os.path.dirname(self.token_file) or ".", exist_ok=True)
            fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
        except OSError as e:
            self._log("warn", f"token 保存失败：{e}")

    @property
    def authorized(self):
        return bool(self._load_token())

    def device_code(self, scope="basic,netdisk"):
        """申请设备码。返回 {user_code, device_code, verification_url, expires_in}。

        设备码模式不需要注册回调地址，用户在手机/网页输入 user_code 即可完成
        授权，最适合无固定域名的私有部署。
        """
        r = self._request("GET", OAUTH_HOST + "/oauth/2.0/device/code", params={
            "client_id": self.app_key,
            "client_secret": self.secret_key,
            "response_type": "device_code",
            "scope": scope,
        })
        j = self._json(r, "device/code")
        if "device_code" not in j:
            raise AuthError(f"获取设备码失败：{j.get('error_description') or j}")
        return j

    def poll_token(self, device_code, interval=5, timeout=300):
        """用 device_code 轮询换 access_token。授权后通常 1–2 次轮询就拿到。"""
        deadline = time.time() + timeout
        wait = max(2, int(interval))
        last = None
        while time.time() < deadline:
            r = self._request("GET", OAUTH_HOST + "/oauth/2.0/token", params={
                "grant_type": "device_token",
                "code": device_code,
                "client_id": self.app_key,
                "client_secret": self.secret_key,
            })
            j = self._json(r, "device_token")
            if j.get("access_token"):
                j["obtained_at"] = int(time.time())
                self._save_token(j)
                return j
            last = j.get("error_description") or j.get("error") or str(j)
            # authorization_pending 是正常等待态，继续轮询
            if "pending" not in str(last).lower() and "slow_down" not in str(last).lower():
                # 其它错误（如过期/拒绝）直接结束
                if "expired" in str(last).lower() or "denied" in str(last).lower():
                    raise AuthError(f"授权失败：{last}")
            time.sleep(wait)
        raise AuthError(f"等待授权超时（{timeout}s），最后状态：{last}")

    def authorize_code(self, code):
        """授权码模式：用用户粘贴的 code 直接换 token。

        使用应用自己的密钥直接向百度官方 token 端点兑换，不依赖任何第三方中转。
        """
        code = (code or "").strip()
        if len(code) < 16:
            raise AuthError("授权码看起来不完整，请重新复制")
        r = self._request("GET", OAUTH_HOST + "/oauth/2.0/token", params={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.app_key,
            "client_secret": self.secret_key,
            "redirect_uri": "oob",
        })
        j = self._json(r, "authorization_code")
        if not j.get("access_token"):
            raise AuthError(f"授权失败：{j.get('error_description') or j.get('error') or j}")
        j["obtained_at"] = int(time.time())
        self._save_token(j)
        return j

    def authorize_url(self, scope="basic,netdisk"):
        """生成授权页地址（用户点开 → 授权 → 复制页面给的 code）。"""
        from urllib.parse import urlencode
        return (OAUTH_HOST + "/oauth/2.0/authorize?" + urlencode({
            "client_id": self.app_key,
            "response_type": "code",
            "redirect_uri": "oob",
            "scope": scope,
        }))

    def refresh_token(self):
        """用 refresh_token 续期，避免 access_token 30 天到期后同步中断。"""
        meta = getattr(self, "_token_meta", None) or {}
        rt = meta.get("refresh_token")
        if not rt:
            raise AuthError("没有 refresh_token，需重新走设备码授权")
        r = self._request("GET", OAUTH_HOST + "/oauth/2.0/token", params={
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": self.app_key,
            "client_secret": self.secret_key,
        })
        j = self._json(r, "refresh_token")
        if not j.get("access_token"):
            raise AuthError(f"续期失败：{j.get('error_description') or j}")
        j["obtained_at"] = int(time.time())
        if not j.get("refresh_token"):
            j["refresh_token"] = rt
        self._save_token(j)
        return j

    def ensure_token(self):
        """确保有一个可用的 access_token（不联网校验，只看本地有无）。"""
        t = self._load_token()
        if not t:
            raise AuthError("尚未授权：请先调用 device_code() + poll_token()")
        return t

    def uinfo(self):
        """取网盘账号信息，同时顺势验证 token 是否真的可用。"""
        self.ensure_token()
        r = self._request("GET", XPAN_NAS, params={
            "method": "uinfo", "access_token": self._token})
        j = self._json(r, "uinfo")
        if j.get("errno") == 0:
            return j
        if j.get("errno") in ERRNO_NEED_AUTH or j.get("error_code") in ERRNO_NEED_AUTH:
            # 尝试自动续期一次
            try:
                self.refresh_token()
                r = self._request("GET", XPAN_NAS, params={
                    "method": "uinfo", "access_token": self._token})
                j = self._json(r, "uinfo")
                if j.get("errno") == 0:
                    return j
            except AuthError:
                pass
        raise AuthError(f"账号授权已失效，请重新授权：{j}")

    def quota(self):
        self.ensure_token()
        r = self._request("GET", PAN_HOST + "/api/quota", params={
            "access_token": self._token, "checkexpire": 1, "checkfree": 1})
        return self._json(r, "quota")

    # -------------------------------------------------------------- 目录与列表

    def list(self, path, limit=1000, start=0):
        """列目录（一页），返回百度原始 item 列表（含 isdir/size/server_filename）。"""
        self.ensure_token()
        params = {"method": "list", "access_token": self._token,
                  "dir": path, "limit": str(limit)}
        if start:
            params["start"] = str(int(start))
        r = self._request("GET", XPAN_FILE, params=params)
        j = self._json(r, "list")
        if _auth_errno(j):
            self.refresh_token()
            params["access_token"] = self._token
            r = self._request("GET", XPAN_FILE, params=params)
            j = self._json(r, "list")
        if _auth_errno(j):
            raise AuthError("列目录授权已失效，请重新授权（errno=%s）" % j.get("errno"))
        if j.get("errno") not in (0, None):
            raise UploadError(f"列目录 {path} 失败：errno={j.get('errno')}")
        return j.get("list") or []

    def list_all(self, path, limit=1000, max_items=20000):
        """自动翻页列目录，避免单目录超过 1000 项漏文件。"""
        out = []
        start = 0
        prev_sig = None
        while len(out) < max_items:
            page = self.list(path, limit=limit, start=start)
            if not isinstance(page, list) or not page:
                break
            sig = (page[0].get("fs_id"), page[0].get("server_filename"))
            if sig == prev_sig:
                break
            prev_sig = sig
            out.extend(page)
            if len(page) < limit:
                break
            start += len(page)
        return out

    def download_bytes(self, remote_path, max_bytes=20 * 1024 * 1024):
        """下载应用目录内的文件到内存（带大小上限），用于恢复云端备份。"""
        remote_path = str(remote_path or "").strip()
        if not remote_path:
            raise UploadError("下载路径为空")
        if not remote_path.startswith("/"):
            remote_path = self.app_root + "/" + remote_path.lstrip("/")
        parent = os.path.dirname(remote_path.rstrip("/")) or "/"
        name = os.path.basename(remote_path.rstrip("/"))
        items = self.list(parent, limit=1000)
        ent = next((e for e in items if e.get("server_filename") == name), None)
        if not ent:
            raise UploadError("网盘文件不存在：" + remote_path)
        if ent.get("isdir"):
            raise UploadError("目标不是文件：" + remote_path)
        try:
            if int(ent.get("size") or 0) > max_bytes:
                raise UploadError("网盘文件超过大小上限")
        except (TypeError, ValueError):
            pass
        fs_id = ent.get("fs_id")
        if fs_id is None:
            raise UploadError("网盘文件缺少 fs_id")
        self.ensure_token()

        def _metas():
            r = self._request("GET", XPAN_MULTI, params={
                "method": "filemetas", "access_token": self._token,
                "fsids": json.dumps([int(fs_id)]), "dlink": "1"})
            j = self._json(r, "filemetas")
            if _auth_errno(j):
                self.refresh_token()
                return None
            if j.get("errno") not in (0, None):
                raise UploadError("获取下载地址失败：errno=%s" % j.get("errno"))
            return j

        j = _metas()
        if j is None:
            j = _metas()
            if j is None:
                raise AuthError("刷新授权后仍无法获取下载地址")
        info = (j.get("list") or [None])[0] or {}
        dlink = info.get("dlink") or ""
        if not dlink:
            raise UploadError("百度未返回 dlink")
        # 下载链接需要拼接 access_token，否则 d.pcs.baidu.com 返回 31045 user not exists
        _sep = "&" if "?" in dlink else "?"
        dlink = dlink + _sep + "access_token=" + urllib.parse.quote(str(self._token or ""))
        resp = self.session.get(dlink, timeout=self.timeout, stream=True)
        if resp.status_code != 200:
            try:
                resp.close()
            except Exception:
                pass
            raise UploadError("下载失败：HTTP %s" % resp.status_code)
        chunks = []
        total = 0
        try:
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise UploadError("网盘文件超过大小上限")
                chunks.append(chunk)
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return b"".join(chunks)

    def exists(self, path):
        """目标路径是否存在（目录或文件）；列目录失败直接抛出，不能误判为不存在。"""
        parent = os.path.dirname(path.rstrip("/")) or "/"
        name = os.path.basename(path.rstrip("/"))
        items = self.list_all(parent)
        return any(e.get("server_filename") == name for e in items)

    def walk(self, path, max_depth=16):
        """递归列出 path 下所有条目，返回 [(完整路径, 是否目录, 大小)]。"""
        out = []
        stack = [(path, 0)]
        while stack:
            cur, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                items = self.list(cur)
            except UploadError:
                continue
            for e in items:
                p = e.get("path") or (cur + "/" + e.get("server_filename", ""))
                isdir = e.get("isdir") == 1
                out.append((p, isdir, e.get("size", 0)))
                if isdir:
                    stack.append((p, depth + 1))
        return out

    def mkdir(self, path, _created=None):
        """递归创建目录，返回是否全部就绪。

        关键：百度对已存在的目录不会报错，而是自动改名加时间戳
        （20261212_014823）。批量同步时若不做存在性检查，会堆出成百个垃圾
        目录。所以这里每级都先 list 父目录确认，不存在才 create。
        """
        self.ensure_token()
        parts = [p for p in path.split("/") if p]
        cur = ""
        for name in parts:
            cur = (cur + "/" + name) if cur else "/" + name
            if _created is not None and cur in _created:
                continue
            if self.exists(cur):
                if _created is not None:
                    _created.add(cur)
                continue
            r = self._request("POST", XPAN_FILE, params={
                "method": "create", "access_token": self._token},
                data={"path": cur, "isdir": "1", "size": "0", "block_list": "[]"},
                _retry=1)  # 建目录非幂等：失败后先 list 确认，不能盲目重试 create
            j = self._json(r, "mkdir")
            if _auth_errno(j):
                raise AuthError("建目录授权已失效，请重新授权（errno=%s）" % j.get("errno"))
            if j.get("errno") not in (0, None):
                # 建目录失败不致命：可能是并发已建，再查一次
                if not self.exists(cur):
                    raise UploadError(
                        f"建目录 {cur} 失败：errno={j.get('errno')} {j.get('errmsg','')}")
            if _created is not None:
                _created.add(cur)
        return True

    # ------------------------------------------------------------------ 上传

    def _precreate(self, remote_path, size, blocks):
        r = self._request("POST", XPAN_FILE, params={
            "method": "precreate", "access_token": self._token},
            data={"path": remote_path, "size": str(size), "isdir": "0",
                  "autoinit": "1", "block_list": json.dumps(blocks)})
        j = self._json(r, "precreate")
        if _auth_errno(j):
            raise AuthError("上传授权已失效，请重新授权（errno=%s）" % j.get("errno"))
        if j.get("errno") not in (0, None):
            raise UploadError(
                f"precreate 失败：errno={j.get('errno')} {j.get('errmsg','')}")
        return j

    def _throttle(self, nbytes):
        """上传限速：按 speed_limit(KB/s) 控制实际吞吐。

        采用滑动字节桶：记录窗口起点与累计字节，每次传完 nbytes 后，
        若平均速率超过限制，则 sleep 补足到目标速率。仅在上传数据路径生效，
        不影响 list/move/delete 等控制面请求。
        """
        if self.speed_limit <= 0 or nbytes <= 0:
            return
        import time as _t
        now = _t.time()
        if now - self._rate_start >= 1.0:
            # 新窗口：从当前时刻重新起算
            self._rate_start = now
            self._rate_bytes = 0
        self._rate_bytes += nbytes
        # 目标速率：speed_limit KB/s = speed_limit*1024 bytes/s
        target_bps = self.speed_limit * 1024
        # 已用时间（自窗口起点）
        elapsed = now - self._rate_start
        # 按目标速率，传输这些字节应该花的时间
        expected = self._rate_bytes / target_bps
        if expected > elapsed:
            _t.sleep(expected - elapsed)

    def _upload_slice(self, remote_path, uploadid, seq, chunk):
        """上传一片。两个域名互为备份，任一可用即成功。"""
        last = None
        for host in SLICE_HOSTS:
            try:
                r = self._request("POST", host, params={
                    "method": "upload", "access_token": self._token,
                    "type": "tmpfile", "path": remote_path,
                    "uploadid": uploadid, "partseq": str(seq)},
                    files={"file": ("blob", chunk, "application/octet-stream")},
                    timeout=max(self.timeout, 180), _retry=1)
                j = self._json(r, f"分片{seq}")
                if j.get("md5"):
                    return j["md5"]
                last = j
            except Exception as e:
                last = e
        raise UploadError(f"分片 {seq} 上传失败：{last}")

    @staticmethod
    def _resume_save(resume_path, rpath, size, blocks, uploadid, uploaded, slice_sz):
        if not resume_path:
            return
        try:
            d = os.path.dirname(resume_path)
            if d:
                os.makedirs(d, exist_ok=True)
            tmp = resume_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"rpath": rpath, "size": int(size), "blocks": blocks,
                           "slice_sz": int(slice_sz),
                           "uploadid": uploadid, "uploaded": sorted(uploaded)}, f)
            os.replace(tmp, resume_path)
        except Exception:
            pass

    @staticmethod
    def _resume_clear(resume_path):
        if not resume_path:
            return
        try:
            os.remove(resume_path)
        except OSError:
            pass

    def upload(self, local_path, remote_path, slice_size=DEFAULT_SLICE,
               timeout=None, on_progress=None, resume_path=None, _skip_resume=False):
        """上传单个文件（自动分片，支持任意大小）。

        remote_path: 相对应用根目录的路径，如 "bilibili/abc.mp4"
                     也接受以 / 开头的绝对路径（会原样使用，便于迁移）。
        resume_path: 可选续传状态文件路径；同一文件/分片在重启或失败后可跳过已传分片。
        返回 True；失败抛 UploadError。
        """
        self.ensure_token()
        if not os.path.isfile(local_path):
            raise UploadError(f"本地文件不存在：{local_path}")

        size = os.path.getsize(local_path)
        # relative 走应用根目录；absolute 直接用（filemanager/meta 只允许
        # 本应用目录，但 upload 对历史应用目录仍可写，便于迁移）
        rpath = remote_path if remote_path.startswith("/") \
            else (self.app_root + "/" + remote_path.lstrip("/"))

        parent = os.path.dirname(rpath)
        if parent:
            self.mkdir(parent)

        slice_sz = max(256 * 1024, int(slice_size))
        total = max(1, (size + slice_sz - 1) // slice_sz)

        # 流式计算每片 MD5，precreate 需要完整 block_list。
        # 旧实现 f.read() 把整个文件读进内存：几百 MB 的视频会直接吃掉同等内存，
        # 在 1.7GB 内存的小机器上触发 swap/卡顿甚至 OOM，也让上传迟迟不动。
        # 这里每次只读一片（默认 4MB）。同样地，算 MD5 时每 8 片 sleep(0)
        # 让出 GIL，避免大文件哈希把下载/HTTP 轮询全部卡住。
        blocks = []
        with open(local_path, "rb") as f:
            for i in range(total):
                chunk = f.read(slice_sz)
                if not chunk:
                    break
                blocks.append(hashlib.md5(chunk).hexdigest())
                if (i & 7) == 7:      # 每 8 片让出一次
                    time.sleep(0)
        if len(blocks) != total:
            raise UploadError(
                f"文件在上传前发生变化（预期 {total} 片，实际读到 {len(blocks)} 片）：{os.path.basename(local_path)}")

        resumed = False
        uploadid = None
        need = None
        uploaded = set()
        if resume_path and not _skip_resume:
            try:
                with open(resume_path, "r", encoding="utf-8") as f:
                    st = json.load(f)
                if (isinstance(st, dict) and st.get("rpath") == rpath
                        and int(st.get("size") or -1) == size
                        and int(st.get("slice_sz") or 0) == slice_sz
                        and st.get("blocks") == blocks
                        and st.get("uploadid")):
                    uploadid = str(st.get("uploadid"))
                    uploaded = {int(i) for i in (st.get("uploaded") or [])
                                if isinstance(i, int) and 0 <= i < total}
                    need = [i for i in range(total) if i not in uploaded]
                    resumed = True
                    self._log("info", f"续传上传 {os.path.basename(local_path)}（已传 {len(uploaded)}/{total} 片）")
            except Exception:
                resumed = False
        try:
            if not resumed:
                j = self._precreate(rpath, size, blocks)
                # return_type=2 且无 block_list = 云端已存在相同内容，秒传
                if j.get("return_type") == 2 and not j.get("block_list"):
                    self._log("info", f"秒传完成 {os.path.basename(local_path)}")
                    self._resume_clear(resume_path)
                    return True
                uploadid = j.get("uploadid")
                if not uploadid:
                    raise UploadError("precreate 未返回 uploadid")
                need = j.get("block_list")
                if not isinstance(need, list):
                    need = list(range(total))
                need = [int(i) for i in need if 0 <= int(i) < total]
                uploaded = set(range(total)) - set(need)
                self._resume_save(resume_path, rpath, size, blocks, uploadid, uploaded, slice_sz)

            # 分片按需从磁盘读取（最多同时一片），上传完即释放；不在内存保留整个文件。
            with open(local_path, "rb") as f:
                for n, i in enumerate(need):
                    f.seek(i * slice_sz)
                    chunk = f.read(slice_sz)
                    if not chunk:
                        raise UploadError(f"读取第 {i} 片失败：文件可能已变化或被删除")
                    self._upload_slice(rpath, uploadid, i, chunk)
                    uploaded.add(i)
                    self._resume_save(resume_path, rpath, size, blocks, uploadid, uploaded, slice_sz)
                    self._throttle(len(chunk))   # 按限速控制实际上传吞吐
                    if on_progress:
                        try:
                            on_progress(n + 1, len(need),
                                        os.path.basename(local_path))
                        except Exception:
                            pass

            r3 = self._request("POST", XPAN_FILE, params={
                "method": "create", "access_token": self._token},
                data={"path": rpath, "size": str(size), "isdir": "0",
                      "uploadid": uploadid, "block_list": json.dumps(blocks),
                      "rtype": "3"},  # rtype=3：覆盖同名文件
                timeout=timeout or max(self.timeout, 300))
            j3 = self._json(r3, "create")
            if _auth_errno(j3):
                raise AuthError("上传授权已失效，请重新授权（errno=%s）" % j3.get("errno"))
            if j3.get("errno") not in (0, None):
                raise UploadError(
                    f"create 失败：errno={j3.get('errno')} {j3.get('errmsg','')}")
            self._resume_clear(resume_path)
            return True
        except Exception:
            if resumed:
                # 续传 uploadid 可能过期/失效：清掉状态，从 precreate 重新上传一次
                self._resume_clear(resume_path)
                self._log("warn", f"续传状态失效，重新上传 {os.path.basename(local_path)}")
                return self.upload(local_path, remote_path, slice_size=slice_size,
                                   timeout=timeout, on_progress=on_progress,
                                   resume_path=resume_path, _skip_resume=True)
            raise

    # -------------------------------------------------------------- 文件管理

    def _filemanager(self, opera, items, ondup=None):
        """filemanager 统一出口。

        items 必须是对象数组：[{"path":..., "dest":..., "newname":...}]
        只传字符串数组会得到 errno=2（详见模块开头）。
        """
        self.ensure_token()
        data = {"async": "0", "filelist": json.dumps(items)}
        if ondup:
            data["ondup"] = ondup
        r = self._request("POST", XPAN_FILE, params={
            "method": "filemanager", "access_token": self._token,
            "opera": opera}, data=data, timeout=max(self.timeout, 120))
        j = self._json(r, "filemanager/" + opera)
        if j.get("errno") not in (0, None):
            raise UploadError(f"{opera} 失败：errno={j.get('errno')}")
        return j.get("info") or []

    def move(self, src, dest_dir, newname=None, ondup="fail"):
        """把 src 移到 dest_dir 下（可改名）。"""
        name = newname or os.path.basename(src.rstrip("/"))
        return self._filemanager("move", [{
            "path": src, "dest": dest_dir, "newname": name}], ondup=ondup)

    def copy(self, src, dest_dir, newname=None, ondup="fail"):
        name = newname or os.path.basename(src.rstrip("/"))
        return self._filemanager("copy", [{
            "path": src, "dest": dest_dir, "newname": name}], ondup=ondup)

    def rename(self, path, newname):
        return self._filemanager("rename", [{
            "path": path, "newname": newname}])

    def delete(self, paths):
        """删除文件或目录（目录递归删）。"""
        if isinstance(paths, str):
            paths = [paths]
        return self._filemanager("delete", list(paths))

    # ------------------------------------------------------------------ 诊断

    def diagnostics(self):
        """一次跑完常见能力自检，用于排查"看起来没权限/参数不对"的问题。"""
        out = []
        def step(name, fn):
            try:
                fn()
                out.append((name, True, ""))
            except Exception as e:
                out.append((name, False, str(e)[:200]))
        step("取账号信息", lambda: self.uinfo())
        step("列应用根目录", lambda: self.list(self.app_root))
        step("建临时目录", lambda: self.mkdir(self.app_root + "/__diag__"))
        step("移动临时目录", lambda: self.move(
            self.app_root + "/__diag__", self.app_root,
            newname="__diag_moved__"))
        step("删除临时目录", lambda: self.delete(
            self.app_root + "/__diag_moved__"))
        return out
