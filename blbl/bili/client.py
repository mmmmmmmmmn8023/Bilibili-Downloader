# -*- coding: utf-8 -*-
"""client.py - BilibiliAPI 的「http 内核：会话初始化 / cookies / WBI 签名 / _api_get」mixin（B.3）。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import urllib.parse
import uuid

from curl_cffi import requests, CurlOpt

from .constants import DEFAULT_HEADERS, MIXIN_KEY_ENC_TAB
from .runtime import RUNTIME


# WBI 签名密钥（缓存，1小时刷新一次）
_wbi_keys = None
_wbi_keys_time = 0
_wbi_lock = threading.Lock()
# 只允许一个线程去网络拉 WBI key；其余线程立刻降级返回旧值而不是排队等网络。
_wbi_fetch_lock = threading.Lock()


class ClientMixin:
    """http 内核：会话初始化 / cookies / WBI 签名 / _api_get。"""

    def __init__(self, sessdata="", proxy="", speed_limit=0):
        """
        sessdata: B站 SESSDATA cookie 值
        proxy: HTTP 代理地址，如 http://127.0.0.1:7890
        speed_limit: 下载限速（KB/s），0=不限速；限速时自动降为单线程
        """
        if sessdata:
            sessdata = urllib.parse.unquote(sessdata)
        self.sessdata = sessdata
        self.speed_limit = max(0, int(speed_limit or 0))  # KB/s
        # 用 curl_cffi 模拟 Chrome 浏览器 TLS 指纹
        self.session = requests.Session(impersonate="chrome", verify=RUNTIME.verify_ssl,
                                          curl_options={CurlOpt.HTTP_VERSION: 2})
        self.session.headers.update(DEFAULT_HEADERS)
        # 代理设置（如配置了 proxy 则生效）
        if proxy and proxy.strip():
            self.session.proxies = {"http": proxy.strip(), "https": proxy.strip()}
        if sessdata:
            self.session.cookies.set("SESSDATA", sessdata, domain=".bilibili.com")
        self._init_fingerprint_cookies()
        if sessdata:
            self._init_login_cookies()

    def _init_fingerprint_cookies(self):
        """获取 buvid3/buvid4 等浏览器指纹 cookie，绕过B站风控"""
        try:
            resp = self.session.get(
                "https://api.bilibili.com/x/frontend/finger/spi", timeout=10, verify=RUNTIME.verify_ssl
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                self.session.cookies.set("buvid3", data["data"]["b_3"], domain=".bilibili.com")
                self.session.cookies.set("buvid4", data["data"]["b_4"], domain=".bilibili.com")
        except Exception:
            pass  # 获取失败不阻塞，后续请求可能仍能工作
        # 生成其他辅助 cookie
        self.session.cookies.set("b_lsid", uuid.uuid4().hex[:24].upper(), domain=".bilibili.com")
        self.session.cookies.set("_uuid", str(uuid.uuid4()), domain=".bilibili.com")

    def _init_login_cookies(self):
        """从 nav 接口提取完整登录 Cookie（DedeUserID 等），提高API成功率"""
        try:
            resp = self.session.get(
                "https://api.bilibili.com/x/web-interface/nav", timeout=10, verify=RUNTIME.verify_ssl
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                d = data["data"]
                mid = str(d.get("mid", ""))
                if mid:
                    self.session.cookies.set("DedeUserID", mid, domain=".bilibili.com")
                    self.session.cookies.set("DedeUserID__ckMd5", d.get("mid_md5", ""), domain=".bilibili.com")
                    self.session.cookies.set("sid", mid, domain=".bilibili.com")
                # 刷新WBI密钥缓存（持锁，与 _get_wbi_keys 互斥）
                global _wbi_keys, _wbi_keys_time
                if d.get("wbi_img"):
                    wbi = d["wbi_img"]
                    img_key = wbi["img_url"].rsplit("/", 1)[1].split(".")[0]
                    sub_key = wbi["sub_url"].rsplit("/", 1)[1].split(".")[0]
                    with _wbi_lock:
                        _wbi_keys = (img_key, sub_key)
                        _wbi_keys_time = time.time()
        except Exception:
            pass  # 失败不阻塞

    def _get_wbi_keys(self):
        """从B站获取 WBI 签名密钥（缓存1小时，不用每次请求都拿）。

        网络请求绝不能放在 _wbi_lock 里：nav 接口超时是 10 秒，浏览器同时轮询
        status/history/auto-log 等 5 个接口，每个都要签名，一旦 key 过期，
        5 个请求会排队逐个去拉 key（10s × 5 = 50s），把整个服务堵成 nginx
        60s 超时。改为：
          - 快路径：锁内只读内存缓存，命中就用，不碰网络；
          - 慢路径：只让抢到 _wbi_fetch_lock 的那个线程去拉 key，
            其余线程立刻拿旧值返回（旧 key 通常仍可签名），绝不排队等网络。
        """
        global _wbi_keys, _wbi_keys_time
        with _wbi_lock:
            if _wbi_keys is not None and time.time() - _wbi_keys_time < 3600:
                return _wbi_keys
            stale = _wbi_keys          # 过期但仍可用作降级
        # 已有别的线程在拉 key：不等它，直接用旧值（首次则为空 → 降级为不签名）
        if not _wbi_fetch_lock.acquire(blocking=False):
            return stale or ("", "")
        try:
            # 双检：等锁期间可能已被其他线程刷新
            with _wbi_lock:
                if _wbi_keys is not None and time.time() - _wbi_keys_time < 3600:
                    return _wbi_keys
            now = time.time()
            try:
                resp = self.session.get(
                    "https://api.bilibili.com/x/web-interface/nav", timeout=10, verify=RUNTIME.verify_ssl
                )
                # 检查是否返回 JSON
                ct = resp.headers.get("content-type", "")
                if "json" not in ct or resp.status_code != 200:
                    raise Exception(f"Nav API 返回异常 (status={resp.status_code})")
                data = resp.json()
                wbi = data["data"]["wbi_img"]
                # img_url 形如 https://.../abc123.png，取最后一段的文件名部分
                img_key = wbi["img_url"].rsplit("/", 1)[1].split(".")[0]
                sub_key = wbi["sub_url"].rsplit("/", 1)[1].split(".")[0]
                with _wbi_lock:
                    _wbi_keys = (img_key, sub_key)
                    _wbi_keys_time = now
                return (img_key, sub_key)
            except Exception:
                # Nav API 失败：绝不写入缓存（旧值保留、时间戳不动），
                # 否则 ("", "") 会被缓存 1 小时导致所有请求静默跳过签名。
                # _sign_wbi 遇到空键会自行降级为不签名，下一次请求立即重试获取 key。
                with _wbi_lock:
                    return _wbi_keys or ("", "")
        finally:
            _wbi_fetch_lock.release()

    def _sign_wbi(self, params):
        """对请求参数做 WBI 签名（很多B站API必须签名才能用）"""
        img_key, sub_key = self._get_wbi_keys()
        if not img_key or not sub_key:
            # WBI 密钥获取失败，返回带时间戳但不签名的参数
            params = dict(params)
            params["wts"] = round(time.time())
            return params
        # 把两个 key 拼起来，用混淆表重排，取前32位
        raw = img_key + sub_key
        mixin_key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
        # 加上当前时间戳
        params = dict(params)
        params["wts"] = round(time.time())
        # 按参数名排序
        params = dict(sorted(params.items()))
        # 过滤特殊字符（B站要求）
        filtered = {}
        for k, v in params.items():
            filtered[k] = re.sub(r"[ !'()*]", "", str(v))
        # 计算 w_rid（签名值）
        query = urllib.parse.urlencode(filtered)
        w_rid = hashlib.md5((query + mixin_key).encode()).hexdigest()
        filtered["w_rid"] = w_rid
        return filtered

    @staticmethod
    def _friendly_error(data, action):
        """把B站错误码翻译成用户能看懂的提示"""
        code = data.get("code", -1)
        msg = data.get("message", "未知错误")
        hints = {
            -352: "（B站风控拦截，请设置Cookie或在浏览器中操作）",
            -403: "（权限不足，请设置Cookie后重试）",
            -412: "（请求被拦截，请稍后再试或设置Cookie）",
            -799: "（请求过于频繁，请稍后再试）",
            -101: "（账号未登录，请在右上角设置Cookie）",
        }
        hint = hints.get(code, "")
        return f"{action}失败: {msg} {hint}"

    def _api_get(self, url, params=None, extra_headers=None):
        """安全地发起 GET 请求并解析 JSON。

        失败时抛出带状态码的异常，并区分「非 JSON 响应」与「非 200 状态」：
        前者多见于风控返回 HTML 验证页，后者才是真正的 HTTP 错误。
        两者都保留 status=NNN 字样，便于 _classify_error 归类成 HTTP 4xx/5xx
        （不同状态码的可恢复性完全不同：412 风控可重试，403/452 不可重试）。
        """
        # 合并默认头和额外头（curl_cffi 不会自动合并 session headers 和传入的 headers）
        headers = dict(DEFAULT_HEADERS)
        if extra_headers:
            headers.update(extra_headers)
        resp = self.session.get(url, params=params, headers=headers, timeout=15, verify=RUNTIME.verify_ssl)
        ct = resp.headers.get("content-type", "")
        status = resp.status_code
        if status != 200:
            raise Exception(f"服务器返回异常 (status={status})，可能是请求过于频繁或该接口已受限")
        if "json" not in ct:
            # B站 风控时常用 200 + HTML 验证页返回，content-type 不是 json。
            # 单独报出来，避免被误判成「接口返回空数据」而走无意义的降级重试。
            raise Exception(
                f"响应不是 JSON (status={status}, content-type={ct or '空'})，"
                f"通常是触发了 B站 风控验证页，请稍后重试或更换网络/代理"
            )
        return resp.json()

__all__ = ['ClientMixin']
