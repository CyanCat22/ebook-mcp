"""SQLite cache for WeRead shelf, reader metadata and chapter text."""
import json
import os
import sqlite3
import time
from pathlib import Path

import library


_DEFAULT_MAX_CHAPTERS = int(os.environ.get("EBOOK_MCP_WEREAD_CACHE_CHAPTERS", "300") or 300)


def _db_path():
    base = Path(library.STORE.dir) / "cache"
    base.mkdir(parents=True, exist_ok=True)
    return str(base / "weread_cache.sqlite3")


def _connect():
    con = sqlite3.connect(_db_path(), timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute(
        "CREATE TABLE IF NOT EXISTS shelf_cache ("
        "id INTEGER PRIMARY KEY CHECK(id=1), ts REAL, data TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS reader_cache ("
        "book_id TEXT PRIMARY KEY, ts REAL, data TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS chapter_cache ("
        "book_id TEXT, chapter_uid TEXT, ts REAL, last_used REAL, data TEXT, "
        "PRIMARY KEY(book_id, chapter_uid))"
    )
    return con


def get_shelf():
    try:
        con = _connect()
        try:
            row = con.execute("SELECT ts, data FROM shelf_cache WHERE id=1").fetchone()
        finally:
            con.close()
        if not row:
            return None
        data = json.loads(row[1])
        return {
            "ts": float(row[0] or 0),
            "books": data.get("books") or [],
            "progress": data.get("progress") or {},
            "groups": data.get("groups") or [],
            "book_groups": data.get("book_groups") or {},
        }
    except Exception:
        return None


def put_shelf(books, progress, ts=None, groups=None, book_groups=None):
    try:
        ts = float(ts if ts is not None else time.time())
        data = json.dumps({
            "books": books,
            "progress": progress,
            "groups": groups or [],
            "book_groups": book_groups or {},
        }, ensure_ascii=False, separators=(",", ":"))
        con = _connect()
        try:
            con.execute(
                "INSERT INTO shelf_cache(id, ts, data) VALUES(1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET ts=excluded.ts, data=excluded.data",
                (ts, data),
            )
            con.commit()
        finally:
            con.close()
        return True
    except Exception:
        return False


def get_reader(book_id):
    try:
        con = _connect()
        try:
            row = con.execute(
                "SELECT ts, data FROM reader_cache WHERE book_id=?", (str(book_id),)
            ).fetchone()
        finally:
            con.close()
        if not row:
            return None
        return {"ts": float(row[0] or 0), "data": json.loads(row[1])}
    except Exception:
        return None


def put_reader(book_id, payload, ts=None):
    try:
        ts = float(ts if ts is not None else time.time())
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        con = _connect()
        try:
            con.execute(
                "INSERT INTO reader_cache(book_id, ts, data) VALUES(?, ?, ?) "
                "ON CONFLICT(book_id) DO UPDATE SET ts=excluded.ts, data=excluded.data",
                (str(book_id), ts, data),
            )
            con.commit()
        finally:
            con.close()
        return True
    except Exception:
        return False


def get_chapter(book_id, chapter_uid):
    key_bid = str(book_id)
    key_uid = str(chapter_uid)
    try:
        con = _connect()
        try:
            row = con.execute(
                "SELECT data FROM chapter_cache WHERE book_id=? AND chapter_uid=?",
                (key_bid, key_uid),
            ).fetchone()
            if not row:
                return None
            data = json.loads(row[0])
            con.execute(
                "UPDATE chapter_cache SET last_used=? WHERE book_id=? AND chapter_uid=?",
                (time.time(), key_bid, key_uid),
            )
            con.commit()
        finally:
            con.close()
        if isinstance(data, dict):
            blocks = data.get("blocks")
            if isinstance(blocks, list):
                return [str(x) for x in blocks]
        return None
    except Exception:
        return None


def chapter_exists(book_id, chapter_uid):
    try:
        con = _connect()
        try:
            row = con.execute(
                "SELECT 1 FROM chapter_cache WHERE book_id=? AND chapter_uid=?",
                (str(book_id), str(chapter_uid)),
            ).fetchone()
        finally:
            con.close()
        return bool(row)
    except Exception:
        return False


def put_chapter(book_id, chapter_uid, blocks, max_entries=None):
    try:
        limit = int(max_entries or _DEFAULT_MAX_CHAPTERS)
        now = time.time()
        data = json.dumps({"blocks": blocks}, ensure_ascii=False, separators=(",", ":"))
        con = _connect()
        try:
            con.execute(
                "INSERT INTO chapter_cache(book_id, chapter_uid, ts, last_used, data) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(book_id, chapter_uid) DO UPDATE SET "
                "ts=excluded.ts, last_used=excluded.last_used, data=excluded.data",
                (str(book_id), str(chapter_uid), now, now, data),
            )
            con.execute(
                "DELETE FROM chapter_cache WHERE rowid NOT IN ("
                "SELECT rowid FROM chapter_cache ORDER BY last_used DESC LIMIT ?)",
                (limit,),
            )
            con.commit()
        finally:
            con.close()
        return True
    except Exception:
        return False


def clear_chapters():
    try:
        con = _connect()
        try:
            con.execute("DELETE FROM chapter_cache")
            con.commit()
        finally:
            con.close()
        return True
    except Exception:
        return False