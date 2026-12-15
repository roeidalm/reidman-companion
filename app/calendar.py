"""iCalendar snapshot only. A download does not establish ongoing synchronization."""

from datetime import UTC, datetime


def escape(value):
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def fold(line):
    parts = [""]
    for c in line:
        if len((parts[-1] + c).encode("utf-8")) > 75:
            parts.append(" ")
        parts[-1] += c
    return "\r\n".join(parts)


def utc(value):
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def snapshot(items):
    stamp = utc(datetime.now(UTC))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Campus Companion//HE", "CALSCALE:GREGORIAN"]
    for row in items:
        prefix = {"exam": "מבחן", "lesson": "שיעור", "deadline": "הגשה"}[row["kind"]]
        if row["source"] == "demo":
            prefix = "[הדגמה] " + prefix
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{row['id']}@companion.invalid",
                "DTSTAMP:" + stamp,
                "DTSTART:" + utc(datetime.fromisoformat(row["start"])),
                *(["DTEND:" + utc(datetime.fromisoformat(row["end"]))] if row["end"] != row["start"] else []),
                "SEQUENCE:" + str(row["revision"]),
                "STATUS:" + row["status"].upper(),
                "CLASS:PRIVATE",
                "SUMMARY:" + prefix + " · " + escape(row["title"]),
                "LOCATION:" + escape(row["location"]),
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return "\r\n".join(map(fold, lines)) + "\r\n"
