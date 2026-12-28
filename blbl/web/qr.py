# -*- coding: utf-8 -*-
"""qr.py - 扫码登录（二维码） 的 HTTP 接口 mixin。

方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（与 server.py 共享同一批对象）。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace
from ..core.util import parse_bili_cookie
from ..auto import autodl as _autodl

_NAMES = ('BilibiliAPI', 'BytesIO', 'QR_TTL', '_QR_AVAILABLE', '_bump_config_version', '_get_qr_state', '_log_internal_error', '_qr_lock', 'base64', 'bilibili', 'db', 'load_config', 'qrcode', 'time')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class QrMixin:
    """扫码登录（二维码） 的 HTTP 接口（混入 Handler）。"""

    def _api_qr_generate(self, _payload=None):
        """生成登录二维码：返回 base64 PNG 图片 + 票据 key。
        若 qrcode 库缺失，返回 qr_unavailable 提示后端缺少依赖。
        """
        if not _QR_AVAILABLE:
            self._json({"qr_unavailable": True,
                        "error": "后端未安装 qrcode 库，无法生成登录二维码"})
            return
        try:
            api = BilibiliAPI()
            gen = api.qr_generate()
            qr = qrcode.QRCode(box_size=8, border=2,
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(gen["url"])
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = BytesIO()
            img.save(buf, format="PNG")
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            st = _get_qr_state()
            with _qr_lock:
                st["qrcode_key"] = gen["qrcode_key"]
                st["image"] = b64
                st["expires_at"] = time.time() + QR_TTL
                st["last_status"] = "scanning"
                st["last_message"] = "等待扫码"
            self._json({"ok": True, "qrcode_key": gen["qrcode_key"],
                        "image": b64, "expires_in": QR_TTL})
        except Exception as e:
            _log_internal_error("POST", "/api/qr/generate", e)
            self._json({"ok": False, "error": "生成二维码失败，详情见服务端日志"})
    def _api_qr_poll(self, data):
        """轮询扫码状态。前端传入 qrcode_key（或直接用服务端缓存的）。
        成功时把完整 Cookie 中的 SESSDATA 与 bili_jct 同步进配置，并回传登录信息。
        """
        st = _get_qr_state()
        key = (data or {}).get("qrcode_key") or st.get("qrcode_key")
        if not key:
            self._json({"ok": False, "error": "请先生成二维码"})
            return
        # 只接受服务端本轮生成的 key，且二维码未过期（P1）
        with _qr_lock:
            expected = st.get("qrcode_key") or ""
            expires = float(st.get("expires_at") or 0)
        # 必须存在本轮生成的 key 且完全一致；旧逻辑 expected 为空时直接放行任意 key。
        if not expected or key != expected:
            self._json({"ok": False, "error": "二维码已失效，请重新生成"})
            return
        if expires and time.time() > expires:
            self._json({"ok": False, "error": "二维码已过期，请重新生成"})
            return
        try:
            api = BilibiliAPI()
            res = api.qr_poll(key)
        except Exception as e:
            _log_internal_error("POST", "/api/qr/poll", e)
            self._json({"ok": False, "error": "轮询失败，详情见服务端日志"})
            return

        with _qr_lock:
            st["last_status"] = res["status"]
            st["last_message"] = res.get("message", "")

        if res["status"] == "success" and res.get("cookie"):
            cookie = res["cookie"]
            # 从完整 Cookie 中解析 SESSDATA 与 bili_jct（写操作 csrf 用），一起写入配置
            sess, jct = parse_bili_cookie(cookie)
            if not sess:
                # 理论上不会走到这里（qr_poll 已校验 cookie 含 SESSDATA）
                self._json({"ok": False, "error": "登录成功但未取到 SESSDATA，登录态无效"})
                return
            # sessdata / bili_jct 只存值本身（不含 "NAME=" 前缀），不返回前端。
            # 读-改-写放进同一把配置锁（P1），避免与设置保存互相覆盖。
            ok, _cfg = db.update_config(lambda cfg: dict(cfg, sessdata=sess, bili_jct=jct))
            if not ok:
                self._json({"ok": True, "status": "failed",
                            "message": "登录成功，但保存登录态失败，请检查数据库后重试"}, 500)
                return
            _bump_config_version()
            # 重新扫码成功后，自动恢复因登录失效而暂停的自动监控
            try:
                _autodl._auto_resume()
            except Exception:
                pass
            bilibili.VERIFY_SSL = not load_config().get("insecure_tls", False)
            # 用新 cookie 取登录信息，回传前端
            info = BilibiliAPI(cookie).get_self_info() if cookie else {"login": False}
            # 只回传登录结果：明文登录态已写入配置存储，前端不需要也不该持有。
            self._json({"ok": True, "status": "success", "has_sessdata": bool(sess),
                        "self": info})
            return

        # 未成功：回传当前状态（含失效/待确认/未扫码）
        self._json({"ok": True, "status": res["status"],
                    "message": res.get("message", ""),
                    "code": res.get("code")})
    def _api_qr_status(self, _payload=None):
        """查询当前二维码的剩余有效期与最近状态（供前端刷新倒计时/过期判定）。"""
        st = _get_qr_state()
        with _qr_lock:
            expires = st.get("expires_at", 0)
            remain = max(0, int(expires - time.time()))
            self._json({
                "ok": True,
                "has_qr": bool(st.get("qrcode_key")),
                "expires_in": remain,
                "status": st.get("last_status"),
            })
