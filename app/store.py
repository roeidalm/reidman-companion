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
CREATE TABLE IF NOT EXISTS ticket(
 account TEXT NOT NULL, id TEXT NOT NULL, reference TEXT NOT NULL, state TEXT NOT NULL,
 updated INTEGER NOT NULL, PRIMARY KEY(account,id),
 FOREIGN KEY(account,id) REFERENCES draft ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS dispatch(
 account TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL, started INTEGER NOT NULL,
 result TEXT NOT NULL, PRIMARY KEY(account,id),
 FOREIGN KEY(account,id) REFERENCES draft ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS ticket_update(
 seq INTEGER PRIMARY KEY, account TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
 source TEXT NOT NULL, seen INTEGER NOT NULL, payload BLOB NOT NULL,
 UNIQUE(account,id,digest), FOREIGN KEY(account,id) REFERENCES ticket ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS agent_policy(
 digest TEXT PRIMARY KEY REFERENCES grant_key ON DELETE CASCADE,
 label TEXT NOT NULL, category TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agent_connection(
 id TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES account ON DELETE CASCADE,
 client TEXT NOT NULL, category TEXT NOT NULL,
 digest TEXT NOT NULL UNIQUE, expires INTEGER NOT NULL,
 previous TEXT UNIQUE, previous_until INTEGER,
 UNIQUE(account,client,category));
CREATE TRIGGER IF NOT EXISTS stop_agent_connections AFTER UPDATE OF active ON account
 WHEN NEW.active=0 BEGIN DELETE FROM agent_connection WHERE account=NEW.id; END;
CREATE TABLE IF NOT EXISTS event_change(
 seq INTEGER PRIMARY KEY, account TEXT NOT NULL, id TEXT NOT NULL, seen INTEGER NOT NULL,
 action TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
 old_start TEXT, old_end TEXT, moved INTEGER NOT NULL, renamed INTEGER NOT NULL,
 FOREIGN KEY(account,id) REFERENCES event ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS change_history ON event_change(account,seq);
CREATE TABLE IF NOT EXISTS alert(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL REFERENCES account ON DELETE CASCADE,
 source TEXT NOT NULL, action TEXT NOT NULL, seen INTEGER NOT NULL,
 change_seq INTEGER REFERENCES event_change(seq) ON DELETE CASCADE, unread INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS alert_history ON alert(account,seq);
CREATE TABLE IF NOT EXISTS alert_state(
 account TEXT NOT NULL REFERENCES account ON DELETE CASCADE, source TEXT NOT NULL, status TEXT NOT NULL,
 PRIMARY KEY(account,source));
CREATE TABLE IF NOT EXISTS push_identity(
 account TEXT PRIMARY KEY REFERENCES account ON DELETE CASCADE, secret BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS push_device(
 digest TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES account ON DELETE CASCADE,
 endpoint BLOB NOT NULL, cursor INTEGER NOT NULL, retry INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0);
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


def record_change(conn, uid, old, row):
    """Record only accepted source updates, in the same transaction as the event."""
    if old and all(old[k] == row[k] for k in ("start", "end", "location", "title", "status", "kind")):
        return
    action = (
        "create"
        if not old
        else "cancel"
        if row["status"] == "cancelled"
        else ("restore" if old["status"] == "cancelled" else "update")
    )
    change = conn.execute(
        """INSERT INTO event_change(account,id,seen,action,start,end,old_start,old_end,moved,renamed)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            uid,
            row["id"],
            now(),
            action,
            row["start"],
            row["end"],
            old and old["start"],
            old and old["end"],
            bool(old and old["location"] != row["location"]),
            bool(old and old["title"] != row["title"]),
        ),
    )
    alert(conn, uid, "calendar", action, change.lastrowid)
    conn.execute(
        """DELETE FROM event_change WHERE account=? AND seq <=
        (SELECT seq FROM event_change WHERE account=? ORDER BY seq DESC LIMIT 1 OFFSET 100)""",
        (uid, uid),
    )


def alert(conn, uid, source, action, change_seq=None):
    conn.execute(
        "INSERT INTO alert(account,source,action,seen,change_seq) VALUES(?,?,?,?,?)",
        (uid, source, action, now(), change_seq),
    )
    conn.execute(
        """DELETE FROM alert WHERE account=? AND seq <= (
        SELECT seq FROM alert WHERE account=? ORDER BY seq DESC LIMIT 1 OFFSET 100)""",
        (uid, uid),
    )


def connection_alert(conn, uid, source, status):
    if source not in ("portal", "google", "moodle", "courses", "inbox") or status == "waiting":
        return
    row = conn.execute(
        "SELECT status FROM alert_state WHERE account=? AND source=?", (uid, source)
    ).fetchone()
    if row and row[0] == status:
        return
    conn.execute("INSERT OR REPLACE INTO alert_state VALUES(?,?,?)", (uid, source, status))
    if status in ("otp", "reauth", "error", "review"):
        alert(conn, uid, source, status)
    elif status == "ok" and row and row[0] in ("otp", "reauth", "error", "review"):
        alert(conn, uid, source, "restored")


def alerts(conn, uid):
    return [
        dict(r)
        for r in conn.execute(
            """SELECT a.seq,a.source,a.action,a.seen,a.unread,
        e.kind,e.title,c.start,c.end,c.old_start,c.old_end,c.moved,c.renamed FROM alert a
        LEFT JOIN event_change c ON c.seq=a.change_seq AND c.account=a.account
        LEFT JOIN event e ON e.id=c.id AND e.account=a.account
        WHERE a.account=? ORDER BY a.seq DESC LIMIT 100""",
            (uid,),
        )
    ]


def changes(conn, uid):
    return [
        dict(r)
        for r in conn.execute(
            """SELECT id,seen,action,start,end,old_start,old_end,moved,renamed
            FROM event_change WHERE account=? ORDER BY seq DESC LIMIT 30""",
            (uid,),
        )
    ]
