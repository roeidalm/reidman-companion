"""Translate dated course records into the existing per-owner calendar ledger."""

import re
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta

from . import store, sync

SCHEMA = """
CREATE TABLE IF NOT EXISTS academic_binding(
    account TEXT NOT NULL, origin TEXT NOT NULL, external TEXT NOT NULL, id TEXT NOT NULL,
    series TEXT NOT NULL, title_hash TEXT NOT NULL, location_hash TEXT NOT NULL,
    PRIMARY KEY(account,origin,external), UNIQUE(account,origin,id),
    FOREIGN KEY(account,id) REFERENCES sync_link ON DELETE CASCADE);
"""
MONTHS = "ינואר פברואר מרץ אפריל מאי יוני יולי אוגוסט ספטמבר אוקטובר נובמבר דצמבר".split()
DATE = re.compile(
    r"(\d{1,2})\s+ב?(" + "|".join(MONTHS) + r")\s+(\d{4}),?\s+(\d{1,2}):(\d{2})(?:\s*([AP]M))?", re.I
)
CANCEL = re.compile(r"^(?:בוטל|בוטלה|מבוטל|מבוטלת)(?:\s*[-:·]\s*|\s+)|\((?:בוטל|בוטלה|מבוטל|מבוטלת)\)$")


def instant(day, clock):
    value = datetime.combine(day, time.fromisoformat(clock), store.TZ)
    if value.astimezone(UTC).astimezone(store.TZ) != value:
        raise ValueError("invalid local time")
    return value.isoformat()


def record(source, key, series, kind, title, place, start, end, cancelled=False):
    return dict(
        source=source,
        external=store.digest(key),
        series=store.digest(series),
        kind=kind,
        title=" ".join(title.split()),
        location=" ".join(place.split()),
        start=start,
        end=end,
        status="cancelled" if cancelled else "confirmed",
    )


def lessons(weeks):
    """Use actual dated lessons. A term header, holiday or exam period is not a meeting."""
    groups = defaultdict(list)
    skipped = days_off = 0
    for sunday, entries in weeks:
        for card in entries:
            try:
                lines = [s.strip() for s in card["description"].splitlines() if s.strip()]
                if len(lines) == 1 and re.search(
                    "חג |תקופת בחינות|זכרון|זיכרון|שבועות|תשעה באב|ראש השנה|יום השואה|חופשה|חנוכה|עצמאות|יום כיפור|סוכות|יוהכ",
                    lines[0],
                ):
                    days_off += 1
                    continue
                if len(lines) not in (4, 5) or not re.fullmatch(r"\d{5,10}-\d{1,4}", lines[1]):
                    raise ValueError()
                title, course = lines[:2]
                place = lines[-2] if len(lines) == 5 else ""
                day = datetime.strptime(",".join(card["when"].split(",")[:3]), "%A, %B %d, %Y").date()
                if not sunday <= day < sunday + timedelta(days=7):
                    raise ValueError()
                hours = card["hours"]
                if hours != lines[-1] or not re.fullmatch(r"\d\d:\d\d-\d\d:\d\d", hours):
                    raise ValueError()
                a, b = hours.split("-")
                start, end = instant(day, a), instant(day, b)
                if end <= start:
                    raise ValueError()
                series = "schedule/" + course
                cancel = bool(CANCEL.search(title))
                if re.search("בוטל|מבוטל|נדחה|ביטול", title) and not cancel:
                    raise ValueError()
                groups[(series, day)].append((start, end, title, place, cancel))
            except (ValueError, TypeError, IndexError, KeyError, AttributeError):
                skipped += 1
    out = []
    for (series, day), group in groups.items():
        if len({item[0] for item in group}) != len(group):
            skipped += len(group)
            continue
        for index, (start, end, title, place, cancel) in enumerate(sorted(group)):
            key = f"{series}/{day}/{index}"
            out.append(record("portal", key, series, "lesson", title, place, start, end, cancel))
    return out, skipped, days_off


def due(value):
    match = DATE.search(" ".join(value.replace("\u200f", "").replace("\u200e", "").split()))
    if not match:
        raise ValueError()
    d, m, y, h, minute, am = match.groups()
    hour = int(h)
    if am:
        if not 1 <= hour <= 12:
            raise ValueError()
        hour = hour % 12 + (12 if am.upper() == "PM" else 0)
    return instant(date(int(y), MONTHS.index(m) + 1, int(d)), f"{hour:02d}:{minute}")


def activities(cards):
    result = []
    skipped = undated = 0
    for card in cards:
        try:
            label = card["dates"]
            closing = [
                s
                for s in label.splitlines()
                if re.search(
                    r"^\s*(מסתיים|סיום|נסגר|מועד הגשה|מועד אחרון להגשה|להגשה עד|מועד סיום|תאריך הגשה|תאריך סיום|due|closes)\s*:",
                    s,
                    re.I,
                )
            ]
            if not closing and not label.strip():
                undated += 1
                continue
            if len(closing) != 1 or not re.fullmatch(r"module-\d+", card["module"]):
                raise ValueError()
            at = due(closing[0])
            title = card["title"].splitlines()[0].strip()
            if not title:
                raise ValueError()
            key = "course/" + card["course"] + "/" + card["module"]
            result.append(
                record("moodle", key, key, "deadline", title, "", at, at, bool(CANCEL.search(title)))
            )
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            skipped += 1
    return result, skipped, undated


def examinations(items):
    """Accept only explicit dates and complete exam slots from the future list."""
    out = []
    skipped = 0
    for fields in items:
        try:
            kind = fields.get("סוג", "")
            is_due = "מטלה" in kind or "תאריך הגשה" in fields
            title = fields.get("שם קורס") or fields.get("שם שיעור") or fields.get("קורס") or fields["שם מטלה"]
            course = fields.get("קוד קורס") or fields.get("קוד שיעור") or fields.get("מספר קורס")
            attempt = fields.get("מועד") or fields.get("מועד בחינה")
            if (
                not course
                or not attempt
                or not title
                or not is_due
                and "בחינ" not in kind
                and "תאריך בחינה" not in fields
            ):
                raise ValueError()
            raw = fields.get("תאריך הגשה") or fields.get("תאריך בחינה") or fields["תאריך"]
            day = datetime.strptime(raw, "%d/%m/%Y").date()
            start = instant(day, fields.get("שעת הגשה") or fields.get("שעת התחלה") or fields["משעה"])
            end = start if is_due else instant(day, fields.get("שעת סיום") or fields["עד שעה"])
            cancel = fields.get("סטטוס", "") in {"בוטל", "בוטלה", "מבוטל", "מבוטלת"}
            if not is_due and end <= start:
                raise ValueError()
            key = "exam/" + course + "/" + attempt + "/" + (title if is_due else "exam")
            out.append(
                record(
                    "portal",
                    key,
                    key,
                    "deadline" if is_due else "exam",
                    title + " · " + attempt,
                    fields.get("חדר", ""),
                    start,
                    end,
                    cancel,
                )
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            skipped += 1
    return out, skipped


def apply(conn, uid, items, today, through, *, bootstrap=False, scope=("portal", "moodle")):
    """Bind only unique exact initial matches. Never infer cancellation from omission."""
    current = {r["id"]: r for r in sync.events(conn, uid)}
    bindings = {
        (r["origin"], r["external"]): dict(r)
        for r in conn.execute("SELECT * FROM academic_binding WHERE account=?", (uid,))
    }
    counts = Counter()
    occurrences = Counter((v["source"], v["external"]) for v in items)
    slots = Counter((v["kind"], v["start"]) for v in items if v["status"] == "confirmed")
    taken = {r["id"] for r in bindings.values()}
    missing = set()
    for key, link in bindings.items():
        prev = current[link["id"]]
        if (
            key[0] in scope
            and key not in occurrences
            and prev["status"] == "confirmed"
            and today.isoformat() <= prev["start"][:10] < through.isoformat()
        ):
            missing.add(link["series"])
            counts["review"] += 1
    for item in items:
        origin, external = item["source"], item["external"]
        key = origin, external
        link = bindings.get(key)
        prev = current[link["id"]] if link else None
        if occurrences[key] != 1 or (
            item["series"] in missing
            and (not prev or prev["start"] != item["start"] or prev["end"] != item["end"])
        ):
            counts["review"] += 1
            continue
        if not prev and slots[item["kind"], item["start"]] > 1:
            counts["review"] += 1
            continue
        if not prev and item["start"][:10] < today.isoformat():
            continue
        cancelled = item["status"] == "cancelled"
        if not prev:
            matches = [
                r
                for r in current.values()
                if r["status"] == "confirmed" and r["kind"] == item["kind"] and r["start"] == item["start"]
            ]
            if (
                cancelled
                or matches
                and (
                    not bootstrap
                    or len(matches) != 1
                    or matches[0]["source"] != origin
                    or matches[0]["end"] != item["end"]
                    or matches[0]["id"] in taken
                    or matches[0]["pending"]
                )
            ):
                counts["review"] += 1
                continue
            if matches:
                prev = matches[0]
        logical = prev["logical"] if prev else "academic/" + origin + "/" + external
        eid = prev["id"] if prev else store.digest(uid + "|" + logical)[:32]
        title_hash, place_hash = (store.digest(item[k]) for k in ("title", "location"))
        row = dict(item, key=logical, version=datetime.now(UTC).isoformat(), explicit=cancelled)
        if prev and (not link or title_hash == link["title_hash"]):
            row["title"] = prev["title"]
        if prev and (not link or place_hash == link["location_hash"]):
            row["location"] = prev["location"]
        if prev and all(prev[k] == row[k] for k in ("title", "start", "end", "location", "kind", "status")):
            counts["unchanged" if link else "linked"] += 1
            if link:
                continue
        else:
            if prev and (
                prev["pending"] or prev["status"] == "cancelled" or prev["start"][:10] < today.isoformat()
            ):
                counts["review"] += 1
                continue
            try:
                accepted = sync.receive(conn, uid, row) == "accepted"
            except ValueError:
                accepted = False
            if not accepted:
                counts["review"] += 1
                continue
            counts["cancel" if cancelled else "update" if prev else "create"] += 1
        conn.execute(
            """INSERT INTO academic_binding VALUES(?,?,?,?,?,?,?)
             ON CONFLICT(account,origin,external) DO UPDATE SET title_hash=excluded.title_hash,
             location_hash=excluded.location_hash""",
            (uid, origin, external, eid, item["series"], title_hash, place_hash),
        )
        taken.add(eid)
    return counts
