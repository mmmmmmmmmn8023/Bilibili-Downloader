"""
db.py - 单用户存储层（SQLite）
================================
用 Python 标准库 sqlite3 单文件数据库（bili_history.db）存储：
  - downloads   : 下载历史（全局去重，不再按用户隔离）
  - sync_files  : 网盘同步状态（cloudsync.py 使用，无 user 维度）
  - app_config  : 用户【设置/配置】（SESSDATA/画质/代理/下载目录/监控列表等）
  - sync_config : 网盘同步设置（原 sync.json）

  服务器部署靠 access_token / 账号密码门禁，不做多用户隔离，也没有跨用户。

  配置存储为 key-value 行（key=配置键名，value=JSON 序列化后的值），
  与原先「整份 config.json 覆盖写」语义一致，但获得事务性：进程崩溃不会
  留下截断的半个 JSON。

  【配置文件已彻底移除】数据库是配置的唯一存储，程序既不读也不写
  config.json。老部署残留的 config.json / sync.json 只在首次启动时被
  导入一次，校验入库成功后即删除（见 _import_legacy_config_file）。

  对外保持 server.py / cloudsync.py 可调用：DEFAULT_USER、load_user_config、
  save_user_config、update_config、load_sync_config、save_sync_config、
  all_user_configs 均保留；历史函数也保留 user 参数（调用方统一传 "default"）。

表结构：
    downloads(id, data_dyid, bvid, title, up_uid, up_name, time, created_at, user)
- data_dyid / bvid 可能为 ""（空值不参与去重匹配）。
- created_at 用于维持插入先后顺序（与原 JSON 的 append 顺序一致）。
- user 列仅为兼容旧数据而保留，恒为 "default"。
- 并发：所有读写串行化在 _db_lock 下，连接每次新建（SQLite 连接轻量），
  并启用 WAL + busy_timeout 避免 "database is locked"。

迁移（SCHEMA_VERSION，存于 PRAGMA user_version）：
    v1  建表 + 三个普通索引（早期版本）
    v2  按 (user, 键) 复合维度去重，并加 uq_user_dyid / uq_user_bvid 两个
        **部分唯一索引**；写入改为 INSERT OR IGNORE。
    v3  单用户化：DROP 旧复合索引，全局去重，改为 data_dyid / bvid 各自单独的
        部分唯一索引 uq_dyid / uq_bvid。不删 user 列（SQLite 版本可能不支持
        DROP COLUMN），只换索引，旧历史数据原样保留。

    配置迁移不走 SCHEMA_VERSION（它是 downloads 的去重口径版本号），
    而是「库内为空才迁」的幂等判定：旧版 config.json / sync.json 各自一次。
"""

import os
import json
import shutil
import time
import threading
import sqlite3

SCHEMA_VERSION = 3

# 本文件在 blbl/ 包内，程序根目录是它的上一层。
# data/、config.json、bili_history.db 等运行时产物都相对程序根目录，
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
# 兼容旧部署：根目录还留着单文件 db 时搬进 data/，避免历史丢失。
try:
    if not os.path.exists(DB_PATH):
        _legacy = os.path.join(BASE_DIR, "bili_history.db")
        if os.path.isfile(_legacy):
            os.makedirs(_DATA_DIR, exist_ok=True)
            os.replace(_legacy, DB_PATH)
except OSError:
    pass
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")   # 仅用于导入/归档历史遗留文件，运行期不再读写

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


def _dedupe(conn):
    """删除重复行（同一个 data_dyid / bvid 全局只保留最早一条）。返回删除条数。"""
    removed = 0
    for col in ("data_dyid", "bvid"):
        cur = conn.execute(
            f"DELETE FROM downloads WHERE {col} <> '' AND id NOT IN "
            f"(SELECT MIN(id) FROM downloads WHERE {col} <> '' GROUP BY {col})"
        )
        removed += cur.rowcount or 0
    return removed


def _migrate_uniq(conn):
    """按 PRAGMA user_version 演进到当前 SCHEMA_VERSION（幂等，每次启动安全调用）。

    只负责「去重 + 唯一索引」这一层：建表与普通索引由 init_db 负责（downloads
    表必须已带 user 列 —— 该列仅为兼容旧数据而保留，恒为 default）。

    v2 -> v3：旧库用 (user, 键) 复合唯一索引；单用户化后改为按 data_dyid / bvid
    单独去重。SQLite 版本可能不支持 DROP COLUMN，故不删 user 列，只换索引。
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < SCHEMA_VERSION:
        # 先卸掉旧的复合唯一索引：它们按 user 维度约束，留着既不符合单用户语义，
        # 也会让同 bvid 的旧跨用户重复行无法被正确清理。
        for old_idx in ("uq_user_dyid", "uq_user_bvid"):
            conn.execute(f"DROP INDEX IF EXISTS {old_idx}")
        # 旧多用户库可能残留非 default 行；唯一索引已改成全局，
        # 但这些行仍被查询的 WHERE user='default' 挡住 → 幽灵行 + 永久重复下载。
        # 统一归位到 default，再做去重。
        conn.execute("UPDATE downloads SET user='default' WHERE user IS NULL OR user<>'default'")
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

            # 应用配置（原 config.json）与网盘同步配置（原 sync.json）入库。
            # key 是配置键名，value 是 JSON 序列化后的值，保留原始类型（bool/int/list 不丢）。
            # 单例表（scope='default'）语义与原先「整份 JSON 覆盖写」一致，
            # 但获得了事务性：进程崩溃不会再留下截断的半个 JSON。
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

            # 死表清理：sessions / users 属于早期多用户设计的残留，
            # 当前代码里没有任何 SELECT/INSERT 指向它们（全库 grep 为 0 命中）。
            # 留着只会让「库里到底存了什么」变得难判断，直接删掉。
            for _dead_table in ("sessions", "users"):
                conn.execute("DROP TABLE IF EXISTS %s" % _dead_table)

            # 列迁移（针对旧库：downloads 无 user 列）必须在建索引前、且复用同一
            # 连接执行，否则旧库建索引会因 schema 缓存失败。
            # 注意：这一行曾被误并进上面的注释（缩进丢失、整行以 # 开头），
            # 导致调用从未执行 —— 旧库建 idx_* 时直接报 no such column: user，启动即崩。
            _ensure_user_column(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dyid ON downloads(data_dyid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bvid ON downloads(bvid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_uid ON downloads(up_uid)")
            # 去重兜底：按 PRAGMA user_version 演进到当前 SCHEMA_VERSION。
            # 先清重复行再加单列唯一索引，否则 CREATE UNIQUE INDEX 会直接报错。
            _migrate_uniq(conn)
            conn.commit()
        finally:
            conn.close()

    # 配置入库 + 远古 user_config 表清理。放在建表之后、且不持有连接，
    # 因为这两个迁移内部各自要开关连接（RLock 可重入，但连接不该长时间占用）。
    _import_legacy_config_file()
    _migrate_legacy_user_config_table()
    _import_legacy_sync_file()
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


# ----------------------- 配置（数据库唯一来源）-----------------------
_config_lock = threading.RLock()


def _read_legacy_text(path):
    """读历史遗留配置文件原文，读失败返回 None。

    用 utf-8-sig 读：Windows 记事本、PowerShell 5.1 的 Set-Content -Encoding UTF8
    都会给文件加 UTF-8 BOM，而 json.load 遇到 BOM 会直接抛 JSONDecodeError。
    一旦被当成"配置损坏"就跳过导入，用户的 SESSDATA / 登录密码会静默留在
    文件里不被读取（上线前实测踩过这个坑）。
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read()
    except Exception:
        return None


def _backup_broken_file(path):
    """把无法解析的配置文件另存为 .corrupt，返回是否成功。"""
    try:
        shutil.copyfile(path, path + ".corrupt")
        return True
    except OSError:
        return False


def _discard_legacy_file(path, reason):
    """删除已完成导入的历史配置文件。

    只在两种情况调用：配置已确认落库（回读校验通过），或这个文件本就没有
    内容可导入（空文件、库内已有配置）。删除失败不抛错——配置已经在库里，
    文件留着只是冗余，不值得让启动失败。
    """
    try:
        os.remove(path)
        print(f"[清理] 已删除 {os.path.basename(path)}（{reason}）")
        return True
    except FileNotFoundError:
        return True
    except OSError as e:
        print(f"[警告] 删除 {path} 失败（{e}），配置已入库，该文件可手工删除。")
        return False


# ----------------------- 配置入库（数据库为唯一来源） -----------------------
# 配置存在 app_config 表的 key-value 行里，不再是整份 JSON 文件覆盖写。
#
# 为什么改成库：整份文件覆盖写有两个真实故障——进程崩溃会留下截断的半个
# JSON（下一次启动读到坏文件就当成"没有配置"，保存时把用户设置全抹掉）；
# 两个请求并发保存会互相覆盖（后写的完全丢弃前者的改动）。库内单事务写入
# 两个问题都不存在。
#
# 为什么不再保留 config.json：留着文件就有「两份数据谁为准」的歧义——运维
# 手改文件不生效、程序写的镜像却被误当成配置源，排查时极易走错方向。老部署
# 的配置会在启动时导入一次，导入校验通过后文件被删除。
#
# 序列化用 JSON 而非 str()：bool/int/list 存进去再读出来必须还是原类型，
# 否则 auto_uids=[1,2] 会变成 "[1, 2]" 字符串、auto_schedule_enabled=False
# 会变成 "False"（str 转 bool 时非空串恒为真，直接把开关点成常开）。

_CONFIG_TABLE = "app_config"
_SYNC_TABLE = "sync_config"


def _config_table_has_rows(conn, table):
    try:
        return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False


def _read_config_db(table=_CONFIG_TABLE):
    """从库读整份配置。表不存在或为空时返回 None（区别于「配置真空」的 {}）。"""
    with _db_lock:
        conn = _connect()
        try:
            if not _config_table_has_rows(conn, table):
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
            return None
        finally:
            conn.close()


def _write_config_db(data, table=_CONFIG_TABLE):
    """整份覆盖写（与原先写整个 config.json 语义一致）。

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


def _import_legacy_config_file():
    """一次性导入历史遗留的 config.json，成功后删除该文件。

    只在库内为空时执行，因此可重复调用（幂等）。任何一步不确定都保留文件：
    写库失败、回读校验不全、文件损坏 —— 这些都是「文件里可能还有唯一一份
    数据」的情形，删掉就真的没了。只有确认配置已经完整落库，才清理文件。
    """
    if not os.path.exists(CONFIG_FILE):
        return False
    with _config_lock:
        if _read_config_db(_CONFIG_TABLE) is not None:
            # 库内已有配置 → 这个文件是旧版残留（或运维手放的副本），
            # 留着只会让人以为手改文件能生效。
            _discard_legacy_file(CONFIG_FILE, "配置已在数据库内，此文件为旧版残留")
            return False
        text = _read_legacy_text(CONFIG_FILE)
        if text is None:
            print(f"[警告] 读不了 config.json，跳过导入（库内配置保持不变）。"
                  f"请检查文件权限：{CONFIG_FILE}")
            return False
        # 旧版部署脚本会 `touch config.json`，从没保存过配置的部署这里就是个
        # 空文件（也可能只有换行）。它不含任何数据，删掉即可；若当成"损坏文件"
        # 备份成 .corrupt，只会给用户留一个莫名其妙、永远不需要看的文件。
        if not text.strip():
            _discard_legacy_file(CONFIG_FILE, "空文件（旧版部署脚本 touch 出来的）")
            return False
        try:
            # 用哨兵区分"解析失败"与"内容就是 null"：json.loads("null") 合法地
            # 返回 None，若拿 None 当失败标记，一个内容为 null 的文件会被误判为
            # 损坏并备份成 .corrupt，虽然结果无害但会误导排查。
            raw = json.loads(text)
            parsed = True
        except Exception:
            raw, parsed = None, False
        if not parsed:
            # 先备份再报错：报错文案里承诺了「已备份」，顺序反了就成了假承诺
            # （copyfile 也可能失败，所以失败时文案不能断言备份成功）。
            if _backup_broken_file(CONFIG_FILE):
                print(f"[警告] config.json 无法解析，跳过入库（库内配置保持不变）。"
                      f"原文已备份到 {CONFIG_FILE}.corrupt")
            else:
                print(f"[警告] config.json 无法解析，跳过入库（库内配置保持不变）。"
                      f"且备份失败，请立刻人工检查 {CONFIG_FILE}")
            return False
        store = _normalize_config_store(raw)
        cfg = store.get(DEFAULT_USER) if isinstance(store.get(DEFAULT_USER), dict) else {}
        if not cfg:
            _discard_legacy_file(CONFIG_FILE, "旧版配置为空，无可导入内容")
            return False
        if not _write_config_db(cfg, _CONFIG_TABLE):
            print("[警告] config.json 导入数据库失败，文件已保留，下次启动会重试。")
            return False
        # 回读校验：库内确实完整读得回来，才敢删掉唯一的源文件。
        back = _read_config_db(_CONFIG_TABLE) or {}
        missing = [k for k in cfg if k not in back]
        if missing:
            print(f"[警告] config.json 入库后校验不完整（缺少 {len(missing)} 项："
                  f"{', '.join(sorted(missing)[:5])}…），文件已保留。")
            return True
        print(f"[迁移] 已把 config.json 的 {len(cfg)} 项配置迁入数据库（app_config 表）。")
        _discard_legacy_file(CONFIG_FILE, "已全部入库")
        return True


def _normalize_config_store(data):
    """兼容旧版扁平 config.json（旧版整份就是一份配置，当作 default 用户）。
    单用户存储层只取 default 键，其余历史键不再使用。"""
    if not isinstance(data, dict):
        return {}
    # 旧格式特征：顶层所有值都不是 dict（直接是 sessdata/qn 等字段）
    if data and not any(isinstance(v, dict) for v in data.values()):
        return {"default": data}
    return data


def _load_config_any():
    """读配置。数据库是唯一存储，返回 {} 表示确实还没有配置。

    旧版这里会在库为空时回落 config.json；文件已移除，回落分支随之删除——
    配置要么在库里，要么就是真的没有（首次启动即如此），不存在第三种状态。
    """
    cfg = _read_config_db(_CONFIG_TABLE)
    return dict(cfg) if cfg is not None else {}


def load_user_config(user=DEFAULT_USER):
    """读取唯一配置。user 参数仅为兼容旧调用方，非 default 值一律映射到 default。
    无记录返回 {}。"""
    with _config_lock:
        return _load_config_any()


def save_user_config(user, cfg):
    """保存（覆盖）唯一配置。user 参数仅为兼容。
    数据库是唯一存储，本函数不再产生任何文件写。"""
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


def _migrate_legacy_user_config_table():
    """一次性迁移：把远古版本遗留的 user_config 表内容并入当前配置存储后删表。

    历史沿革：user_config 表 → config.json → app_config 表。这里仍从 user_config
    挖数据，落点直接是库内配置。全新库无该表则直接跳过。
    """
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
            current = _load_config_any()
            # 库内已有配置时以库为准：只补空，不覆盖用户当前设置。
            for uname, cj in rows:
                if uname != DEFAULT_USER:
                    continue
                try:
                    cfg = json.loads(cj)
                except Exception:
                    cfg = None
                if isinstance(cfg, dict) and cfg:
                    for k, v in cfg.items():
                        current.setdefault(k, v)
            _write_config_db(current, _CONFIG_TABLE)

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


# ----------------------- 下载历史（user 参数仅为兼容，恒为 default）-----------------------
def load_history(user=DEFAULT_USER, limit=None, offset=0, uid=None, order="asc", keyword=None):
    """返回下载历史。

    参数说明（全部可选，默认行为与旧调用完全一致）：
      limit/offset  分页（None = 不限制，用于兼容旧的全量调用）
      uid           只取某个 UP 主（up_uid）的记录
      order         "asc" 按入库顺序（旧行为），"desc" 按时间倒序（列表页用）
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

    去重双保险：先 SELECT 预判（快，且老库没有唯一索引时仍有效），
    再靠 INSERT OR IGNORE 让 uq_dyid / uq_bvid 唯一索引兜底并发写入。
    user 参数保留兼容，调用方统一传 "default"。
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
    """查重：data-dyid 或 bvid 任一命中即已下载（空值不参与匹配）。user 参数保留兼容。"""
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
                     str(item.get("up_uid") or ""), str(item.get("up_name") or "")))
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
            for did, bv, title, up_uid, up_name in rows:
                if (did and did in existing_d) or (bv and bv in existing_b):
                    dup += 1
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO downloads "
                    "(data_dyid,bvid,title,up_uid,up_name,time,created_at,user) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (did, bv, title, up_uid, up_name, now_str, now_ts, user),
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
    """读取单份配置并按旧格式返回 {"default": cfg}，供同步扫描收集下载目录。"""
    with _config_lock:
        return {"default": load_user_config(DEFAULT_USER)}


# ----------------------- 网盘同步配置（原 sync.json） -----------------------
def load_sync_config():
    """读网盘同步配置。库内为空时返回 None（区别于「空配置」的 {}），
    由调用方决定回落内置默认值。"""
    cfg = _read_config_db(_SYNC_TABLE)
    if cfg is not None:
        return cfg
    return None


def _import_legacy_sync_file():
    """一次性导入历史遗留的 sync.json，成功后删除该文件。

    与配置导入同样的保守策略：只有确认已完整入库才删文件；库内已有同步
    设置时该文件视为旧版残留，直接清掉（否则手改它会有"看起来生效"的错觉）。
    """
    path = os.environ.get("SYNC_CONFIG_PATH") or os.path.join(BASE_DIR, "sync.json")
    if not os.path.isfile(path):
        return False
    try:
        if _read_config_db(_SYNC_TABLE) is not None:
            _discard_legacy_file(path, "同步设置已在数据库内，此文件为旧版残留")
            return False
        text = _read_legacy_text(path)
        if text is None:
            print(f"[警告] 读不了 sync.json，跳过导入。请检查文件权限：{path}")
            return False
        if not text.strip():
            _discard_legacy_file(path, "空文件，无可导入内容")
            return False
        try:
            data = json.loads(text)
        except Exception as e:
            if _backup_broken_file(path):
                print(f"[警告] sync.json 无法解析（{e}），跳过入库；"
                      f"原文已备份到 {path}.corrupt")
            return False
        if not isinstance(data, dict) or not data:
            _discard_legacy_file(path, "旧版同步设置为空，无可导入内容")
            return False
        if not save_sync_config(data):
            print("[警告] sync.json 导入数据库失败，文件已保留，下次启动会重试。")
            return False
        back = _read_config_db(_SYNC_TABLE) or {}
        missing = [k for k in data if k not in back]
        if missing:
            print(f"[警告] sync.json 入库后校验不完整（缺少 {len(missing)} 项），文件已保留。")
            return True
        print(f"[迁移] 已把 sync.json 的 {len(data)} 项同步设置迁入数据库（sync_config 表）。")
        _discard_legacy_file(path, "已全部入库")
        return True
    except Exception as e:
        print(f"[警告] 处理 sync.json 时出错（{e}），文件已保留。")
        return False


def save_sync_config(cfg):
    """整份覆盖写网盘同步配置。返回是否成功。"""
    return _write_config_db(cfg or {}, _SYNC_TABLE)
