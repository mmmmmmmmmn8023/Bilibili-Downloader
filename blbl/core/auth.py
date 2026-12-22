# -*- coding: utf-8 -*-
"""auth.py - 账号口令哈希、登录令牌派生与失败节流。

从 server.py 搬出的认证辅助逻辑：
  - 账号/口令读取与校验（PBKDF2 哈希 + 旧库明文兼容）
  - 登录令牌派生（改密码即失效）
  - 登录失败节流状态（_LOGIN_FAILS 等，web/auth.py 通过 bind 共享同一对象）

依赖的名字（STATE、db、load_config）由 server.py 末尾 bind(globals()) 注入，
避免循环导入；server.py 顶层 re-export 全部旧名字保持兼容。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading

from .bindutil import bind_namespace


# 是否要求账号密码登录。由 main() 在 host 非回环（或 BILI_DL_AUTH=on）时置 True；
# 浏览器侧由前端在 /api/ 请求上注入 X-Access-Token 头，服务端不再下发令牌 cookie。
#
# 这里只存开关，不存令牌本身。令牌一律由 _current_access_token() 按【当前】库内
# 账号密码现算——早期版本在启动时把令牌算一次存进 ACCESS_TOKEN，结果改密码后
# 旧令牌照样能过（校验比的是内存里的旧值），改密这个动作形同没有下线旧会话。

_COOKIE_TOKEN = "bili_token"

# 单用户登录：账号/口令存在配置里（app_config 表），口令以 PBKDF2 哈希存储。
DEFAULT_LOGIN_USER = "admin"
DEFAULT_LOGIN_PASSWORD = "admin"


def _login_credentials(cfg=None):
    """取库内账号密码。

    这里刻意区分「键不存在」与「键存在但为空」：
    以前两者都用 `or DEFAULT`，于是把密码清成空串时**静默变回 admin** ——
    用户以为锁屏了，实际门牌换成了默认口令（实测 `login_password=""` →
    返回 `('u','admin')`）。现在只有键缺失才用默认值，空串/纯空白原样返回，
    交给 `_credentials_problem()` 判为无效并拒绝登录。
    """
    try:
        cfg = dict(cfg if cfg is not None else load_config())
    except Exception:
        cfg = {}
    u = cfg.get("login_user")
    p = cfg.get("login_password")
    u = DEFAULT_LOGIN_USER if u is None else str(u)
    p = DEFAULT_LOGIN_PASSWORD if p is None else str(p)
    return u, p


def _credentials_problem(cfg=None):
    """凭据是否可用；返回 None 表示正常，否则返回给用户看的原因。

    空密码不等于"不设防"，而是"任何人都能登录"——必须挡掉。
    """
    try:
        u, p = _login_credentials(cfg)
    except Exception:
        return "无法读取库内登录凭据"
    if not u.strip():
        return "库内 login_user 为空，登录已被拒绝"
    if not p.strip():
        return "库内 login_password 为空，登录已被拒绝"
    return None


_PASSWORD_HASH_PREFIX = "pbkdf2_sha256"
_PASSWORD_HASH_ITERATIONS = 200000


def _hash_password(plain):
    """把明文口令变成 `pbkdf2_sha256$迭代数$盐$摘要` 形式。

    以前 login_password 是明文入库的，而库文件默认 644 —— 同机任意用户
    `sqlite3` 一下就能读到面板口令。改用带随机盐的 PBKDF2 后，拿到库也
    无法反推口令；随机盐还保证「同样两个密码」在库里长得不一样。
    """
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt,
                             _PASSWORD_HASH_ITERATIONS)
    return "%s$%d$%s$%s" % (
        _PASSWORD_HASH_PREFIX,
        _PASSWORD_HASH_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def _is_password_hash(value):
    return isinstance(value, str) and value.startswith(_PASSWORD_HASH_PREFIX + "$")


def _verify_password(plain, stored):
    """校验口令。`stored` 是哈希就用 PBKDF2 比，是旧明文就走明文比对（兼容旧库）。"""
    if not plain or stored is None:
        return False
    stored = str(stored)
    if _is_password_hash(stored):
        try:
            _p, iters, salt_b64, hash_b64 = stored.split("$", 3)
            salt = base64.b64decode(salt_b64)
            expect = base64.b64decode(hash_b64)
            actual = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt,
                                         int(iters))
            return hmac.compare_digest(actual, expect)
        except (ValueError, TypeError):
            return False
    # 旧库：还没迁移的明文口令。比完由调用方决定是否顺手升级成哈希。
    return hmac.compare_digest(plain.encode("utf-8"), stored.encode("utf-8"))


def _migrate_password_to_hash():
    """把库里的明文口令一次性升级成哈希（幂等）。

    返回 True 表示做了升级。升级后 —— 由账号+口令派生出的旧令牌全部失效，
    需要重新登录一次，这是预期的：令牌的派生材料从明文换了哈希。
    """
    try:
        cfg = load_config()
    except Exception:
        return False
    if not isinstance(cfg, dict):
        return False
    stored = cfg.get("login_password")
    if stored is None or not str(stored).strip() or _is_password_hash(stored):
        return False
    cfg = dict(cfg)
    cfg["login_password"] = _hash_password(str(stored))
    try:
        ok, _ = db.update_config(lambda _cfg: cfg)
    except Exception:
        return False
    return bool(ok)


def _derive_login_token(user, secret):
    """由账号+**库内存储的凭据材料**派生固定登录令牌（重启后仍有效，无需会话表）。

    注意第二个参数是「库里存的那个值」，不是用户输入的明文：
    口令改成 PBKDF2 哈希之后，服务端已无法从明文复算（也不该保存明文），
    因此令牌改为对存储值做 HMAC。改密码 → 存储值变 → 旧令牌全部失效，
    行为与改造前一致。
    """
    salt = "bili-dl-single-user-v1"
    return hmac.new(salt.encode("utf-8"), ("%s:%s" % (user, secret)).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _derive_image_key(token):
    """由当前访问令牌派生「图片代理专用」密钥：只可用于 /api/image，不泄露登录令牌。"""
    if not token:
        return ""
    return hmac.new(str(token).encode("utf-8"), b"bili-image-proxy-v1",
                    hashlib.sha256).hexdigest()[:40]


def _current_access_token():
    """按当前库内账号密码现算令牌；未启用鉴权返回 None。

    每次校验都重算，所以改密码的那一刻起，所有用旧密码派生的令牌立刻失效
    （包括正在使用中的浏览器会话），不需要重启项目来"生效"。
    """
    if not STATE.AUTH_ENABLED:
        return None
    try:
        if _credentials_problem() is not None:
            return None
        u, p = _login_credentials()
    except Exception:
        return None
    return _derive_login_token(u, p)


# 登录失败节流（P0）：同一来源连续失败后强制等待，挡住在线爆破。
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILS = {}          # ip -> [失败次数, 下次允许尝试的时间戳]
_LOGIN_MAX_FAILS = 5
_LOGIN_BACKOFF = 30        # 秒
# 失败表修剪阈值：过期的记录在这里被清掉。以前只有"登录成功"才 pop 自己的
# ip，被爆破时表只增不减（每个来源一条），长期跑就是慢性内存泄漏。
_LOGIN_FAILS_MAX = 4096



_NAMES = ('STATE', 'db', 'load_config')


def bind(ns):
    """把 server.py 的命名空间注入本模块（STATE/db/load_config）。"""
    bind_namespace(globals(), _NAMES, ns)


__all__ = [
    '_COOKIE_TOKEN', 'DEFAULT_LOGIN_USER', 'DEFAULT_LOGIN_PASSWORD',
    '_PASSWORD_HASH_PREFIX', '_PASSWORD_HASH_ITERATIONS',
    '_login_credentials', '_credentials_problem', '_hash_password',
    '_is_password_hash', '_verify_password', '_migrate_password_to_hash',
    '_derive_login_token', '_current_access_token',
    '_LOGIN_FAIL_LOCK', '_LOGIN_FAILS', '_LOGIN_MAX_FAILS', '_LOGIN_BACKOFF', '_LOGIN_FAILS_MAX',
]
