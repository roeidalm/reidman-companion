"""Reconcile a missing portal link with a posted Moodle catalog entry."""

import re

from . import campus


def identity(button, title, rows):
    """Require a unique agreement between the rendered row and the student course list."""
    if not title:
        return {}
    fields = button.evaluate(r"""b=>{
        const row=b.closest('.item-header');
        if (!row) return [];
        return row.innerText.split('\n').map(t=>t.trim()).filter(t=>/^\d{4,8}-\d{1,3}$/.test(t));
    }""")
    if len(fields) != 1:
        return {}
    return matching_row(title, fields[0], rows)


def matching_row(title, label, rows):
    if not re.fullmatch(r"[0-9]{4,8}-[0-9]{1,3}", label):
        return {}
    code, group = label.split("-")
    matches = [
        r
        for r in rows
        if isinstance(r, dict)
        and r.get("krs_mis_kvuza") == label
        and " ".join(str(r.get("krs_shm", "")).split()) == title
    ]
    if len(matches) != 1:
        return {}
    year = str(matches[0].get("krs_snl", ""))
    if (
        not int(code)
        or not int(group)
        or str(matches[0].get("krs_mis", "")).lstrip("0") != code.lstrip("0")
        or not re.fullmatch(r"[א-ת]{3,5}", year)
    ):
        return {}
    return dict(code=code, group=group, year=year)


def matches(text, ref):
    # A catalog title can include a semester, or just a year, course and group.
    code, group = ref["code"].lstrip("0"), ref["group"].lstrip("0")
    key = re.compile(
        r"(?<![א-ת0-9_])"
        + re.escape(ref["year"])
        + r"_(?:[א-ת]_)?0*"
        + re.escape(code)
        + r"_0*"
        + re.escape(group)
        + r"(?![א-ת0-9_])"
    )
    return bool(key.search(text))


def search(home, ref):
    url = campus.MOODLE + "/course/search.php"
    if home.url.partition("?")[0] == campus.MOODLE + "/my/courses.php":
        # The course overview search only filters the already visible enrolments.
        home.goto(campus.MOODLE + "/my/", wait_until="domcontentloaded")
    home.locator('input[name="q"]:visible').first.wait_for(timeout=5500)
    inputs = home.locator('input[name="q"]:visible').evaluate_all(
        """ns=>ns.filter(n=>n.form?.method==='get').map(n=>n.form.action)"""
    )
    if url not in inputs:
        return "unverified", None
    term = ref["code"].lstrip("0") + "_" + ref["group"]
    rsp = home.goto(url + "?q=" + term, wait_until="domcontentloaded")
    if not rsp or not rsp.ok or home.url.partition("?")[0] != url:
        return "unverified", None
    main = home.locator("#region-main:visible").first
    main.wait_for(timeout=6500)
    candidates = main.locator('a[href*="/course/view.php"]:visible').evaluate_all(
        "ns=>ns.map(n=>[n.href,n.innerText])"
    )
    if not candidates or main.locator(".pagination:visible").count():
        return "unverified", None
    links = campus.course_ids([href for href, label in candidates if matches(label, ref)])
    if len(links) > 1:
        return "ambiguous", None
    if not links:
        return "no_match", None
    return "candidate", links[0]


def resolve(home, ref, courses):
    state, cid = search(home, ref)
    if not cid:
        return state
    if cid in courses:
        return "linked" if matches(courses[cid][2]["name"], ref) else "unverified"
    # Follow only an ID displayed in an exact catalog match. Never submit an enrolment.
    response = home.goto(campus.MOODLE + "/course/view.php?id=" + cid, wait_until="domcontentloaded")
    if home.url.partition("?")[0] == campus.MOODLE + "/enrol/index.php":
        return "needs_access"
    if not response or not response.ok or campus.course_ids([home.url]) != [cid]:
        return "unverified"
    if not home.locator(".course-content:visible,body.pagelayout-course:visible").count():
        return "unverified"
    summary = campus.course_summary(home, cid)
    if not matches(summary[2]["name"], ref):
        return "unverified"
    courses[cid] = summary
    return "linked"


def reconcile(home, missing, courses):
    outstanding = []
    for i, entry in enumerate(missing):
        state = "unverified"
        if "code" in entry and i < 5:
            try:
                state = resolve(home, entry, courses)
            except Exception:
                # Keep the portal registration on network failures. Never treat it as an empty course.
                state = "unverified"
        if state != "linked":
            outstanding.append(dict(entry, catalog_status=state))
    return outstanding


def public(entry):
    summary = {"position": entry["position"], "name": entry.get("row_name", "")}
    if "code" in entry:
        summary.update(
            source="portal",
            code=entry["code"],
            group=entry["group"],
            year=entry["year"],
            catalog_status=entry["catalog_status"],
            moodle_available=False,
        )
    return summary
