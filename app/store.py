"""State for an invitation-only pilot. Provider secrets belong to the encrypted integration store."""

import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Jerusalem")
SCHEMA = """
CREATE TABLE IF NOT EXISTS account(
 id TEXT PRIMARY KEY, demo INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grant_key(
 digest TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES account ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('invite','session','schedule:read')),
 expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS event(
 account TEXT NOT NULL REFERENCES account ON DELETE CASCADE,
 id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
 start TEXT NOT NULL, end TEXT NOT NULL, location TEXT NOT NULL,
 source TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(account,id));
CREATE TABLE IF NOT EXISTS draft(
 account TEXT NOT NULL REFERENCES account ON DELETE CASCADE,
 id TEXT NOT NULL, category TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
 updated INTEGER NOT NULL, PRIMARY KEY(account,id));
"""


def now():
    return int(time.time())


def new_id():
    return secrets.token_hex(16)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def db():
    root = Path(os.getenv("DATA_DIR", ".private"))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "campus.sqlite3", timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    with db() as conn:
        conn.executescript(SCHEMA)
        cleanup(conn)


def cleanup(conn):
    conn.execute("DELETE FROM grant_key WHERE expires<=?", (now(),))
    conn.execute("DELETE FROM account WHERE demo=1 AND created<=?", (now() - 86400,))


def grant(conn, uid, kind, ttl):
    value = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO grant_key VALUES (?,?,?,?)", (digest(value), uid, kind, now() + ttl))
    return value


def create(conn, demo=False):
    uid = new_id()
    conn.execute("INSERT INTO account(id,demo,created) VALUES(?,?,?)", (uid, demo, now()))
    if demo:
        today = datetime.now(TZ).date()
        rows = [
            (0, 9, 90, "lesson", "יסודות האנטומיה", "בניין א׳ · חדר 12"),
            (0, 11, 120, "lesson", "צמחי מרפא", "הגן הלימודי"),
            (0, 15, 60, "lesson", "תרגול נשימה", "אולם תרגול"),
            (1, 10, 90, "lesson", "מבוא לתזונה", "בניין ב׳ · חדר 8"),
            (2, 12, 90, "exam", "פיזיולוגיה", "אולם 2"),
            (4, 9, 120, "lesson", "אתיקה מקצועית", "מפגש מקוון"),
            (7, 9, 90, "lesson", "יסודות האנטומיה", "בניין א׳ · חדר 12"),
            (8, 14, 120, "exam", "צמחי מרפא", "אולם 1"),
        ]
        for day, hour, length, kind, title, location in rows:
            start = datetime.combine(today + timedelta(days=day), datetime.min.time(), tzinfo=TZ).replace(
                hour=hour
            )
            add_event(conn, uid, kind, title, start, start + timedelta(minutes=length), location, "demo")
    return uid


def add_event(conn, uid, kind, title, start, end, location, source="manual"):
    eid = new_id()
    conn.execute(
        "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?)",
        (uid, eid, kind, title, start.isoformat(), end.isoformat(), location, source, "confirmed", 0),
    )
    return eid


def events(conn, uid):
    return [
        dict(row)
        for row in conn.execute(
            """SELECT id,kind,title,start,end,location,source,status,revision FROM event
           WHERE account=? ORDER BY start,id""",
            (uid,),
        )
    ]
