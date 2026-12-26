# -*- coding: utf-8 -*-
"""login.py - BilibiliAPI 的「登录态检查 / 账号信息 / 扫码登录（二维码）」mixin。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import re

from .runtime import RUNTIME


class LoginMixin:
    """登录态检查 / 账号信息 / 扫码登录（二维码）。"""

    def check_login(self):
        """检查当前 SESSDATA 是否有效（调用 nav 接口）。

        返回 dict: {"login": bool, "uname": str, "code": int, "msg": str, "reason": str}
        reason 取值（供前端精确区分提示，避免把网络/风控错误误报成"已过期"）：
          - "ok"      : 已登录
          - "empty"   : 根本没设置 SESSDATA
          - "expired" : 真的登录态失效（cookie 存在但 nav 返回未登录 / isLogin=false）
          - "blocked" : 风控/网络受限（-352/-412/-509 等），并非 cookie 本身过期
          - "error"   : 请求异常（超时/TLS/解析失败等），无法判定
        """
        if not self.sessdata:
            return {"login": False, "uname": "", "code": -101, "msg": "未设置 SESSDATA", "reason": "empty"}
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/nav",
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
            code = data.get("code")
            # 风控/网络受限类错误码：这些不是 cookie 过期，不应提示"已过期"
            risk_codes = {-352, -412, -509, -799}
            if code == 0 and data.get("data"):
                d = data["data"]
                if bool(d.get("isLogin")):
                    return {
                        "login": True,
                        "uname": d.get("uname", ""),
                        "code": 0,
                        "msg": d.get("uname", ""),
                        "reason": "ok",
                    }
                # cookie 存在但 isLogin=false —— 真正失效（过期/被踢）
                return {
                    "login": False,
                    "uname": "",
                    "code": -101,
                    "msg": "登录态已失效",
                    "reason": "expired",
                }
            if code in risk_codes:
                return {
                    "login": False,
                    "uname": "",
                    "code": code,
                    "msg": data.get("message", "风控拦截，暂时无法验证"),
                    "reason": "blocked",
                }
            # 其它非 0 码（如 -101 未登录、-400 请求错误等）一律视为登录态失效
            return {
                "login": False,
                "uname": "",
                "code": code if code is not None else -1,
                "msg": data.get("message", "登录态校验失败"),
                "reason": "expired" if code == -101 else "blocked",
            }
        except Exception as e:
            return {"login": False, "uname": "", "code": -1, "msg": str(e), "reason": "error"}

    def get_self_info(self):
        """获取当前登录用户的完整信息（nav 接口）。
        返回 dict: {login, uid, name, face, level}
        未登录或请求失败时 login=False。
        """
        if not self.sessdata:
            return {"login": False, "uid": 0, "name": "", "face": "", "level": 0}
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/nav",
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
            if data.get("code") == 0 and data.get("data"):
                d = data["data"]
                return {
                    "login": bool(d.get("isLogin")),
                    "uid": d.get("mid", 0),
                    "name": d.get("uname", ""),
                    "face": (d.get("face", "") or "").replace("http://", "https://"),
                    "level": (d.get("level_info") or {}).get("current_level", 0),
                }
        except Exception:
            pass
        return {"login": False, "uid": 0, "name": "", "face": "", "level": 0}

    def qr_generate(self):
        """生成 B站 二维码登录票据。

        调用 passport 的 qrcode/generate 接口拿到：
          - qrcode_key：32位密钥（轮询时用，180秒超时）
          - url：二维码内容（需编码成图片给用户扫）
        返回 dict: {qrcode_key, url}
        失败抛出 Exception（含友好原因）。
        """
        try:
            resp = self.session.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                timeout=10, verify=RUNTIME.verify_ssl,
            )
            data = resp.json()
        except Exception as e:
            raise Exception(f"获取登录二维码失败（网络错误）: {e}")
        if data.get("code") != 0:
            raise Exception(f"获取登录二维码失败: {data.get('message', '未知错误')}")
        d = data.get("data") or {}
        key = d.get("qrcode_key")
        url = d.get("url")
        if not key or not url:
            raise Exception("获取登录二维码失败：返回数据缺少 qrcode_key / url")
        return {"qrcode_key": key, "url": url}

    def qr_poll(self, qrcode_key):
        """轮询扫码状态。

        code 含义：
          0    成功（data.url 里含登录态 cookie，从响应头 set-cookie 提取完整 cookie 串）
          86038 二维码已失效（需重新生成）
          86090 已扫码，待确认
          86101 未扫码
        返回 dict:
          {code(int), status(str: 'scanning'|'confirming'|'expired'|'success'|'unknown'),
           message(str), cookie(str|None)}
        cookie 仅在成功时返回完整 cookie 串（SESSDATA;bili_jct;DedeUserID...）。
        """
        try:
            resp = self.session.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                params={"qrcode_key": qrcode_key},
                timeout=10, verify=RUNTIME.verify_ssl,
            )
            data = resp.json()
        except Exception as e:
            raise Exception(f"轮询扫码状态失败（网络错误）: {e}")
        code = data.get("code")
        msg = data.get("message", "")
        # 从响应头 set-cookie 提取完整 cookie 串（仅成功时服务端会下发）
        cookie = None
        if code == 0:
            cookie = _extract_cookie_from_headers(resp.headers)
            # data.url 的查询串里也带 SESSDATA / bili_jct / DedeUserID（响应头可能缺字段），
            # 两个来源合并，确保 bili_jct 不丢。
            url_cookie = _extract_cookie_from_url((data.get("data") or {}).get("url"))
            cookie = _merge_cookie_strings(cookie, url_cookie)
            # 关键收紧：B站 在部分情况下（如已登录态复用、仅下发 buvid 指纹）
            # 即便未真正扫码确认也会返回 code=0，但 cookie 里没有 SESSDATA。
            # 必须以“拿到 SESSDATA 登录态”作为成功判据，否则视为未扫码继续轮询。
            if not cookie or "SESSDATA=" not in cookie:
                code = 86101  # 回退为“未扫码”，继续轮询
                cookie = None
        # 状态码 → 友好分类（与官方定义一致）
        if code == 0:
            status = "success"
        elif code == 86090:
            status = "confirming"
        elif code == 86038:
            status = "expired"
        elif code == 86101:
            status = "scanning"
        else:
            status = "unknown"
        return {"code": code, "status": status, "message": msg, "cookie": cookie}


def _extract_cookie_from_headers(headers):
    """从响应头的 set-cookie 列表里拼出完整 cookie 字符串。

    解析规则：每条 set-cookie 形如 `NAME=VALUE; Expires=...; Path=/; ...`。
    取「第一个分号 ; 之前」的 NAME=VALUE 作为真实 cookie（Expires 里的
    逗号/ GMT 日期不会被误当成 cookie 名），并丢弃 HttpOnly/Secure/SameSite/
    Path/Domain/Max-Age/Expires 等属性。
    注意：不能用 http.cookies.SimpleCookie——它对含 % * 等特殊字符的
    SESSDATA 值会校验失败整条丢弃。故采用宽松的首段解析。
    优先保留 SESSDATA / bili_jct / DedeUserID 等关键登录态字段。
    """
    try:
        raw = None
        # curl_cffi 的 Headers 用 get_list；requests/urllib3 用 get_all
        if hasattr(headers, "get_list"):
            try:
                raw = headers.get_list("set-cookie")
            except Exception:
                raw = None
        if not raw and hasattr(headers, "get_all"):
            try:
                raw = headers.get_all("set-cookie")
            except Exception:
                raw = None
        if not raw:
            # http.client / 兼容：headers 可能是 dict-like，逐行取 set-cookie
            single = headers.get("set-cookie") if hasattr(headers, "get") else None
            if single:
                # 某些实现会把多条 Set-Cookie 用 ", " 合并成一行；按「逗号 + 下一个 cookie 名=」拆开
                raw = re.split(r",\s*(?=[A-Za-z0-9_-]+=)", str(single))
            else:
                raw = []
        cookies = {}
        skip = {"httponly", "secure", "samesite", "path", "domain", "max-age", "expires"}
        for item in raw:
            # 按分号切分属性，第一个片段即 NAME=VALUE
            first = str(item).split(";", 1)[0].strip()
            if not first or "=" not in first:
                continue
            name, _, val = first.partition("=")
            name = name.strip()
            val = val.strip()
            if not name or not val:
                continue
            # 排掉纯属性键（大小写不敏感）
            if name.lower() in skip:
                continue
            cookies[name] = val
        if not cookies:
            return None
        # 关键字段排序靠前（纯美观，便于排查）
        priority = ["SESSDATA", "bili_jct", "DedeUserID", "sid"]
        def _rank(n):
            return priority.index(n) if n in priority else len(priority)
        items = sorted(cookies.items(), key=lambda kv: _rank(kv[0]))
        return "; ".join(f"{k}={v}" for k, v in items)
    except Exception:
        return None


def _extract_cookie_from_url(url):
    """从扫码成功时 data.url 的查询串里提取登录 Cookie（保留原始 URL 编码，不 unquote）。"""
    try:
        raw = str(url or "")
        if "?" not in raw:
            return None
        query = raw.split("?", 1)[1]
        keep = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")
        cookies = {}
        for part in query.split("&"):
            if "=" not in part:
                continue
            k, _, v = part.partition("=")
            k = k.strip()
            if k in keep and v and k not in cookies:
                cookies[k] = v.strip()
        if not cookies:
            return None
        return "; ".join(f"{k}={cookies[k]}" for k in keep if k in cookies)
    except Exception:
        return None


def _merge_cookie_strings(*sources):
    """合并多个 Cookie 字符串（先出现的字段优先），返回完整 Cookie 串或 None。"""
    merged = {}
    for src in sources:
        if not src:
            continue
        for part in str(src).split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, _, v = part.partition("=")
            k = k.strip()
            v = v.strip()
            if k and v and k not in merged:
                merged[k] = v
    if not merged:
        return None
    priority = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")
    return "; ".join(f"{k}={merged[k]}" for k in priority if k in merged)


__all__ = ['LoginMixin', '_extract_cookie_from_headers', '_extract_cookie_from_url', '_merge_cookie_strings']
