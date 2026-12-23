"""Preview and apply a bounded, user-provided iCalendar snapshot."""

import re
from datetime import UTC, datetime

from icalendar import Calendar

from .store import TZ, digest, record_change


def local(value):
    if not isinstance(value, datetime):
        raise ValueError("all-day event")
    if value.tzinfo is None:
        raise ValueError("timezone needed")
    return value.astimezone(TZ)


def course_kind(title):
    rules = {
        "deadline": r"\b(?:מועד הגשה|להגשה|הגשה|הגשת|להגיש עד|assignment due|due date|deadline)\b",
        "exam": r"\b(?:מבחן|בחינה|בוחן|exam|examination)\b",
        "lesson": r"\b(?:שיעור|הרצאה|מפגש|lecture|lesson)\b",
    }
    matches = [kind for kind, pattern in rules.items() if re.search(pattern, title, re.I)]
    if len(matches) != 1 or re.search(r"\b(?:נדחה|בוטל|הכנה|cancelled|postponed)\b", title, re.I):
        raise ValueError("unclear course event")
    return matches[0]


def parse(content, source, uid, kind, versions=False):
    raw = content.encode("utf-8")
    if not raw.lstrip().upper().startswith(b"BEGIN:VCALENDAR"):
        raise ValueError("file required")
    data = Calendar.from_ical(raw)
    rows = {}
    skipped = 0
    for item in data.walk("VEVENT"):
        try:
            if any(k in item for k in ("RRULE", "RDATE", "RECURRENCE-ID", "EXDATE")) or item.errors:
                raise ValueError("recurrence or malformed")
            key = str(item["UID"]).strip()
            title = str(item["SUMMARY"]).strip()
            resolved = course_kind(title) if kind == "auto" else kind
            place = str(item.get("LOCATION", "")).strip()
            if not key or not title or max(len(title), len(place)) > 200:
                raise ValueError("invalid fields")
            start = local(item.decoded("DTSTART"))
            if "DTEND" in item:
                end = local(item.decoded("DTEND"))
            elif "DURATION" in item:
                end = start + item.decoded("DURATION")
            else:
                end = start
            if end.astimezone(UTC) < start.astimezone(UTC) or (end == start and resolved != "deadline"):
                raise ValueError("missing or invalid end")
            status = str(item.get("STATUS", "CONFIRMED")).upper()
            if status not in ("CONFIRMED", "CANCELLED"):
                raise ValueError("unconfirmed")
            eid = digest(uid + "|" + source + "|" + key)[:32]
            if eid in rows:
                raise ValueError("duplicate within file")
            rows[eid] = {
                "id": eid,
                "title": title,
                "location": place,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "kind": resolved,
                "source": source,
                "status": status.lower(),
            }
            if versions and "LAST-MODIFIED" in item:
                try:
                    rows[eid]["modified"] = local(item.decoded("LAST-MODIFIED")).isoformat()
                except (ValueError, TypeError):
                    del rows[eid]
                    raise
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            skipped += 1
    return list(rows.values()), skipped


def apply(conn, uid, rows, commit):
    changes = []
    existing = [dict(r) for r in conn.execute("SELECT * FROM event WHERE account=?", (uid,))]
    for row in rows:
        old = next((r for r in existing if r["id"] == row["id"]), None)
        conflict = any(
            r["id"] != row["id"]
            and r["start"] == row["start"]
            and r["title"].casefold() == row["title"].casefold()
            and r["status"] == "confirmed"
            for r in existing
        )
        if old and all(old[k] == v for k, v in row.items()):
            action = "unchanged"
        elif conflict or (row["status"] == "cancelled" and not old):
            action = "review"
        else:
            action = "update" if old else "create"
            if commit:
                conn.execute(
                    """INSERT INTO event(account,id,kind,title,start,end,location,source,status,revision)
                   VALUES(:account,:id,:kind,:title,:start,:end,:location,:source,:status,0)
                   ON CONFLICT(account,id) DO UPDATE SET kind=excluded.kind,title=excluded.title,
                   start=excluded.start,end=excluded.end,location=excluded.location,
                   status=excluded.status,revision=event.revision+1""",
                    dict(row, account=uid),
                )
                record_change(conn, uid, old, row)
            if old:
                existing.remove(old)
            existing.append(row)
        changes.append({**row, "action": action})
    return changes
