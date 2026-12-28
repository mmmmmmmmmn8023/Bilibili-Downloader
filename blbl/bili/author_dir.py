# -*- coding: utf-8 -*-
"""按 UID 锁定作者首次昵称，保证作者目录在昵称变化后仍按 UID 匹配。

BLBLD 的文件夹模板使用 UpName-uid；UpName 必须保持首次记录值，
否则 UP 主改名后会按新昵称生成新目录，导致同一 UID 分裂成多个目录。
"""
from __future__ import annotations

import math
import re
import time

from .. import db

_AUTHOR_DDL = """
CREATE TABLE IF NOT EXISTS authors (
    uid              TEXT PRIMARY KEY,
    current_nickname TEXT NOT NULL DEFAULT '',
    first_nickname   TEXT NOT NULL DEFAULT '',
    author_dir       TEXT NOT NULL DEFAULT '',
    created_at       REAL NOT NULL DEFAULT 0,
    updated_at       REAL NOT NULL DEFAULT 0
)
"""


def _ensure_table(conn):
    conn.execute(_AUTHOR_DDL)
    try:
        conn.commit()
    except Exception:
        pass


def _valid_uid(uid):
    return bool(re.fullmatch(r"\d{1,30}", str(uid or "").strip()))


def _usable_nickname(uid, nickname):
    """过滤 UID/占位文案/纯数字，避免把临时名永久锁成作者目录。"""
    n = str(nickname or "").strip()
    if not n or n == str(uid) or n in ("未知UP主", "未知用户", "未知作者", "-"):
        return ""
    if n.isdigit():
        return ""
    return n


def resolve_author_name(uid, nickname=""):
    """返回该 UID 锁定的首次昵称；第一次见到时写入当前昵称作为首次昵称。

    UID 无效时回退当前昵称（或 未知UP主），不创建作者记录。
    """
    uid = str(uid or "").strip()
    nick = str(nickname or "").strip()
    if not _valid_uid(uid):
        return nick or "未知UP主"
    now = time.time()
    with db._db_lock:
        conn = db._connect()
        try:
            _ensure_table(conn)
            row = conn.execute(
                "SELECT uid,current_nickname,first_nickname,author_dir FROM authors WHERE uid=?",
                (uid,),
            ).fetchone()
            if row is None:
                first = _usable_nickname(uid, nick)
                author_dir = (first + "-" + uid) if first else ""
                conn.execute(
                    "INSERT INTO authors(uid,current_nickname,first_nickname,author_dir,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (uid, nick, first, author_dir, now, now),
                )
                conn.commit()
                return first or nick or "未知UP主"
            first = str(row[2] or "").strip()
            current = str(row[1] or "").strip()
            if not _usable_nickname(uid, first):
                first = ""
            if not first:
                candidate = str(row[3] or "").strip()
                suffix = "-" + uid
                if candidate.endswith(suffix):
                    candidate = candidate[:-len(suffix)].strip()
                if _usable_nickname(uid, candidate):
                    first = candidate
            if not first and _usable_nickname(uid, nick):
                first = nick
            if not first and _usable_nickname(uid, current):
                first = current
            first_changed = first != str(row[2] or "").strip()
            if first_changed or (nick and nick != current):
                conn.execute(
                    "UPDATE authors SET current_nickname=?, first_nickname=?, author_dir=?, updated_at=? WHERE uid=?",
                    (nick or current, first, (first + "-" + uid) if first else "", now, uid),
                )
                conn.commit()
            return first or nick or "未知UP主"
        finally:
            conn.close()


def export_authors():
    """导出全部作者目录映射，供设置备份（手动导出与网盘自动备份）使用。"""
    with db._db_lock:
        conn = db._connect()
        try:
            _ensure_table(conn)
            rows = conn.execute(
                "SELECT uid,current_nickname,first_nickname,author_dir,created_at,updated_at "
                "FROM authors ORDER BY uid"
            ).fetchall()
            return [
                {
                    "uid": str(r[0] or ""),
                    "current_nickname": str(r[1] or ""),
                    "first_nickname": str(r[2] or ""),
                    "author_dir": str(r[3] or ""),
                    "created_at": float(r[4] or 0),
                    "updated_at": float(r[5] or 0),
                }
                for r in rows
            ]
        finally:
            conn.close()


def _backup_ts(value, default):
    if isinstance(value, bool):
        return default
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(ts) or ts < 0:
        return default
    return ts


def restore_authors(items):
    """按 uid upsert 恢复备份中的作者目录映射。

    备份中的 first_nickname / author_dir 原样保留；uid 非数字或字段类型不对的
    条目跳过，不算失败。返回 {"applied": n, "skipped": m}。
    """
    if not isinstance(items, list):
        return {"applied": 0, "skipped": 0}
    now = time.time()
    rows = []
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        uid = str(item.get("uid") or "").strip()
        if not _valid_uid(uid):
            skipped += 1
            continue
        vals = {}
        bad = False
        for key, default in (("current_nickname", None),
                             ("first_nickname", ""),
                             ("author_dir", "")):
            val = item.get(key, default)
            if key == "current_nickname" and val is None:
                val = item.get("first_nickname", "")
            if not isinstance(val, str):
                bad = True
                break
            vals[key] = val
        if bad:
            skipped += 1
            continue
        current = vals["current_nickname"]
        first = vals["first_nickname"]
        if not current and first:
            current = first
        rows.append((
            uid, current, first, vals["author_dir"],
            _backup_ts(item.get("created_at"), now),
            _backup_ts(item.get("updated_at"), now),
        ))
    if not rows:
        return {"applied": 0, "skipped": skipped}
    with db._db_lock:
        conn = db._connect()
        try:
            _ensure_table(conn)
            for row in rows:
                conn.execute(
                    "INSERT INTO authors(uid,current_nickname,first_nickname,author_dir,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(uid) DO UPDATE SET "
                    "current_nickname=excluded.current_nickname, "
                    "first_nickname=excluded.first_nickname, "
                    "author_dir=excluded.author_dir, "
                    "created_at=excluded.created_at, "
                    "updated_at=excluded.updated_at",
                    row,
                )
            conn.commit()
        finally:
            conn.close()
    return {"applied": len(rows), "skipped": skipped}
