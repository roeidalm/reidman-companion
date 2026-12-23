"""Private operator CLI. Google access stays in the connected calendar client."""

import json
import os
import re
import sys
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from . import store
from .ingest import parse

KINDS = {"lesson": "שיעור", "exam": "מבחן", "deadline": "הגשה"}
SOURCES = {
    "registration": "מערכת ההרשמה",
    "notice": "הודעת המכללה",
    "app": "אפליקציית המכללה",
    "portal": "פורטל הסטודנטים",
    "moodle": "Moodle",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_profile(
    account TEXT PRIMARY KEY REFERENCES account ON DELETE CASCADE, target TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS sync_link(
    account TEXT NOT NULL, id TEXT NOT NULL, logical TEXT NOT NULL, version TEXT NOT NULL,
    planned INTEGER NOT NULL, remote TEXT, previous TEXT, pending TEXT,
    PRIMARY KEY(account,id), UNIQUE(account,remote), UNIQUE(account,logical),
    FOREIGN KEY(account,id) REFERENCES event ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS sync_cancellation(
    account TEXT NOT NULL, id TEXT NOT NULL, evidence_version TEXT NOT NULL,
    PRIMARY KEY(account,id), FOREIGN KEY(account,id) REFERENCES sync_link ON DELETE CASCADE);
"""


def stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("missing offset")
    return dt.astimezone(store.TZ).isoformat()


def weekly(series):
    first, last = date.fromisoformat(series["first"]), date.fromisoformat(series["last"])
    if not 0 <= (last - first).days <= 370 or first.weekday() != last.weekday():
        raise ValueError("invalid weekly interval")
    day = first
    while day <= last:
        if day.isoformat() not in series.get("except", []):
            start, end = (
                datetime.combine(day, time.fromisoformat(series[k]), store.TZ) for k in ("start", "end")
            )
            yield dict(
                key=series["key"] + "/" + day.isoformat(),
                title=series["title"],
                start=start.isoformat(),
                end=end.isoformat(),
                location=series.get("location", ""),
                kind="lesson",
                source="registration",
                status="planned",
                version=series["version"],
            )
        day += timedelta(days=7)


def events(conn, uid):
    return [
        dict(r)
        for r in conn.execute(
            """SELECT * FROM event JOIN sync_link USING(account,id)
               LEFT JOIN sync_cancellation USING(account,id)
           WHERE account=? ORDER BY start,id""",
            (uid,),
        )
    ]


def receive(conn, uid, item):
    """One logical key survives moves, cancellations and changes of provider."""
    key, status, source = item["key"], item["status"], item["source"]
    version = datetime.fromisoformat(stamp(item["version"])).astimezone(UTC).isoformat()
    if not re.fullmatch(r"[\w:/.-]{1,150}", key) or source not in SOURCES:
        raise ValueError("unknown source or key")
    planned = status == "planned"
    cancel = status == "cancelled"
    if status not in ("planned", "confirmed", "cancelled", "reinstated") or planned != (
        source == "registration"
    ):
        raise ValueError("unsupported evidence")
    eid = store.digest(uid + "|" + key)[:32]
    old = conn.execute(
        "SELECT * FROM event JOIN sync_link USING(account,id) WHERE account=? AND id=?", (uid, eid)
    ).fetchone()
    if old:
        if (planned and not old["planned"]) or version < old["version"]:
            return "stale"
        if old["status"] == "cancelled" and status not in ("reinstated", "cancelled"):
            return "review"
    if cancel:
        if not old or item.get("explicit") is not True:
            return "review"
        item = dict(old)
    title = item["title"].strip()
    location = item.get("location", "").strip()
    kind = item["kind"]
    if kind not in KINDS or (planned and kind != "lesson"):
        raise ValueError("invalid event kind")
    if not title or max(len(title), len(location)) > 200 or re.search(r"[\x00-\x1f@]|://", title + location):
        raise ValueError("unsafe calendar text")
    start = stamp(item["start"])
    end = stamp(item.get("end", start))
    duration = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    if duration < timedelta() or (not duration and kind != "deadline"):
        raise ValueError("invalid duration")
    if planned:
        title += " (מתוכנן)"
    row = dict(
        account=uid,
        id=eid,
        title=title,
        kind=kind,
        start=start,
        end=end,
        location=location,
        status="cancelled" if cancel else "confirmed",
        source=source,
    )
    if old:
        same = all(old[k] == v for k, v in row.items())
        if version == old["version"]:
            return "unchanged" if same else "review"
        if old["pending"] or old["kind"] != kind:
            return "review"
    if (
        not cancel
        and conn.execute(
            """SELECT 1 FROM event WHERE account=? AND id!=? AND start=? AND status='confirmed'
           AND ((kind=? AND kind!='deadline') OR title=?)""",
            (uid, eid, start, kind, title),
        ).fetchone()
    ):
        return "review"
    conn.execute(
        """INSERT INTO event(account,id,kind,title,start,end,location,source,status,revision)
                    VALUES(:account,:id,:kind,:title,:start,:end,:location,:source,:status,0)
                    ON CONFLICT(account,id) DO UPDATE SET title=excluded.title,start=excluded.start,
                    end=excluded.end,location=excluded.location,source=excluded.source,status=excluded.status,
                    revision=event.revision+1""",
        row,
    )
    conn.execute(
        """INSERT INTO sync_link(account,id,logical,version,planned) VALUES(?,?,?,?,?)
                    ON CONFLICT(account,id) DO UPDATE SET version=excluded.version,planned=excluded.planned""",
        (uid, eid, key, version, planned),
    )
    if cancel:
        conn.execute("INSERT OR REPLACE INTO sync_cancellation VALUES(?,?,?)", (uid, eid, version))
    else:
        conn.execute("DELETE FROM sync_cancellation WHERE account=? AND id=?", (uid, eid))
    store.record_change(conn, uid, old, row)
    return "accepted"


def marker(row):
    return "[ReidmanSync-" + row["id"] + "]"


def payload(row):
    title = row["title"]
    if row["kind"] != "lesson":
        title = KINDS[row["kind"]] + " · " + title
    note = SOURCES[row["source"]]
    if row["planned"]:
        note += " · לפי דפוס שבועי, טרם אומת מול רשימת המפגשים."
    end = row["end"]
    if row["start"] == end:
        end = (datetime.fromisoformat(end) + timedelta(minutes=1)).isoformat()
        note += " · מועד ההגשה הוא שעת תחילת האירוע."
    return dict(
        title="רידמן · " + title,
        start_time=row["start"],
        end_time=end,
        location=row["location"],
        description=note + "\n" + marker(row),
        visibility="default",
        timezone_str=store.TZ.key,
    )


def fingerprint(body):
    return store.digest(json.dumps(body, sort_keys=True, ensure_ascii=False))


def observed(event):
    return dict(
        title=event["summary"],
        start_time=stamp(event["start"]),
        end_time=stamp(event["end"]),
        location=event.get("location") or "",
        description=event.get("description") or "",
        # Google can omit this field for events inheriting calendar visibility.
        visibility=event.get("visibility") or "default",
        timezone_str=store.TZ.key,
    )


def similar(row, event):
    if event.get("start_date") or not event.get("start") or stamp(event["start"]) != row["start"]:
        return False
    name = re.sub(r"[^\w]", "", event.get("summary") or "").casefold()
    term = re.sub(r"[^\w]", "", row["title"].removesuffix(" (מתוכנן)")).casefold()
    return bool(name and (("רידמן" in name and row["kind"] != "deadline") or term in name or name in term))


def compare(row, calendar, gone):
    tag, remote = marker(row), row["remote"]
    cancelled = row["status"] == "cancelled"
    if cancelled and row["evidence_version"] != row["version"]:
        return "review", None
    hits = [e for e in calendar if (remote and e["id"] == remote) or tag in (e.get("description") or "")]
    if len(hits) > 1:
        return "review", None
    if not hits:
        if remote:
            if cancelled and row["pending"] == "cancel" and remote in gone:
                return "removed", None
            return "review", None
        if row["pending"]:
            return "review", None
        if cancelled:
            return "unchanged", None
        if any(similar(row, e) for e in calendar):
            return "review", None
        return "create", None
    event = hits[0]
    if (
        tag not in (event.get("description") or "")
        or (remote and remote != event["id"])
        or event.get("recurring_event_id")
        or event.get("start_date")
        or event.get("locked")
        or event.get("status") == "cancelled"
        or not event.get("owned")
        or event.get("guests") is not False
        or not (remote or row["pending"] == "create")
    ):
        return "review", None
    actual = observed(event)
    if not cancelled and actual == payload(row):
        # A legacy event may already have been switched to default in Google.
        # Retire its private fingerprint so future manual edits stay protected.
        if row["pending"] or row["previous"] == fingerprint(dict(actual, visibility="private")):
            return "verified", event["id"]
        return "unchanged", event["id"]
    if row["pending"] or not remote or fingerprint(actual) != row["previous"]:
        return "review", None
    if cancelled:
        return "cancel", remote
    if any(e["id"] != remote and similar(row, e) for e in calendar):
        return "review", None
    return "update", remote


def reconcile(conn, uid, data, reserve=False):
    if data.get("complete") is not True:
        raise ValueError("incomplete calendar snapshot")
    result, counts = [], Counter()
    for row in events(conn, uid):
        action, remote = compare(row, data["calendar"], data.get("gone", []))
        counts[action] += 1
        args = (uid, row["id"])
        if action in ("verified", "removed"):
            conn.execute(
                """UPDATE sync_link SET remote=?,previous=?,pending=NULL WHERE account=? AND id=?""",
                (remote, fingerprint(payload(row)) if remote else None, *args),
            )
        elif action != "unchanged":
            job = dict(action=action, key=row["logical"], event_id=remote)
            if action in ("create", "update"):
                job["body"] = payload(row)
            if reserve and action != "review":
                conn.execute("UPDATE sync_link SET pending=? WHERE account=? AND id=?", (action, *args))
            result.append(job)
    return dict(counts=counts, jobs=result)


def execute(conn, command, data):
    target = store.digest(data["calendar_id"])
    if not data["calendar_id"] or data["calendar_id"] == "primary":
        raise ValueError("specific calendar required")
    conn.execute("BEGIN IMMEDIATE")
    if command == "init":
        if conn.execute("SELECT 1 FROM account").fetchone():
            raise ValueError("dedicated empty data directory required")
        conn.execute("INSERT INTO sync_profile VALUES(?,?)", (store.create(conn), target))
        return {"initialized": True}
    user = conn.execute(
        """SELECT account FROM sync_profile JOIN account ON account.id=sync_profile.account
                           WHERE active=1 AND demo=0 AND target=?""",
        (target,),
    ).fetchone()
    if not user:
        raise ValueError("wrong profile")
    uid = user[0]
    if command == "candidates":
        source, kind, content = data["source"], data["kind"], data["content"]
        if source not in ("moodle", "portal", "app") or kind not in KINDS or len(content.encode()) > 400_000:
            raise ValueError("invalid export")
        rows, skipped = parse(content, source, uid, kind)
        candidates = []
        for row in rows:
            row["key"] = "ical/" + row.pop("id")
            row["version"] = stamp(data["version"])
            candidates.append(row)
        return dict(candidates=candidates, skipped=skipped)
    if command == "receive":
        incoming = [item for series in data.get("series", []) for item in weekly(series)] + data.get(
            "items", []
        )
        counts, review = Counter(), []
        for item in incoming:
            state = receive(conn, uid, item)
            counts[state] += 1
            if state == "review":
                review.append(item["key"])
        if review:
            conn.rollback()
            return dict(rolled_back=True, review=review)
        return dict(counts=counts)
    if command == "list":
        return [
            dict(
                key=r["logical"],
                kind=r["kind"],
                source=r["source"],
                version=r["version"],
                status="planned" if r["planned"] else r["status"],
                event_id=r["remote"],
                pending=r["pending"],
                body=payload(r),
            )
            for r in events(conn, uid)
        ]
    if command in ("check", "reserve"):
        return reconcile(conn, uid, data, command == "reserve")
    raise ValueError("init, receive, candidates, list, check or reserve required")


def main():
    os.umask(0o077)
    root = Path(os.environ["DATA_DIR"])
    if not root.is_absolute() or root.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("choose private storage outside the source tree")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077:
        raise ValueError("private directory required")
    data = json.load(sys.stdin)
    store.init()
    with store.db() as conn:
        conn.executescript(SCHEMA)
        response = execute(conn, sys.argv[1], data)
    print(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        sys.exit("Invalid sync input or profile. No operation committed.")
