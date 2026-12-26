"""Owner-only portal records. Observe the response of each official view, never replay it."""

import re
from datetime import datetime
from urllib.parse import urlsplit

from . import campus, mail, store

VIEWS = {
    "grades": ("grades", "Grades"),
    "messages": ("messages", "Messages"),
    "documents": ("ishurim", "StudentIshurim"),
}
READS = {
    "LanguageService/LanguagesList",
    "Service/CaptchaSettings",
    "Service/UserStatus",
    "Account/UserInfo",
    "Account/UserPreferences",
    "Account/UserMenu",
    "Account/StudentMsls",
    "Service/PortalsGlobalInfo",
    "Account/IsUserAuthenticated",
    "Service/SpecificPortalInfo",
    "Router/Get",
    *(name + "/Data" for _, name in VIEWS.values()),
}
SENSITIVE = re.compile(
    r"נתוני הזדהות|סיסמ[אה]|קוד (?:ה?אימות|כניסה|חד[־ -]?פעמי)|\b(?:otp|password|verification code)\b", re.I
)


def plain(value, limit=260):
    if value is None:
        return ""
    if type(value) not in (str, int, float):
        raise ValueError
    text = str(value)
    if re.search(r"<[a-zA-Z!/]", text):
        parser = mail.PlainText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    text = re.sub(r"https?://\S+", "[קישור בפורטל]", text, flags=re.I)
    text = re.sub(r"[\u202a-\u202e\u2066-\u2069\x00-\x08\x0b-\x1f]", "", text)
    text = "\n".join(" ".join(s.split()) for s in text.splitlines() if s.strip())
    if len(text) > limit:
        raise ValueError
    return text


def items(value):
    if not isinstance(value, list) or len(value) > 500 or not all(isinstance(x, dict) for x in value):
        raise ValueError
    return value


def grade(raw, label=None):
    value = plain(raw, 80)
    note = plain(label, 80)
    if value in ("-", "טרם נקבע ציון", "טרם פורסם", "אין ציון"):
        value = ""
    if note in ("-", "טרם נקבע ציון", "טרם פורסם", "אין ציון"):
        note = ""
    return " · ".join(dict.fromkeys(x for x in (value, note) if x)) or None


def extract(area, data):
    rows = []
    omitted = 0
    if area == "grades":
        for course in items(data["collapsedCourses"]["clientData"]):
            title = plain(course["krs_shm"])
            if not title:
                raise ValueError
            parts = []
            for sub in items(course.get("__body") or []):
                parts.append({"name": plain(sub["krs_shm"]), "grade": grade(sub.get("bhnzin"))})
            rows.append(
                dict(
                    course=title,
                    year=plain(course.get("krs_snl")),
                    semester=plain(course.get("sms")),
                    grade=grade(course["moed_1_zin"], course.get("moed_1_zin_mil")),
                    components=parts,
                )
            )
    elif area == "messages":
        for msg in items(data["messages"]):
            title, body = plain(msg["title"], 500), plain(msg["body"], 16000)
            restricted = bool(SENSITIVE.search(title + "\n" + body))
            if restricted:
                title, body = "הודעת הזדהות", ""
                omitted += 1
            stamp = datetime.fromisoformat(msg["date"])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=store.TZ)
            rows.append(dict(title=title, body=body, date=int(stamp.timestamp()), restricted=restricted))
        rows.sort(key=lambda x: x["date"], reverse=True)
    elif area == "documents":
        for letter in items(data["letters"]):
            name = plain(letter["shm"])
            if not name:
                raise ValueError
            if SENSITIVE.search(name):
                omitted += 1
                continue
            rows.append(dict(name=name, year=plain(letter.get("snl"))))
    else:
        raise ValueError
    return dict(rows=rows, omitted=omitted, checked=store.now())


def guard(route):
    req = route.request
    u = urlsplit(req.url)
    if u.scheme == "https" and u.netloc == "students.reidman.co.il":
        if u.path.startswith("/Portals/api/"):
            if req.method in ("GET", "POST") and u.path.removeprefix("/Portals/api/") in READS:
                return route.continue_()
        elif (
            req.method == "GET"
            and u.path.startswith("/Portals/")
            and req.resource_type not in ("image", "media")
        ):
            return route.continue_()
    return route.abort()


def collect(page):
    result = {}
    page.route("**/*", guard)
    try:
        for area, (part, service) in VIEWS.items():
            endpoint = campus.PORTAL + "/Portals/api/" + service + "/Data"
            try:
                with page.expect_response(
                    lambda r: r.url.partition("?")[0] == endpoint and r.request.method == "POST",
                    timeout=16000,
                ) as pending:
                    response = page.goto(
                        campus.ROOT + "/" + part, wait_until="domcontentloaded", timeout=16000
                    )
                reply = pending.value
                if (
                    not response
                    or not response.ok
                    or not reply.ok
                    or page.url.partition("?")[0] != campus.ROOT + "/" + part
                ):
                    raise ValueError
                campus.check_session(page)
                data = reply.json()
                if area == "messages":
                    tab = page.locator(".messages mat-button-toggle.mat-button-toggle-checked")
                    tab.wait_for(timeout=4500)
                    if "הודעות אישיות" not in tab.inner_text():
                        raise ValueError
                result[area] = extract(area, data)
            except Exception:
                # Optional screens cannot initiate login or suppress the schedule.
                result[area] = None
                if page.is_closed() or campus.login_prompt(page).is_visible():
                    break
    finally:
        if not page.is_closed():
            page.unroute("**/*", guard)
    return result
