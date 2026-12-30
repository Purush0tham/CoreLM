"""Tiny SQLite layer: a key/value settings table plus append-only logs."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

from .config import DB_FILE, DEFAULTS

_lock = threading.RLock()
_db: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tuning_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL, finished REAL, state TEXT,
    depth TEXT, hardware TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, kind TEXT, text TEXT, extra TEXT);
CREATE TABLE IF NOT EXISTS request_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, role TEXT, level TEXT,
    ttft REAL, tps REAL, out_tokens INTEGER, in_tokens INTEGER, queued_s REAL);
"""


def db() -> sqlite3.Connection:
    global _db
    with _lock:
        if _db is None:
            _db = sqlite3.connect(DB_FILE, check_same_thread=False, isolation_level=None)
            _db.row_factory = sqlite3.Row
            _db.execute("PRAGMA journal_mode=WAL")
            _db.executescript(SCHEMA)
        return _db


def run(sql: str, args: tuple = ()) -> sqlite3.Cursor:
    with _lock:
        return db().execute(sql, args)


def rows(sql: str, args: tuple = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in db().execute(sql, args).fetchall()]


def setting(key: str) -> Any:
    r = rows("SELECT v FROM kv WHERE k=?", (key,))
    return json.loads(r[0]["v"]) if r else DEFAULTS.get(key)


def set_setting(key: str, value: Any) -> None:
    run("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, json.dumps(value)))


def all_settings() -> dict:
    out = dict(DEFAULTS)
    for r in rows("SELECT k, v FROM kv"):
        if r["k"] in DEFAULTS:
            out[r["k"]] = json.loads(r["v"])
    return out


def note(kind: str, text: str, **extra: Any) -> dict:
    at = time.time()
    run("INSERT INTO journal(at,kind,text,extra) VALUES(?,?,?,?)", (at, kind, text, json.dumps(extra)))
    return {"at": at, "kind": kind, "text": text, "extra": extra}


def journal(limit: int = 200) -> list[dict]:
    out = rows("SELECT at, kind, text, extra FROM journal ORDER BY id DESC LIMIT ?", (limit,))
    for r in out:
        r["extra"] = json.loads(r["extra"] or "{}")
    return out
