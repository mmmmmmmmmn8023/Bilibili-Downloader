"""
db.py - 单用户存储层（SQLite）
================================
用 Python 标准库 sqlite3 单文件数据库（bili_history.db）存储：
  - downloads   : 下载历史（全局去重）
  - sync_files  : 网盘同步状态（cloudsync.py 使用）
  - app_config  : 用户配置（SESSDATA/画质/代理/下载目录/监控列表等）
  - sync_config : 网盘同步设置

  服务器部署靠登录令牌 / 账号密码门禁，单用户存储，不做账号隔离。
  配置存储为 key-value 行（key=配置键名，value=JSON 序列化后的值），
  写入具备事务性，进程崩溃不会留下截断的半个 JSON。

表结构：
    downloads(id, data_dyid, bvid, title, up_uid, up_name, time, created_at, user)
    - data_dyid / bvid 可能为 ""（空值不参与去重匹配）。
    - user 列恒为 "default"。
    - 并发：所有读写串行化在 _db_lock 下，连接每次新建；启用 WAL + busy_timeout。
"""

import os
import json
import time
import threading
import sqlite3

# 本文件在 blbl/ 包内，程序根目录是它的上一层。
# data/、bili_history.db 等运行时产物都相对程序根目录，
# 不能因为模块搬家而跟着挪进 blbl/。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_data_dir():
    """数据目录：环境变量 BILI_DL_DATA_DIR 优先，否则 <程序目录>/data。

    以只读方式部署程序目录时（或运维希望把库放到独立分区），用这个变量可以把
    data/ 挪出去，程序目录保持干净。
    """
    env = (os.environ.get("BILI_DL_DATA_DIR") or "").strip()
    return os.path.abspath(env) if env else os.path.join(BASE_DIR, "data")


_DATA_DIR = _resolve_data_dir()
DB_PATH = os.path.join(_DATA_DIR, "bili_history.db")

_db_lock = threading.RLock()

# 默认配置键。单用户存储层下所有配置与历史都归属 "default"；保留该常量是因
# server.py 仍在使用，历史函数也继续接受 user 参数（调用方恒传 "default"）。
DEFAULT_USER = "default"


# ----------------------- 工具 -----------------------
def _norm_val(v):
    """历史字段空值规范：None/空/"0" 统一为 ""。"""
    v = v or ""
    return "" if str(v) == "0" else v


def _ensure_data_dir():
    """确保 data/ 存在。首次部署（或 data 被清空）时必须显式建，否则
    sqlite3.connect 会直接抛 OperationalError: unable to open database file。

    `data/` 在正常部署里由部署者手工建好，但「直接 systemd 起 / 手工 python
    server.py 起」时没有人做这一步，因此放在这里兜底（幂等，开销为一次 stat）。
    """
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
    except OSError:
        pass


def secure_perms():
    """收紧数据目录与库文件权限（幂等）。

    库里有明文 sessdata / 登录口令，默认 umask 022 会生成 644 的库文件 +
    777 的 data 目录 —— 同机任意本地用户都能直接读走凭据、甚至删库。

    data/ 收到 750（进程属主仍可读写执行，其余用户无权限）；
    库文件与 WAL/SHM 收到 600。SQLite 新建 -wal/-shm 时会**沿袭主库的权限**，
    所以只要主库是 600，后续 WAL 文件也自动是 600。

    失败不抛：只读挂载或非属主部署时 chmod 会 EPERM，这不该阻断启动。
    """
    try:
        if os.path.isdir(_DATA_DIR):
            os.chmod(_DATA_DIR, 0o750)
    except OSError:
        pass
    for path in (DB_PATH, DB_PATH + "-wal", DB_PATH + "-shm"):
        try:
            if os.path.exists(path):
                os.chmod(path, 0o600)
        except OSError:
            pass


_perms_done = False
_wal_ready = False          # PRAGMA journal_mode=WAL 只需在进程内成功执行一次


def _connect():
    global _perms_done, _wal_ready
    _ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    if not _wal_ready:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _wal_ready = True
        except sqlite3.Error:
            pass
    conn.execute("PRAGMA busy_timeout=30000")
    if not _perms_done:
        # 首次连接后才会有 -wal/-shm，借此把它们一并收紧；之后不再重复 stat/chmod。
        _perms_done = True
        secure_perms()
    return conn


# ----------------------- 初始化 / 迁移 -----------------------
# 去重键：空值不参与唯一约束，故用部分索引（SQLite 3.8+ 支持）
_UNIQUE_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_dyid ON downloads(data_dyid) WHERE data_dyid <> ''",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_bvid ON downloads(bvid) WHERE bvid <> ''",
)


def init_db():
    """建表 + 索引。幂等，可重复调用（每次启动都会走一遍）。"""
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
            # 自动检查状态：记录每个 UP 上次完整补扫时间与截止日期配置，日常走快速检查
            conn.execute(
                """CREATE TABLE IF NOT EXISTS auto_scan_state (
                    uid           TEXT PRIMARY KEY,
                    cutoff_date   TEXT NOT NULL DEFAULT '',
                    last_full_ts  REAL NOT NULL DEFAULT 0,
                    resume_offset TEXT NOT NULL DEFAULT ''
                )"""
            )
            try:
                conn.execute("ALTER TABLE auto_scan_state ADD COLUMN resume_offset TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            # 作者 UID -> 首次昵称映射：保证 UpName-uid 目录按 UID 稳定匹配
            conn.execute(
                """CREATE TABLE IF NOT EXISTS authors (
                    uid              TEXT PRIMARY KEY,
                    current_nickname TEXT NOT NULL DEFAULT '',
                    first_nickname   TEXT NOT NULL DEFAULT '',
                    author_dir       TEXT NOT NULL DEFAULT '',
                    created_at       REAL NOT NULL DEFAULT 0,
                    updated_at       REAL NOT NULL DEFAULT 0
                )"""
            )

            # 应用配置与网盘同步配置入库。
            # key 是配置键名，value 是 JSON 序列化后的值，保留原始类型（bool/int/list 不丢）。
            # 单例表语义，写入具备事务性：进程崩溃不会留下截断的半个 JSON。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS app_config (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at REAL NOT NULL DEFAULT 0
                )"""
            )
            # 网盘同步配置单独一张表：它与业务配置写入时机/调用方都不同，
            # 混在一张表里会让 cloudsync 的整份覆盖写误伤业务配置。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS sync_config (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at REAL NOT NULL DEFAULT 0
                )"""
            )

            # 下载队列（持久化）：原来 download_tasks 只是内存字典，进程重启
            # 未完成的任务会**静默消失**——既不落历史，也不标失败，用户以为
            # 下好了。这里只落「排队/执行中」的任务元信息（不落进度，避免每次
            # 进度更新都写库），任务到达终态即删除，重启后据此恢复。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS download_queue (
                    task_id    TEXT PRIMARY KEY,
                    kind       TEXT NOT NULL DEFAULT '',
                    params     TEXT NOT NULL DEFAULT '{}',
                    status     TEXT NOT NULL DEFAULT 'queued',
                    title      TEXT NOT NULL DEFAULT '',
                    upname     TEXT NOT NULL DEFAULT '',
                    ttype      TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                )"""
            )

            conn.execute("CREATE INDEX IF NOT EXISTS idx_dyid ON downloads(data_dyid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bvid ON downloads(bvid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_uid ON downloads(up_uid)")
            # 旧版本可能留下重复 data_dyid/bvid，先保留最早一条再建唯一索引，
            # 否则从旧库升级时 CREATE UNIQUE INDEX 会直接失败导致启动不了。
            _idx_names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name IN ('uq_dyid','uq_bvid')")}
            if "uq_dyid" not in _idx_names:
                conn.execute(
                    "DELETE FROM downloads WHERE data_dyid <> '' AND id NOT IN "
                    "(SELECT MIN(id) FROM downloads WHERE data_dyid <> '' GROUP BY data_dyid)")
            if "uq_bvid" not in _idx_names:
                conn.execute(
                    "DELETE FROM downloads WHERE bvid <> '' AND id NOT IN "
                    "(SELECT MIN(id) FROM downloads WHERE bvid <> '' GROUP BY bvid)")
            for _sql in _UNIQUE_SQL:
                conn.execute(_sql)
            conn.commit()
        finally:
            conn.close()

    # 建完表、WAL/SHM 都生成之后再收紧权限，避免后续新建文件又回到 644。
    secure_perms()


# ----------------------- 下载队列（持久化）-----------------------
# 只存「未结束」的任务；到达 done/error/cancelled 即删除。
# 设计取舍：进度高频变化，若每次 update_task 都写库会拖慢下载主循环，
# 因此库内不存进度——重启恢复时任务从 0 重新开始，但**不会消失**。

# 队列落库时一律剔除的凭据键（含 session cookie 与登录令牌）
_QUEUE_SECRET_KEYS = frozenset({"cookie", "sessdata", "SESSDATA", "access_token", "token"})


def _redact_queue_params(params):
    """落库前剔除 params 里的凭据字段（尤其 cookie/SESSDATA）。

    download_queue 的用途只是「重启后据此重新排队」，恢复时凭据会由
    server 从库内配置重新读（_run_download 里 cookie 只是透传，真正生效的是
    load_config()）。所以凭据完全不需要落库：留着等于把 SESSDATA 明文写进库，
    与 /api/config「永不明文下发」的整改目标自相矛盾。
    """
    if not isinstance(params, dict):
        return params
    return {k: v for k, v in params.items()
            if k not in _QUEUE_SECRET_KEYS}


def queue_put(task_id, kind, params, title="", upname="", ttype=""):
    """登记一条待执行任务（幂等：同一 task_id 重复登记只更新）。

    注意：params 会先过 _redact_queue_params 剔除凭据再落库。
    """
    if not task_id:
        return False
    now = time.time()
    try:
        payload = json.dumps(_redact_queue_params(params or {}), ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO download_queue (task_id,kind,params,status,title,upname,ttype,"
                "created_at,updated_at) VALUES (?,?,?,'queued',?,?,?,?,?) "
                "ON CONFLICT(task_id) DO UPDATE SET params=excluded.params, "
                "title=excluded.title, upname=excluded.upname, ttype=excluded.ttype, "
                "updated_at=excluded.updated_at",
                (task_id, kind or "", payload, title or "", upname or "",
                 ttype or kind or "", now, now),
            )
            conn.commit()
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()


def queue_set_status(task_id, status):
    """更新队列行的状态（queued / running）。失败静默：不能因记账失败影响下载。"""
    if not task_id:
        return False
    with _db_lock:
        conn = _connect()
        try:
            conn.execute("UPDATE download_queue SET status=?, updated_at=? WHERE task_id=?",
                         (status or "", time.time(), task_id))
            conn.commit()
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()


def queue_drop(task_id):
    """任务到达终态后从队列表移除。"""
    if not task_id:
        return False
    with _db_lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM download_queue WHERE task_id=?", (task_id,))
            conn.commit()
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()


def queue_load():
    """读取全部未完成任务，按登记先后返回（供启动时恢复）。"""
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT task_id,kind,params,status,title,upname,ttype,created_at "
                "FROM download_queue ORDER BY created_at ASC"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
    out = []
    for tid, kind, params, status, title, upname, ttype, created in rows:
        try:
            parsed = json.loads(params or "{}")
        except (TypeError, ValueError):
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        out.append({
            "task_id": tid, "kind": kind, "params": parsed, "status": status,
            "title": title, "upname": upname, "ttype": ttype, "created_at": created,
        })
    return out


def queue_purge_orphans(max_age=7 * 24 * 3600):
    """清理异常残留（例如记账时进程被杀）：超过 max_age 秒的队列行直接丢弃。

    正常路径下列表里只会有「正在跑」的任务，不会有隔夜记录；出现说明上次
    是硬杀。这里只做保底，避免无限增长。
    """
    cutoff = time.time() - max_age
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM download_queue WHERE created_at < ?", (cutoff,))
            conn.commit()
            return cur.rowcount or 0
        except sqlite3.Error:
            return 0
        finally:
            conn.close()


# ----------------------- 配置（数据库唯一来源）-----------------------
_config_lock = threading.RLock()


# ----------------------- 配置读写（app_config / sync_config） -----------------------
# 配置存在 key-value 表里，序列化用 JSON 而非 str()，保证 bool/int/list 读出仍是原类型。

_CONFIG_TABLE = "app_config"
_SYNC_TABLE = "sync_config"


def _config_table_has_rows(conn, table, strict=False):
    try:
        return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        if strict:
            raise
        return False


def _read_config_db(table=_CONFIG_TABLE, strict=False):
    """从库读整份配置。表不存在或为空时返回 None（区别于「配置真空」的 {}）。"""
    with _db_lock:
        conn = _connect()
        try:
            if not _config_table_has_rows(conn, table, strict=strict):
                return None
            out = {}
            for k, v in conn.execute(f"SELECT key, value FROM {table}"):
                try:
                    out[k] = json.loads(v)
                except (ValueError, TypeError):
                    # 单个值坏了不该让整份配置读失败：跳过该键，其余照常返回。
                    continue
            return out
        except sqlite3.Error:
            if strict:
                raise
            return None
        finally:
            conn.close()


def _write_config_db(data, table=_CONFIG_TABLE):
    """整份覆盖写。

    先 DELETE 再逐键 INSERT，全程单事务：中途异常整体回滚，
    不会留下「删了一半、插了一半」的半份配置。
    """
    now = time.time()
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(f"DELETE FROM {table}")
            conn.executemany(
                f"INSERT INTO {table}(key, value, updated_at) VALUES(?,?,?)",
                [(str(k), json.dumps(v, ensure_ascii=False), now)
                 for k, v in (data or {}).items()],
            )
            conn.commit()
            return True
        except sqlite3.Error as e:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            print(f"[警告] 配置写入数据库失败（{table}）：{e}")
            return False
        finally:
            conn.close()


def _load_config_any():
    """读配置。数据库是唯一存储，返回 {} 表示确实还没有配置。"""
    cfg = _read_config_db(_CONFIG_TABLE)
    return dict(cfg) if cfg is not None else {}


def load_config_strict():
    """严格读配置：数据库读取异常直接抛给调用方，禁止把读失败当成默认凭据。"""
    with _config_lock:
        cfg = _read_config_db(_CONFIG_TABLE, strict=True)
        return dict(cfg) if cfg is not None else {}


def load_user_config(user=DEFAULT_USER):
    """读取唯一配置（单用户）。user 参数保留以保持现有调用签名，统一读取 default。无记录返回 {}。"""
    with _config_lock:
        return _load_config_any()


def save_user_config(user, cfg):
    """保存（覆盖）唯一配置（单用户）。user 参数保留以保持现有调用签名。"""
    with _config_lock:
        return _write_config_db(cfg or {}, _CONFIG_TABLE)


def update_config(updater_fn):
    """单锁内完成配置读-改-写，避免并发保存互相覆盖。

    updater_fn(cfg) -> dict | None：返回新配置；返回 None 表示放弃写入。
    回调在 _config_lock 内执行，只做内存操作，不要在里面做网络/文件 IO。
    返回 (changed, cfg)。
    """
    with _config_lock:
        cfg = _load_config_any()
        new = updater_fn(cfg)
        if new is None:
            return False, cfg
        ok = _write_config_db(new, _CONFIG_TABLE)
        return bool(ok), new


# ----------------------- 下载历史 -----------------------
def load_history(user=DEFAULT_USER, limit=None, offset=0, uid=None, order="asc", keyword=None):
    """返回下载历史。

    参数说明（全部可选）：
      limit/offset  分页（None = 不限制）
      uid           只取某个 UP 主（up_uid）的记录
      order         "asc" 按入库顺序，"desc" 按时间倒序（列表页用）
      keyword       模糊搜索：标题 / UP名 / UID / BV号

    之所以加服务端分页：历史涨到 4000+ 条后，一次全量返回约 700KB，
    页面每次加载都全量拉一遍，网络和 JSON 解析都在白花。
    """
    user = user or DEFAULT_USER
    where = ["user=?"]
    args = [user]
    if uid not in (None, ""):
        where.append("up_uid=?")
        args.append(str(uid))
    if keyword:
        # 转义 LIKE 通配符，避免用户输入的 % / _ 被当成模式匹配
        kw = str(keyword).strip()
        kw = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(title LIKE ? ESCAPE '\\' OR up_name LIKE ? ESCAPE '\\' "
                     "OR up_uid LIKE ? ESCAPE '\\' OR bvid LIKE ? ESCAPE '\\' "
                     "OR data_dyid LIKE ? ESCAPE '\\')")
        like = "%" + kw + "%"
        args.extend([like, like, like, like, like])
    where_sql = " AND ".join(where)
    if str(order).lower() == "desc":
        order_sql = "ORDER BY time DESC, created_at DESC, id DESC"
    else:
        order_sql = "ORDER BY created_at ASC, id ASC"
    sql = ("SELECT data_dyid,bvid,title,up_uid,up_name,time FROM downloads "
           "WHERE " + where_sql + " " + order_sql)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        args = args + [int(limit), max(0, int(offset or 0))]
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(sql, tuple(args)).fetchall()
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


def count_history(user=DEFAULT_USER, uid=None, keyword=None):
    """统计历史条数（配合分页算出总页数）。keyword 语义与 load_history 一致。"""
    user = user or DEFAULT_USER
    where = ["user=?"]
    args = [user]
    if uid not in (None, ""):
        where.append("up_uid=?")
        args.append(str(uid))
    if keyword:
        kw = str(keyword).strip()
        kw = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(title LIKE ? ESCAPE '\\' OR up_name LIKE ? ESCAPE '\\' "
                     "OR up_uid LIKE ? ESCAPE '\\' OR bvid LIKE ? ESCAPE '\\' "
                     "OR data_dyid LIKE ? ESCAPE '\\')")
        like = "%" + kw + "%"
        args.extend([like, like, like, like, like])
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM downloads WHERE " + " AND ".join(where),
                tuple(args)).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def history_keys(user=DEFAULT_USER, after_id=None):
    """只返回 (data_dyid, bvid) 两列，供前端标记「已下载」。

    页面首屏只需要这两列来判断卡片状态，却曾为此拉整份历史（含标题/UP名），
    数据量相差一个数量级。这里单独给一个极窄的端点。

    after_id：只返回 id > after_id 的新增行（增量模式）。
    5638 行全量返回要 18ms 且约 300KB；而页面每次加载 / 每次下载完一条
    只需要「新增了哪些」。客户端记住上次拿到的最大 id（next_id）即可，
    常态下返回 0 行（0.1ms）。
    """
    user = user or DEFAULT_USER
    with _db_lock:
        conn = _connect()
        try:
            if after_id is None:
                rows = conn.execute(
                    "SELECT id,data_dyid,bvid FROM downloads WHERE user=?", (user,)).fetchall()
            else:
                try:
                    _after = int(after_id)
                except (TypeError, ValueError):
                    _after = 0
                rows = conn.execute(
                    "SELECT id,data_dyid,bvid FROM downloads WHERE user=? AND id>?",
                    (user, _after)).fetchall()
            # 顺带把当前最大 id 带回去，客户端下次可以直接用它做增量游标
            max_id = conn.execute(
                "SELECT MAX(id) FROM downloads WHERE user=?", (user,)).fetchone()
        finally:
            conn.close()
    items = [{"data-dyid": d or "", "bvid": b or ""} for _i, d, b in rows]
    return {"items": items, "next_id": int((max_id or [0])[0] or 0), "count": len(items)}


def add_to_history(data_dyid="0", bvid="0", title="", up_uid="", up_name="", user=DEFAULT_USER):
    """追加一条下载历史（data-dyid 或 bvid 任一命中即跳过，全局去重）。

    去重：SELECT 预判 + INSERT OR IGNORE（uq_dyid / uq_bvid 唯一索引）兜底并发写入。
    user 参数保留以保持调用签名，调用方统一传 "default"。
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
    """查重：data-dyid 或 bvid 任一命中即已下载（空值不参与匹配）。"""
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


def add_history_many(items, user=DEFAULT_USER):
    """批量写入下载历史（单连接单事务），供备份导入使用，返回 (added, dup)。

    原先批量导入逐条调用 add_to_history：每条都新开连接、查重、单独 commit，
    几千条历史会变成几千次连接/事务，HTTP 请求长时间阻塞。
    """
    user = user or DEFAULT_USER
    rows = []
    for item in (items or []):
        if not isinstance(item, dict):
            continue
        did = _norm_val(item.get("data_dyid") or item.get("dyid") or "0")
        bv = _norm_val(item.get("bvid") or "0")
        rows.append((did, bv, str(item.get("title") or ""),
                     str(item.get("up_uid") or ""), str(item.get("up_name") or ""),
                     item.get("time"), item.get("created_at")))
    if not rows:
        return 0, 0
    now_ts = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M")
    added = dup = 0
    with _db_lock:
        conn = _connect()
        try:
            existing_d = {r[0] for r in conn.execute(
                "SELECT data_dyid FROM downloads WHERE user=? AND data_dyid<>''", (user,))}
            existing_b = {r[0] for r in conn.execute(
                "SELECT bvid FROM downloads WHERE user=? AND bvid<>''", (user,))}
            for did, bv, title, up_uid, up_name, raw_time, raw_created in rows:
                if (did and did in existing_d) or (bv and bv in existing_b):
                    dup += 1
                    continue
                row_ts = 0.0
                if isinstance(raw_created, (int, float)) and not isinstance(raw_created, bool):
                    row_ts = float(raw_created)
                if not row_ts and raw_time:
                    try:
                        row_ts = time.mktime(time.strptime(str(raw_time).strip(), "%Y-%m-%d %H:%M"))
                    except (ValueError, OverflowError):
                        row_ts = 0.0
                if not row_ts:
                    row_ts = now_ts
                row_time = str(raw_time or "").strip()
                if not row_time:
                    row_time = time.strftime("%Y-%m-%d %H:%M", time.localtime(row_ts))
                cur = conn.execute(
                    "INSERT OR IGNORE INTO downloads "
                    "(data_dyid,bvid,title,up_uid,up_name,time,created_at,user) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (did, bv, title, up_uid, up_name, row_time, row_ts, user),
                )
                if cur.rowcount:
                    added += 1
                    if did:
                        existing_d.add(did)
                    if bv:
                        existing_b.add(bv)
                else:
                    dup += 1
            conn.commit()
        finally:
            conn.close()
    return added, dup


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
    params = [user]
    or_parts = []
    if dyid:
        or_parts.append("data_dyid=?")
        params.append(dyid)
    if bvid:
        or_parts.append("bvid=?")
        params.append(bvid)
    sql = "DELETE FROM downloads WHERE user=? AND (" + " OR ".join(or_parts) + ")"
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


def sync_done_before(cutoff):
    """取「上传完成时间早于 cutoff」的 done 记录，供按保留小时清理本地文件。

    ts 是最后一次 sync_upsert 的时间；对 done 行来说就是上传成功的那一刻。
    """
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT path,size,mtime,ts FROM sync_files WHERE status='done' AND ts<=? ORDER BY ts",
                (float(cutoff),)).fetchall()
        finally:
            conn.close()
    return [{"path": r[0], "size": r[1], "mtime": r[2], "ts": r[3]} for r in rows]


def sync_reset_failed():
    """把所有 failed 记录的 attempts 清零（下一次扫描立即重试）。返回受影响行数。"""
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute("UPDATE sync_files SET status='pending', attempts=0, error='', ts=? WHERE status='failed'",
                               (time.time(),))
            conn.commit()
            return cur.rowcount or 0
        finally:
            conn.close()


def sync_all_paths(limit=0):
    """返回 sync_files 里所有记录的 path（按 ts 倒序，新的在前）。

    limit>0 时只取前 N 条；用于扫描后清理「本地文件已消失」的孤儿记录，
    避免一次性把超大表全拉进内存。
    """
    with _db_lock:
        conn = _connect()
        try:
            if limit and limit > 0:
                rows = conn.execute(
                    "SELECT path FROM sync_files ORDER BY ts DESC LIMIT ?",
                    (int(limit),)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT path FROM sync_files ORDER BY ts DESC").fetchall()
        finally:
            conn.close()
    return [r[0] for r in rows]


def sync_delete_paths(paths):
    """删除指定 path 的同步记录（本地文件已消失的孤儿记录）。返回删除条数。"""
    paths = [str(p or "") for p in (paths or []) if p]
    if not paths:
        return 0
    removed = 0
    with _db_lock:
        conn = _connect()
        try:
            for chunk in _chunks(paths, 400):
                ph = ",".join("?" * len(chunk))
                cur = conn.execute(f"DELETE FROM sync_files WHERE path IN ({ph})", chunk)
                removed += cur.rowcount or 0
            conn.commit()
        finally:
            conn.close()
    return removed


def sync_counts():
    """按状态汇总同步条数。"""
    counts = {"done": 0, "failed": 0, "pending": 0, "skipped": 0, "total": 0}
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


# ----------------------- 网盘同步配置 -----------------------
def load_sync_config():
    """读网盘同步配置。库内为空时返回 None（区别于「空配置」的 {}），
    由调用方决定回落内置默认值。"""
    cfg = _read_config_db(_SYNC_TABLE)
    if cfg is not None:
        return cfg
    return None


def save_sync_config(cfg):
    """整份覆盖写网盘同步配置。返回是否成功。"""
    return _write_config_db(cfg or {}, _SYNC_TABLE)


# ----------------------- 自动检查状态 -----------------------
def auto_scan_get(uid):
    uid = str(uid or "").strip()
    if not uid:
        return {}
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT cutoff_date, last_full_ts, resume_offset FROM auto_scan_state WHERE uid=?",
                (uid,),
            ).fetchone()
            if row is None:
                return {}
            return {"cutoff_date": str(row[0] or ""),
                    "last_full_ts": float(row[1] or 0),
                    "resume_offset": str(row[2] or "")}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()


def auto_scan_set_resume(uid, cutoff_date, resume_offset):
    """保存未完成完整补扫的断点游标；不清除上次完整补扫时间。"""
    uid = str(uid or "").strip()
    if not uid:
        return False
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO auto_scan_state(uid,cutoff_date,last_full_ts,resume_offset) VALUES(?,?,0,?) "
                "ON CONFLICT(uid) DO UPDATE SET cutoff_date=excluded.cutoff_date, "
                "resume_offset=excluded.resume_offset",
                (uid, str(cutoff_date or ""), str(resume_offset or "")),
            )
            conn.commit()
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()


def auto_scan_set(uid, cutoff_date, last_full_ts=None, resume_offset=""):
    uid = str(uid or "").strip()
    if not uid:
        return False
    now = float(last_full_ts if last_full_ts is not None else time.time())
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO auto_scan_state(uid,cutoff_date,last_full_ts,resume_offset) VALUES(?,?,?,?) "
                "ON CONFLICT(uid) DO UPDATE SET cutoff_date=excluded.cutoff_date, "
                "last_full_ts=excluded.last_full_ts, resume_offset=excluded.resume_offset",
                (uid, str(cutoff_date or ""), now, str(resume_offset or "")),
            )
            conn.commit()
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()
