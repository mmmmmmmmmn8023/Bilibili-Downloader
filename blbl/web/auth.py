# -*- coding: utf-8 -*-
"""auth.py - 登录 / 改密 / 令牌 的 HTTP 接口 mixin。

从 server.py 的 Handler 搬出：9 个方法。
方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（同一对象，方法体一字未改）。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace
from ..core.auth import _derive_image_key

_NAMES = ('STATE', '_COOKIE_TOKEN', '_LOGIN_BACKOFF', '_LOGIN_FAILS', '_LOGIN_FAILS_MAX', '_LOGIN_FAIL_LOCK', '_LOGIN_MAX_FAILS', '_bump_config_version', '_credentials_problem', '_current_access_token', '_derive_login_token', '_hash_password', '_is_password_hash', '_log_internal_error', '_logger', '_login_credentials', '_migrate_password_to_hash', '_verify_password', 'db', 'hmac', 'load_config', 'parse_qs', 'time', 'urlparse')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class AuthMixin:
    """登录 / 改密 / 令牌 的 HTTP 接口（混入 Handler）。"""

    def _bili_login_ready(self):
        """当前用户是否已配置 SESSDATA（仅判空，不发起网络请求）。"""
        try:
            cfg = load_config()
        except Exception:
            return False
        return bool((cfg.get("sessdata") or "").strip())
    def _has_valid_token(self):
        # 1) 请求头（curl / 脚本）
        tok = self.headers.get("X-Access-Token") or ""
        # 2) 查询串 ?token=...
        if not tok:
            tok = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
        # 3) cookie（兼容旧客户端；服务端不再下发令牌 cookie）
        if not tok:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == _COOKIE_TOKEN and v:
                    tok = v
                    break
        # 每次按当前账号密码重算期望值：改密后旧令牌立即失效。
        expected = _current_access_token()
        if not expected:
            return False
        try:
            return bool(tok) and hmac.compare_digest(tok, expected)
        except Exception:
            return False
    def _api_me(self, _payload=None):
        """前端据此决定是否弹登录框（账号+密码）。

        needs_login 必须回答「这次请求本身是否已通过鉴权」，而不是「服务端有没有开
        鉴权」。早前返回的是 _AUTH_ENABLED（开鉴权恒为 True），导致登录成功后刷新
        页面又被弹一次登录框——因为 /api/me 在免令牌白名单里，_guard 不会替它校验，
        这里必须自己算。authenticated 是它的正向表述，供前端区分「未启用鉴权」和
        「已登录」两种都无需弹窗的情形。
        """
        enabled = bool(STATE.AUTH_ENABLED)
        authed = (not enabled) or self._has_valid_token()
        image_key = ""
        if enabled and authed:
            image_key = _derive_image_key(_current_access_token())
        self._json({
            "ok": True,
            "auth_enabled": enabled,
            "authenticated": authed,
            "needs_login": enabled and not authed,
            "image_key": image_key,
        })
    def _prune_login_fails(self, now):
        """清掉已经解禁的失败记录，防止失败表无界增长（调用方需持锁）。"""
        if len(_LOGIN_FAILS) <= _LOGIN_FAILS_MAX:
            return
        for k in [k for k, v in _LOGIN_FAILS.items() if now >= v[1]]:
            _LOGIN_FAILS.pop(k, None)
        # 仍然超额说明正在被大面积爆破，直接清空最旧的一批，保表有界
        if len(_LOGIN_FAILS) > _LOGIN_FAILS_MAX:
            for k in list(_LOGIN_FAILS)[: len(_LOGIN_FAILS) - _LOGIN_FAILS_MAX]:
                _LOGIN_FAILS.pop(k, None)
    def _check_login_throttle(self):
        """返回 (是否允许, 还需等待秒数)。成功登录后清除本机失败计数。"""
        ip = self._client_ip()
        now = time.time()
        with _LOGIN_FAIL_LOCK:
            rec = _LOGIN_FAILS.get(ip)
            if rec and now < rec[1]:
                return False, int(rec[1] - now) + 1
        return True, 0
    def _login_result(self, ok):
        ip = self._client_ip()
        now = time.time()
        with _LOGIN_FAIL_LOCK:
            if ok:
                _LOGIN_FAILS.pop(ip, None)
                return
            rec = _LOGIN_FAILS.get(ip) or [0, 0.0]
            rec[0] += 1
            if rec[0] >= _LOGIN_MAX_FAILS:
                rec[1] = now + min(_LOGIN_BACKOFF * (2 ** min(rec[0] - _LOGIN_MAX_FAILS, 5)), 960)
            _LOGIN_FAILS[ip] = rec
            self._prune_login_fails(now)
    def _api_login(self, data):
        """单用户登录：校验配置中的固定账号/密码，成功返回令牌。"""
        allowed, wait = self._check_login_throttle()
        if not allowed:
            self._json({"error": "尝试次数过多，请 %d 秒后重试" % wait}, 429)
            return
        # 空凭据一律拒绝：否则清空即等于不设防（详见 _credentials_problem）
        problem = _credentials_problem()
        if problem:
            _logger.error("[安全] %s —— 请通过『设置』重设账号密码，或直接改库", problem)
            self._json({"error": problem}, 503)
            return
        data = data or {}
        u = str(data.get("username") or "")
        p = str(data.get("password") or "")
        eu, ep = _login_credentials()
        # 用户名仍用恒时比较；口令走 _verify_password（兼容旧明文 + 新哈希）。
        if hmac.compare_digest(u.encode("utf-8"), eu.encode("utf-8")) and \
                _verify_password(p, ep):
            # 旧库还存着明文时，借这次成功登录顺手升级成哈希（幂等、不影响本次登录）。
            if not _is_password_hash(ep):
                try:
                    _migrate_password_to_hash()
                    eu, ep = _login_credentials()
                except Exception:
                    pass
            self._login_result(True)
            _tok = _derive_login_token(eu, ep)
            self._json({"ok": True, "token": _tok,
                        "image_key": _derive_image_key(_tok)})
        else:
            self._login_result(False)
            self._json({"error": "账号或密码错误"}, 401)
    def _api_logout(self, _data=None):
        """登出由前端清除本地令牌即可；这里只回一个确认。"""
        self._json({"ok": True})
    def _api_change_password(self, data):
        """保存账号密码：校验旧密码 → 写库 → 返回新令牌。

        写库后立刻返回新密码派生出的令牌，前端换掉 localStorage 里的旧值即可继续用；
        无需重启项目（令牌是按当前库内值现算的，不是启动时缓存的）。
        """
        allowed, wait = self._check_login_throttle()
        if not allowed:
            self._json({"error": "尝试次数过多，请 %d 秒后重试" % wait}, 429)
            return
        if not STATE.AUTH_ENABLED:
            self._json({"error": "当前部署未启用登录（回环直连），无需改密码"}, 400)
            return
        data = data or {}
        old_p = str(data.get("old_password") or "")
        new_u = str(data.get("username") or "").strip()
        new_p = str(data.get("new_password") or "")
        cur_u, cur_p = _login_credentials()
        # 旧密码不对就走失败计数，避免借这个接口爆破密码。
        # 口令校验走 _verify_password：cur_p 可能是哈希也可能是旧明文。
        if not _verify_password(old_p, cur_p):
            self._login_result(False)
            self._json({"error": "原密码不正确"}, 401)
            return
        if not new_u:
            self._json({"error": "账号不能为空"}, 400)
            return
        # 新密码留空 = 只改账号、密码保持不变。否则「只想换账号」会被迫连密码一起改。
        # 注意这里保留的是**库内原存储值**（哈希/旧明文），不能再拿明文去写库 ——
        # 否则「只改账号」会把已经哈希的口令又降回明文。
        change_password = bool(new_p)
        if not new_p:
            new_p = cur_p
        # 纯空白密码会被登录校验（_credentials_problem）判为无效，存进去等于
        # 立刻把自己锁在门外，且无法再进「设置」改回来——只能手工改库。
        # 这里提前拦住，而不是等用户登出后才发现。
        if change_password and not new_p.strip():
            self._json({"error": "新密码不能为空或全为空格（否则下次将无法登录）"}, 400)
            return
        # 只设上限，不设下限：是否强制长度由部署者自行决定（前端另有强度提示）。
        # 上限是防误粘贴超长串把 app_config 写成几百 KB。
        if change_password and len(new_p) > 256:
            self._json({"error": "新密码过长（最多 256 个字符）"}, 400)
            return
        if len(new_u) > 128:
            self._json({"error": "账号过长（最多 128 个字符）"}, 400)
            return
        if new_u == cur_u and not change_password:
            self._json({"error": "账号和新密码都没有变化"}, 400)
            return

        # 口令入库前一律哈希；只改账号时沿用原存储值。
        stored_pw = _hash_password(new_p) if change_password else cur_p

        # 读-改-写走 db.update_config，在库锁内完成，避免与「保存设置」并发时互相覆盖。
        def _apply(cfg):
            cfg = dict(cfg or {})
            cfg["login_user"] = new_u
            cfg["login_password"] = stored_pw
            return cfg

        try:
            ok, _cfg = db.update_config(_apply)
            if ok:
                _bump_config_version()
        except Exception as e:
            _log_internal_error("POST", "/api/change_password", e)
            self._json({"error": "写入数据库失败，密码未修改"}, 500)
            return
        if not ok:
            self._json({"error": "写入数据库失败，密码未修改"}, 500)
            return
        # 这里重算一次：写库成功后再派生，保证返回的令牌与库内一致。
        _nu, _np = _login_credentials()
        self._login_result(True)
        self._json({"ok": True, "token": _derive_login_token(_nu, _np)})
