"""
db.py - 多用户存储层（SQLite）
================================
用 Python 标准库 sqlite3 单文件数据库（bili_history.db）存储：
  - downloads : 每用户独立的下载历史（按 user 列隔离）
  - users     : 自建账号（用户名 + pbkdf2 密码哈希 + 盐 + 角色）

  用户【设置/配置】（SESSDATA/画质/代理/下载目录/监控列表等）不再进 SQLite，
  统一存放在同目录的 config.json 中，按 username 分键隔离：
      {"default": {...}, "alice": {...}, "bob": {...}}
  兼容旧版扁平 config.json（整份当作 default 用户）。

  对外接口与原单用户实现保持语义一致，server.py 调用方零改动（历史函数新增
  可选 user 参数，默认 "default" 以兼容未登录/全局兜底场景）。

  角色：'admin'（可管理其他账号）/ 'user'（普通用户）。

表结构：
    downloads(id, data_dyid, bvid, title, up_uid, up_name, time, created_at)
- data_dyid / bvid 可能为 ""（空值不参与去重匹配）。
- created_at 用于维持插入先后顺序（与原 JSON 的 append 顺序一致）。
- 并发：所有读写串行化在 _db_lock 下，连接每次新建（SQLite 连接轻量），
  并启用 WAL + busy_timeout 避免 "database is locked"。

迁移（SCHEMA_VERSION，存于 PRAGMA user_version）：
    v1  建表 + 三个普通索引（早期版本）
    v2  清理历史重复行，并加 uq_dyid / uq_bvid 两个**部分唯一索引**，
        写入改为 INSERT OR IGNORE —— 从此去重由数据库兜底，不再依赖
        「先 SELECT 再 INSERT」这种在并发下会双写的做法。

    注意：本分支是多用户库，唯一索引与去重都按 (user, 键) 复合维度，
    否则 A 用户下过的视频会把 B 用户挡在「已下载」上。
"""

import os
import json
import shutil
import errno
import time
import hashlib
import hmac
import threading
import sqlite3

SCHEMA_VERSION = 2

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(_DATA_DIR, "bili_history.db")
# 兼容旧部署：根目录还留着单文件 db 时搬进 data/，避免历史丢失。
try:
    if not os.path.exists(DB_PATH):
        _legacy = os.path.join(BASE_DIR, "bili_history.db")
        if os.path.isfile(_legacy):
            os.makedirs(_DATA_DIR, exist_ok=True)
            os.replace(_legacy, DB_PATH)
except OSError:
    pass
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")   # 用户设置配置（按 username 分键：{default:{...}, 用户名:{...}}）

_db_lock = threading.RLock()

# 默认用户（未登录 / 自动化下载兜底）。多用户体系下，未登录访问受保护接口会被
# 退回登录页，但自动化下载等后台任务仍需一个合理默认配置，故保留 "default"。
DEFAULT_USER = "default"

PBKDF2_ITERS = 100000


# ----------------------- 工具 -----------------------
def _norm_val(v):
    """历史字段空值规范：None/空/"0" 统一为 ""。"""
    v = v or ""
    return "" if str(v) == "0" else v


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


# ----------------------- 初始化 / 迁移 -----------------------
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS downloads (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    data_dyid TEXT NOT NULL DEFAULT '',
    bvid      TEXT NOT NULL DEFAULT '',
    title     TEXT NOT NULL DEFAULT '',
    up_uid    TEXT NOT NULL DEFAULT '',
    up_name   TEXT NOT NULL DEFAULT '',
    time      TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    user      TEXT NOT NULL DEFAULT 'default'
)
"""

# 去重键：空值不参与唯一约束，故用部分索引（SQLite 3.8+ 支持）
_UNIQUE_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_dyid ON downloads(user, data_dyid) WHERE data_dyid <> ''",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_bvid ON downloads(user, bvid) WHERE bvid <> ''",
)


def _dedupe(conn):
    """删除重复行（同一 user 下同一个 data_dyid / bvid 只保留最早一条）。返回删除条数。"""
    removed = 0
    for col in ("data_dyid", "bvid"):
        cur = conn.execute(
            f"DELETE FROM downloads WHERE {col} <> '' AND id NOT IN "
            f"(SELECT MIN(id) FROM downloads WHERE {col} <> '' GROUP BY user, {col})"
        )
        removed += cur.rowcount or 0
    return removed


def _migrate_uniq(conn):
    """按 PRAGMA user_version 演进到当前 SCHEMA_VERSION（幂等，每次启动安全调用）。

    只负责「去重 + 唯一索引」这一层：建表与普通索引由 init_db 负责（且 downloads
    表必须已带 user 列，否则复合唯一索引无从谈起）。
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < SCHEMA_VERSION:
        # 老库里可能存在重复行（旧去重是 SELECT-then-INSERT，并发下会漏），
        # 先清理再加唯一索引，否则 CREATE UNIQUE INDEX 会直接报错。
        _dedupe(conn)
        for sql in _UNIQUE_SQL:
            conn.execute(sql)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def init_db():
    """建表 + 迁移。幂等，可重复调用（每次启动都会走一遍）。"""
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS downloads (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    data_dyid TEXT NOT NULL DEFAULT '',
                    bvid      TEXT NOT NULL DEFAULT '',
                    title     TEXT NOT NULL DEFAULT '',
                    up_uid    TEXT NOT NULL DEFAULT '',
                    up_name   TEXT NOT NULL DEFAULT '',
                    time      TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    user      TEXT NOT NULL DEFAULT 'default'
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS users (
                    username      TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    salt          TEXT NOT NULL,
                    created_at    REAL NOT NULL,
                    role          TEXT NOT NULL DEFAULT 'user'
                )"""
            )
            # 云端同步记录（cloudsync.py 使用）：按本地绝对路径记状态，
            # 全局共享（不按 user 分，因为同一个下载文件只该传一次）。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS sync_files (
                    path      TEXT PRIMARY KEY,
                    size      INTEGER NOT NULL DEFAULT 0,
                    mtime     REAL NOT NULL DEFAULT 0,
                    status    TEXT NOT NULL DEFAULT 'pending',
                    remote    TEXT NOT NULL DEFAULT '',
                    error     TEXT NOT NULL DEFAULT '',
                    attempts  INTEGER NOT NULL DEFAULT 0,
                    ts        REAL NOT NULL DEFAULT 0
                )"""
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_status ON sync_files(status)")

            # 会话持久化：sid -> username。放在持久化卷 data/bili_history.db 里，
            # 容器重建（部署）后旧 cookie 依然有效，不至于每次刷新都要重新登录。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS sessions (
                    sid       TEXT PRIMARY KEY,
                    username  TEXT NOT NULL,
                    expires   REAL NOT NULL
                )"""
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires)")

            # 列迁移（针对旧库：downloads 无 user 列 / users 无 role 列）必须在建索引前、
            # 且复用同一连接执行，否则旧库建 idx_user 会因 schema 缓存失败
            _ensure_user_column(conn)
            _ensure_role_column(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dyid ON downloads(data_dyid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bvid ON downloads(bvid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_uid ON downloads(up_uid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_user ON downloads(user)")
            # 去重兜底：按 PRAGMA user_version 演进到当前 SCHEMA_VERSION。
            # 先清重复行再加 (user, 键) 唯一索引，否则 CREATE UNIQUE INDEX 会直接报错。
            _migrate_uniq(conn)
            conn.commit()
            # 一次性把遗留的 user_config 表迁到 config.json（之后设置不再进 SQLite）
            _migrate_user_config_to_file()
        finally:
            conn.close()


def _ensure_user_column(conn=None):
    """兼容旧库：downloads 表若无 user 列则补齐并回填 default。
    传入 conn 时直接在该连接上迁移（用于 init_db 内、建索引前）。"""
    if conn is not None:
        _migrate_user_column(conn)
        return
    with _db_lock:
        c = _connect()
        try:
            _migrate_user_column(c)
        finally:
            c.close()


def _migrate_user_column(conn):
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='downloads'")]
    if "downloads" not in tables:
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(downloads)")]
    if "user" not in cols:
        conn.execute("ALTER TABLE downloads ADD COLUMN user TEXT DEFAULT 'default'")
        conn.execute("UPDATE downloads SET user='default' WHERE user IS NULL OR user=''")
        conn.commit()


def _ensure_role_column(conn=None):
    """兼容旧库：users 表若无 role 列则补齐并回填 'user'。
    传入 conn 时直接在该连接上迁移（用于 init_db 内、建索引前）。"""
    if conn is not None:
        _migrate_role_column(conn)
        return
    with _db_lock:
        c = _connect()
        try:
            _migrate_role_column(c)
        finally:
            c.close()


def _migrate_role_column(conn):
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='users'")]
    if "users" not in tables:
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
    if "role" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user'")
        conn.execute("UPDATE users SET role='user' WHERE role IS NULL OR role=''")
        conn.commit()


# ----------------------- 密码哈希 -----------------------
def hash_password(pw):
    """返回 (hex_hash, hex_salt)，使用 pbkdf2_hmac（标准库，零依赖）。"""
    salt = os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERS)
    return dk.hex(), salt


def verify_password(pw, salt, stored_hash):
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERS)
    return hmac.compare_digest(dk.hex(), stored_hash)


# ----------------------- 会话持久化 -----------------------
def create_session(sid, username, expires):
    """写入会话；顺带清掉过期行，避免表无限增长。"""
    with _db_lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            conn.execute(
                "INSERT OR REPLACE INTO sessions(sid, username, expires) VALUES (?,?,?)",
                (sid, username, expires),
            )
            conn.commit()
        finally:
            conn.close()


def get_session(sid):
    """返回会话对应的用户名；不存在/过期返回 None（顺手清理过期行）。"""
    if not sid:
        return None
    with _db_lock:
        conn = _connect()
        try:
            r = conn.execute("SELECT username, expires FROM sessions WHERE sid=?", (sid,)).fetchone()
            if not r:
                return None
            if r[1] < time.time():
                conn.execute("DELETE FROM sessions WHERE sid=?", (sid,))
                conn.commit()
                return None
            return r[0]
        finally:
            conn.close()


def delete_session(sid):
    if not sid:
        return
    with _db_lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM sessions WHERE sid=?", (sid,))
            conn.commit()
        finally:
            conn.close()


def delete_sessions_for_user(username):
    """使某用户全部会话失效（改密/改角色/删号后调用）。"""
    if not username:
        return 0
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM sessions WHERE username=?", (username,))
            conn.commit()
            return cur.rowcount or 0
        finally:
            conn.close()


# ----------------------- 用户管理 -----------------------
def create_user(username, pw, role="user"):
    """创建用户；用户名已存在抛 ValueError。role 默认 'user'，可为 'admin'。"""
    if not username or not pw:
        raise ValueError("用户名与密码均不能为空")
    if role not in ("user", "admin"):
        raise ValueError("非法角色")
    if user_exists(username):
        raise ValueError("用户名已存在")
    h, s = hash_password(pw)
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO users(username, password_hash, salt, created_at, role) "
                "VALUES (?,?,?,?,?)",
                (username, h, s, time.time(), role),
            )
            conn.commit()
        finally:
            conn.close()


def get_user(username):
    """返回 {password_hash, salt, role} 或 None。"""
    with _db_lock:
        conn = _connect()
        try:
            r = conn.execute(
                "SELECT password_hash, salt, role FROM users WHERE username=?", (username,)
            ).fetchone()
            return {"password_hash": r[0], "salt": r[1], "role": r[2] or "user"} if r else None
        finally:
            conn.close()


def count_users():
    """返回账号总数。用于区分两种「未登录」：单机版（0 个账号，无需登录）
    与服务器部署（已有账号，必须登录）。"""
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
        finally:
            conn.close()
    return int(row[0]) if row else 0


def user_exists(username):
    return get_user(username) is not None


def get_user_role(username):
    """返回 'admin' / 'user' / None。"""
    rec = get_user(username)
    return rec["role"] if rec else None


def is_admin(username):
    return get_user_role(username) == "admin"


def set_user_role(username, role):
    """设置用户角色（'user' / 'admin'）。"""
    if role not in ("user", "admin"):
        raise ValueError("非法角色")
    if not user_exists(username):
        raise ValueError("用户不存在")
    with _db_lock:
        conn = _connect()
        try:
            conn.execute("UPDATE users SET role=? WHERE username=?", (role, username))
            conn.commit()
        finally:
            conn.close()


def ensure_admin_user(username, pw):
    """确保管理员账号存在且密码/角色正确（供启动引导使用）。
    若账号不存在则创建为 admin；若存在则同步密码与角色（使 .env 中的
    ADMIN_PASSWORD 始终为权威值，忘记密码时可重置）。"""
    if not username or not pw:
        return
    role = "admin"
    with _db_lock:
        conn = _connect()
        try:
            # fetchone() 返回 tuple（本模块未设 row_factory），必须按下标取值；
            # 直接 rec["salt"] 会在启动时抛 TypeError 导致容器起不来。
            r = conn.execute(
                "SELECT password_hash, salt, role FROM users WHERE username=?", (username,)
            ).fetchone()
            rec = {"password_hash": r[0], "salt": r[1], "role": r[2] or "user"} if r else None
            if rec:
                # 只在 .env 里的密码与当前库里的不一致时才覆盖，避免每次重启
                # 把用户在网页上改过的密码又改回去。
                if not verify_password(pw, rec["salt"], rec["password_hash"]):
                    h, salt = hash_password(pw)
                    conn.execute("UPDATE users SET password_hash=?, salt=? WHERE username=?",
                                 (h, salt, username))
                if rec["role"] != role:
                    conn.execute("UPDATE users SET role=? WHERE username=?", (role, username))
            else:
                h, salt = hash_password(pw)
                conn.execute(
                    "INSERT INTO users(username, password_hash, salt, created_at, role) "
                    "VALUES (?,?,?,?,?)",
                    (username, h, salt, time.time(), role),
                )
            conn.commit()
        finally:
            conn.close()


def reset_user_password(username, new_pw):
    """管理员代重置某用户密码。"""
    if not new_pw:
        raise ValueError("新密码不能为空")
    if not user_exists(username):
        raise ValueError("用户不存在")
    h, s = hash_password(new_pw)
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE users SET password_hash=?, salt=? WHERE username=?",
                (h, s, username),
            )
            conn.commit()
        finally:
            conn.close()


def list_users():
    """返回全部用户列表（含角色、注册时间、下载数），按注册时间升序。"""
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT username, role, created_at FROM users ORDER BY created_at ASC"
            ).fetchall()
        finally:
            conn.close()
    result = []
    for username, role, created_at in rows:
        result.append({
            "username": username,
            "role": role or "user",
            "created_at": created_at,
            "download_count": count_user_downloads(username),
        })
    return result


def count_user_downloads(username):
    with _db_lock:
        conn = _connect()
        try:
            r = conn.execute(
                "SELECT COUNT(*) FROM downloads WHERE user=?", (username,)
            ).fetchone()
            return r[0] if r else 0
        finally:
            conn.close()


def delete_user(username, delete_history=False):
    """删除账号（含其独立配置）；delete_history=True 时连带删除其下载历史。"""
    if not user_exists(username):
        raise ValueError("用户不存在")
    with _db_lock:
        conn = _connect()
        try:
            if delete_history:
                conn.execute("DELETE FROM downloads WHERE user=?", (username,))
            conn.execute("DELETE FROM users WHERE username=?", (username,))
            conn.commit()
        finally:
            conn.close()
    # 同时清理该用户在 config.json 中的设置（文件侧，独立于 db 事务）
    delete_user_config(username)


# ----------------------- 用户配置（仅 config.json，按用户分键）-----------------------
_config_lock = threading.RLock()


def _read_config_file():
    try:
        # 用 utf-8-sig 读：Windows 记事本、PowerShell 5.1 的 Set-Content -Encoding UTF8
        # 都会给文件加 UTF-8 BOM，而 json.load 遇到 BOM 会直接抛 JSONDecodeError。
        # 一旦被当成"配置损坏"，调用方会得到 {}，接下来任何一次保存都是整份覆盖，
        # access_token / host / download_dir 全部丢失（上线前实测踩过这个坑）。
        with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def write_json_file(path, data, indent=2):
    """原子写 JSON 文件，兼容 Docker 单文件 bind mount。

    先写 <path>.tmp 再 os.replace：目标若是被 bind mount 进容器的单个文件
    （例如 compose 里的 ./config.json:/app/config.json），rename 覆盖挂载点会
    返回 EBUSY（Device or resource busy），因此失败时退化为原地重写。
    原地重写丢掉了"原子替换"语义，但挂载文件只能这么改；写前已 flush+fsync，
    崩溃最多丢一次保存。
    """
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return
    except OSError as e:
        if getattr(e, "errno", None) not in (errno.EBUSY, errno.EXDEV,
                                             errno.EPERM, errno.EACCES):
            raise
    try:
        os.unlink(tmp)
    except OSError:
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _write_config_file(data):
    write_json_file(CONFIG_FILE, data)


def _normalize_config_store(data):
    """统一 config.json 为 {username: {settings}} 形式；兼容旧版扁平格式
    （旧版整份就是一份配置，当作 default 用户）。"""
    if not isinstance(data, dict):
        return {}
    # 旧格式特征：顶层所有值都不是 dict（直接是 sessdata/qn 等字段）
    if data and not any(isinstance(v, dict) for v in data.values()):
        return {"default": data}
    return data


def load_user_config(username=DEFAULT_USER):
    """读取某用户的配置（来自 config.json，按 username 分键）。无记录返回 {}。"""
    username = username or DEFAULT_USER
    with _config_lock:
        data = _normalize_config_store(_read_config_file())
        cfg = data.get(username)
        return dict(cfg) if isinstance(cfg, dict) else {}


def save_user_config(username, cfg):
    """保存（覆盖）某用户的配置到 config.json。"""
    username = username or DEFAULT_USER
    with _config_lock:
        data = _normalize_config_store(_read_config_file())
        data[username] = cfg
        _write_config_file(data)


def delete_user_config(username):
    """删除某用户在 config.json 中的设置（default 不可删）。"""
    username = username or DEFAULT_USER
    if username == DEFAULT_USER:
        return
    with _config_lock:
        data = _normalize_config_store(_read_config_file())
        if username in data:
            data.pop(username)
            _write_config_file(data)


def _migrate_user_config_to_file():
    """一次性迁移：把遗留的 user_config 表内容写进 config.json 后删除该表，
    确保『设置不再进 SQLite』。全新库无该表则直接跳过。"""
    rows = None
    try:
        with _db_lock:
            conn = _connect()
            try:
                rows = conn.execute(
                    "SELECT username, config_json FROM user_config"
                ).fetchall()
            finally:
                conn.close()
    except Exception:
        rows = None  # 表不存在等情况，视为无遗留数据

    if rows:
        with _config_lock:
            data = _normalize_config_store(_read_config_file())
            for uname, cj in rows:
                try:
                    cfg = json.loads(cj)
                except Exception:
                    cfg = None
                if isinstance(cfg, dict) and cfg:
                    data.setdefault(uname, cfg)
            _write_config_file(data)

    # 无论是否有数据，都卸下遗留的 user_config 表
    try:
        with _db_lock:
            conn = _connect()
            try:
                conn.execute("DROP TABLE IF EXISTS user_config")
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass

    # 顺带把 config.json 统一规范化为『按用户分键』格式（兼容旧扁平）
    with _config_lock:
        raw = _read_config_file()
        if raw is None:
            # 读不出来 ≠ 没有配置：多半只是 JSON 写坏了（手改少个逗号、
            # 从日志里拷路径时反斜杠被吃掉等）。这里若无脑写 {}，
            # 用户原有的 sessdata / download_dir / access_token 会一次性抹掉且无痕迹。
            # 先备份原文，再重置为空，至少还能手工挖回来。
            try:
                if os.path.exists(CONFIG_FILE):
                    shutil.copyfile(CONFIG_FILE, CONFIG_FILE + ".corrupt")
                    print(f"[警告] config.json 无法解析，已备份到 {CONFIG_FILE}.corrupt，配置重置为空。")
            except OSError:
                pass
            _write_config_file({})
        else:
            norm = _normalize_config_store(raw)
            if raw != norm:
                _write_config_file(norm)


# ----------------------- 下载历史（按 user 隔离）-----------------------
def load_history(user=DEFAULT_USER):
    """返回某用户的扁平 list，按 created_at ASC, id ASC 排序。"""
    user = user or DEFAULT_USER
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT data_dyid,bvid,title,up_uid,up_name,time "
                "FROM downloads WHERE user=? ORDER BY created_at ASC, id ASC",
                (user,),
            )
            rows = cur.fetchall()
        finally:
            conn.close()
    return [{
        "data-dyid": data_dyid,
        "bvid": bvid,
        "title": title,
        "time": tm,
        "up_name": up_name,
        "up_uid": up_uid,
    } for data_dyid, bvid, title, up_uid, up_name, tm in rows]


def add_to_history(data_dyid="0", bvid="0", title="", up_uid="", up_name="", user=DEFAULT_USER):
    """追加一条下载历史（按 user 去重：data-dyid 或 bvid 任一命中即跳过）。

    去重双保险：先 SELECT 预判（快，且老库没有唯一索引时仍有效），
    再靠 INSERT OR IGNORE 让 (user, 键) 唯一索引兜底并发写入。
    返回 True=新插入，False=已存在被忽略。"""
    user = user or DEFAULT_USER
    did = _norm_val(data_dyid)
    bv = _norm_val(bvid)
    with _db_lock:
        conn = _connect()
        try:
            if did and conn.execute(
                "SELECT 1 FROM downloads WHERE user=? AND data_dyid=?", (user, did)
            ).fetchone():
                return False
            if bv and conn.execute(
                "SELECT 1 FROM downloads WHERE user=? AND bvid=?", (user, bv)
            ).fetchone():
                return False
            cur = conn.execute(
                "INSERT OR IGNORE INTO downloads "
                "(data_dyid,bvid,title,up_uid,up_name,time,created_at,user) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (did, bv, title or "", str(up_uid or ""), up_name or "",
                 time.strftime("%Y-%m-%d %H:%M"), time.time(), user),
            )
            conn.commit()
            return (cur.rowcount or 0) > 0
        finally:
            conn.close()


def is_downloaded(data_dyid="0", bvid="0", user=DEFAULT_USER):
    """按 user 查重：data-dyid 或 bvid 任一命中即已下载（空值不参与匹配）。"""
    user = user or DEFAULT_USER
    did = _norm_val(data_dyid)
    bv = _norm_val(bvid)
    with _db_lock:
        conn = _connect()
        try:
            if did and conn.execute(
                "SELECT 1 FROM downloads WHERE user=? AND data_dyid=?", (user, did)
            ).fetchone():
                return True
            if bv and conn.execute(
                "SELECT 1 FROM downloads WHERE user=? AND bvid=?", (user, bv)
            ).fetchone():
                return True
        finally:
            conn.close()
    return False


def is_downloaded_many(dyids=None, bvids=None, user=DEFAULT_USER):
    """批量查重：一次 IN 查询取代 N 次 is_downloaded（每页 12 条 → 1 条 SQL）。

    返回 (hit_dyids, hit_bvids) 两个 set，调用方自行交叉判断。
    以前逐条调 is_downloaded：每条都新建连接、每次连接都跑一遍
    PRAGMA journal_mode=WAL，一页 12 条就是 12 次连接 —— 实测 8ms 对 1ms。
    """
    user = user or DEFAULT_USER
    dids = [d for d in {str(_norm_val(x)) for x in (dyids or [])} if d]
    bvs = [b for b in {str(_norm_val(x)) for x in (bvids or [])} if b]
    hit_dids, hit_bvs = set(), set()
    if not dids and not bvs:
        return hit_dids, hit_bvs
    with _db_lock:
        conn = _connect()
        try:
            if dids:
                for chunk in _chunks(dids, 400):
                    ph = ",".join("?" * len(chunk))
                    for (v,) in conn.execute(
                        f"SELECT data_dyid FROM downloads WHERE user=? AND data_dyid IN ({ph})",
                        (user, *chunk),
                    ):
                        hit_dids.add(v)
            if bvs:
                for chunk in _chunks(bvs, 400):
                    ph = ",".join("?" * len(chunk))
                    for (v,) in conn.execute(
                        f"SELECT bvid FROM downloads WHERE user=? AND bvid IN ({ph})",
                        (user, *chunk),
                    ):
                        hit_bvs.add(v)
        finally:
            conn.close()
    return hit_dids, hit_bvs


def _chunks(seq, size):
    """把列表切成固定大小的块（SQLite 单语句参数个数有上限，默认 999）。"""
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def clear_history(uid=None, user=DEFAULT_USER):
    """清空某用户历史：指定 uid 则仅清该 UP 主，否则全部清空。"""
    user = user or DEFAULT_USER
    uid = str(uid or "").strip()
    with _db_lock:
        conn = _connect()
        try:
            if uid:
                conn.execute("DELETE FROM downloads WHERE user=? AND up_uid=?", (user, uid))
            else:
                conn.execute("DELETE FROM downloads WHERE user=?", (user,))
            conn.commit()
        finally:
            conn.close()


def remove_history(dyid=None, bvid=None, user=DEFAULT_USER):
    """删除单条：按 data-dyid 或 bvid 匹配（OR 语义，与原逻辑一致）。"""
    user = user or DEFAULT_USER
    dyid = _norm_val(dyid)
    bvid = _norm_val(bvid)
    if not dyid and not bvid:
        return
    conds = ["user=?"]
    params = [user]
    if dyid:
        conds.append("data_dyid=?")
        params.append(dyid)
    if bvid:
        conds.append("bvid=?")
        params.append(bvid)
    sql = "DELETE FROM downloads WHERE " + " AND ".join(conds)
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

# ----------------------- 云端同步状态（cloudsync.py） -----------------------
def sync_get(path):
    """取单个文件的同步状态，未记录返回 {}。"""
    path = str(path or "")
    if not path:
        return {}
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT path,size,mtime,status,remote,error,attempts,ts FROM sync_files WHERE path=?",
                (path,)).fetchone()
        finally:
            conn.close()
    if not row:
        return {}
    return {"path": row[0], "size": row[1], "mtime": row[2], "status": row[3],
            "remote": row[4], "error": row[5], "attempts": row[6], "ts": row[7]}


def sync_get_many(paths):
    """批量取同步状态：一条 IN 查询取代每文件一次 connect。

    网盘扫描一轮最多看 50 个文件，以前每个都 sync_get() 新建连接并跑两条 PRAGMA；
    现在按 400 个一块分查，只取本轮真正扫到的路径，一次建 dict 返回。
    """
    paths = [str(p or "") for p in (paths or []) if p]
    if not paths:
        return {}
    wanted = list(dict.fromkeys(paths))
    out = {}
    with _db_lock:
        conn = _connect()
        try:
            for chunk in _chunks(wanted, 400):
                ph = ",".join("?" * len(chunk))
                for row in conn.execute(
                    f"SELECT path,size,mtime,status,remote,error,attempts,ts FROM sync_files WHERE path IN ({ph})",
                    chunk,
                ):
                    out[row[0]] = {"path": row[0], "size": row[1], "mtime": row[2],
                                   "status": row[3], "remote": row[4], "error": row[5],
                                   "attempts": row[6], "ts": row[7]}
        finally:
            conn.close()
    return out


def sync_upsert(path, size, mtime, status, remote="", error="", attempts=0):
    """写入/更新一条同步记录。"""
    path = str(path or "")
    if not path:
        return
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO sync_files(path,size,mtime,status,remote,error,attempts,ts)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET
                     size=excluded.size, mtime=excluded.mtime, status=excluded.status,
                     remote=excluded.remote, error=excluded.error,
                     attempts=excluded.attempts, ts=excluded.ts""",
                (path, int(size or 0), float(mtime or 0), str(status or "pending"),
                 str(remote or ""), str(error or "")[:500], int(attempts or 0), time.time()))
            conn.commit()
        finally:
            conn.close()


def sync_done_records():
    """列出所有『已上传成功且远端路径非空』的记录，供网盘镜像清理使用。"""
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT path,remote FROM sync_files WHERE status='done' AND remote!=''"
            ).fetchall()
        finally:
            conn.close()
    return [{"path": r[0], "remote": r[1]} for r in rows]


def sync_mark_deleted(path):
    """把一条同步记录标记为『网盘副本已清理』，保留记录便于审计。"""
    path = str(path or "")
    if not path:
        return
    with _db_lock:
        conn = _connect()
        try:
            conn.execute("UPDATE sync_files SET status='deleted', error='', ts=? WHERE path=?",
                         (time.time(), path))
            conn.commit()
        finally:
            conn.close()


def sync_reset_failed():
    """把所有 failed 记录的 attempts 清零（下一次扫描立即重试）。返回受影响行数。"""
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute("UPDATE sync_files SET attempts=0, error='', ts=? WHERE status='failed'",
                               (time.time(),))
            conn.commit()
            return cur.rowcount or 0
        finally:
            conn.close()


def sync_counts():
    """按状态汇总同步条数。"""
    counts = {"done": 0, "failed": 0, "pending": 0, "total": 0}
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT status, COUNT(*) FROM sync_files GROUP BY status").fetchall()
        finally:
            conn.close()
    for status, n in rows:
        counts[str(status)] = int(n)
        counts["total"] += int(n)
    return counts


def sync_recent(limit=20):
    """最近的同步记录（含文件名与状态），给前端展示。"""
    try:
        limit = max(1, min(200, int(limit)))
    except Exception:
        limit = 20
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                """SELECT path,size,status,remote,error,attempts,ts
                   FROM sync_files ORDER BY ts DESC LIMIT ?""", (limit,)).fetchall()
        finally:
            conn.close()
    out = []
    for r in rows:
        out.append({"path": r[0], "name": os.path.basename(r[0] or ""), "size": r[1],
                    "status": r[2], "remote": r[3], "error": r[4],
                    "attempts": r[5], "ts": r[6]})
    return out


def all_user_configs():
    """读取 config.json 中所有用户的配置（{username: {...}}），供同步扫描收集下载目录。"""
    with _config_lock:
        return _normalize_config_store(_read_config_file())
