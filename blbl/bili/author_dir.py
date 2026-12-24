# -*- coding: utf-8 -*-
"""按 UID 锁定作者首次昵称，保证作者目录在昵称变化后仍按 UID 匹配。

BLBLD 的文件夹模板使用 UpName-uid；UpName 必须保持首次记录值，
否则 UP 主改名后会按新昵称生成新目录，导致同一 UID 分裂成多个目录。
"""
from __future__ import annotations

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
                first = nick or "未知UP主"
                author_dir = first + "-" + uid
                conn.execute(
                    "INSERT INTO authors(uid,current_nickname,first_nickname,author_dir,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (uid, nick, first, author_dir, now, now),
                )
                conn.commit()
                return first
            first = str(row[2] or "").strip()
            current = str(row[1] or "").strip()
            if not first:
                first = str(row[3] or "").strip()
                suffix = "-" + uid
                if first.endswith(suffix):
                    first = first[:-len(suffix)].strip()
            if not first:
                first = current or nick or "未知UP主"
            if nick and nick != current:
                conn.execute(
                    "UPDATE authors SET current_nickname=?, first_nickname=?, author_dir=?, updated_at=? WHERE uid=?",
                    (nick, first, first + "-" + uid, now, uid),
                )
                conn.commit()
            return first
        finally:
            conn.close()


def seed_author(uid, first_nickname, current_nickname=None):
    """迁移时预置作者目录映射（已有记录不覆盖）。"""
    uid = str(uid or "").strip()
    first = str(first_nickname or "").strip()
    if not _valid_uid(uid) or not first:
        return ""
    now = time.time()
    current = str(current_nickname or first).strip()
    with db._db_lock:
        conn = db._connect()
        try:
            _ensure_table(conn)
            conn.execute(
                "INSERT OR IGNORE INTO authors(uid,current_nickname,first_nickname,author_dir,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (uid, current, first, first + "-" + uid, now, now),
            )
            conn.commit()
            return first
        finally:
            conn.close()


def backfill_from_history():
    """从下载历史补齐尚未写入 authors 的作者（取该 UID 最新历史昵称）。"""
    rows = []
    with db._db_lock:
        conn = db._connect()
        try:
            _ensure_table(conn)
            rows = conn.execute(
                "SELECT up_uid, up_name FROM downloads "
                "WHERE up_uid <> '' AND up_name <> '' ORDER BY created_at ASC, id ASC"
            ).fetchall()
        finally:
            conn.close()
    latest = {}
    for uid, name in rows:
        uid = str(uid or "").strip()
        name = str(name or "").strip()
        if uid and name:
            latest[uid] = name
    count = 0
    for uid, name in latest.items():
        if not _valid_uid(uid):
            continue
        with db._db_lock:
            conn = db._connect()
            try:
                _ensure_table(conn)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO authors(uid,current_nickname,first_nickname,author_dir,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (uid, name, name, name + "-" + uid, time.time(), time.time()),
                )
                conn.commit()
                count += cur.rowcount or 0
            finally:
                conn.close()
    return count
