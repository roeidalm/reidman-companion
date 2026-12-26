"""Official student UI in a fresh server-side browser. No personal browser profile."""

import json
import re
import shutil
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from . import academic, store

PORTAL = "https://students.reidman.co.il"
ROOT = PORTAL + "/Portals/student"
MOODLE = "https://moodle.reidman.co.il"
EXAMS = "בחינות ומטלות עתידיות"
WEEK = "מערכת שבועית"
EXPIRED = re.compile(r"עבר\s+זמן\s+רב\s+מאז\s+השימוש\s+האחרון\s+במערכת[\s.,!…־-]*יש\s+להתחבר\s+מחדש")


class SignInRequired(Exception):
    pass


class InactivityNotice(SignInRequired):
    """The portal explicitly attributed the sign-in prompt to inactivity."""


def browser(engine):
    return engine.chromium.launch(executable_path=shutil.which("chromium-headless-shell"))


def fresh(browser, saved):
    ctx = browser.new_context(
        locale="he-IL",
        timezone_id=store.TZ.key,
        storage_state=saved.get("state"),
        accept_downloads=False,
        service_workers="block",
    )
    ctx.set_default_timeout(12500)
    ctx.set_default_navigation_timeout(30000)
    page = ctx.new_page()
    if saved.get("session"):
        page.add_init_script(
            """if (location.origin === "https://students.reidman.co.il" && !sessionStorage.length) {
            for(const [name,value] of Object.entries(JSON.parse("""
            + json.dumps(saved["session"])
            + """)))
                sessionStorage.setItem(name,value);
        }"""
        )
    return page


def inactivity_notice(page):
    return page.locator(".info-modal.system-modal:visible .body:visible").filter(has_text=EXPIRED)


def login_prompt(page):
    # The portal can keep the protected URL and render several identical inactivity notices.
    return page.locator("input[type=password]:visible").or_(inactivity_notice(page)).first


def check_session(page):
    if not page.url.startswith(ROOT + "/"):
        raise ValueError("unexpected college origin")
    if page.url.startswith(ROOT + "/login") or login_prompt(page).is_visible():
        if inactivity_notice(page).first.is_visible():
            raise InactivityNotice()
        raise SignInRequired()


def snapshot(page):
    check_session(page)
    state = page.context.storage_state()
    state["cookies"] = [v for v in state["cookies"] if v["domain"].lstrip(".") == urlsplit(PORTAL).hostname]
    state["origins"] = [v for v in state["origins"] if v["origin"] == PORTAL]
    return dict(state=state, session=page.evaluate("()=>JSON.stringify(sessionStorage)"))


def open_portal(page, part, landmark):
    response = page.goto(ROOT + "/" + part, wait_until="domcontentloaded")
    if not response or not response.ok:
        raise ValueError("portal unavailable")
    landmark.or_(login_prompt(page)).first.wait_for(timeout=25000)
    check_session(page)
    if page.url.split("?")[0] != ROOT + "/" + part or not landmark.first.is_visible():
        raise ValueError("unexpected college page")


def sign_in(page, credentials, ask, before_submit):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    response = page.goto(ROOT + "/login", wait_until="domcontentloaded")
    password = page.locator("input[type=password]:visible")
    password.wait_for(timeout=25000)
    if not response.ok or page.url != ROOT + "/login":
        raise SignInRequired()
    page.locator("input[type=text]:visible").fill(credentials["username"])
    password.fill(credentials["password"])
    if page.url != ROOT + "/login":
        raise SignInRequired()
    before_submit()
    page.get_by_role("button", name="כניסה", exact=True).click()
    signed = page.locator('a[href="/Portals/student/exams"]:visible')
    prompt = page.get_by_role("button", name="המשך", exact=True)
    try:
        prompt.or_(signed).first.wait_for(timeout=20000)
        if prompt.is_visible():
            if page.url != ROOT + "/login" or "הסיסמה נשלחה" not in page.locator("body").inner_text():
                raise SignInRequired()
            inputs = [x for x in page.locator("input[type=text]:visible").all() if not x.input_value()]
            if len(inputs) != 1:
                raise SignInRequired()
            code = ask()
            if not code or page.url != ROOT + "/login" or not prompt.is_visible():
                raise SignInRequired()
            inputs[0].fill(code)
            prompt.click()
        signed.first.wait_for(timeout=25000)
    except BrowserTimeout:
        raise SignInRequired() from None


def exams(page):
    open_portal(page, "exams", page.get_by_text(EXAMS, exact=True))
    empty = page.get_by_text("לא נמצאו נתונים", exact=True)
    tables = page.locator("table:visible")
    try:
        empty.or_(tables).first.wait_for(timeout=6000)
    except Exception:
        return [], 1
    if empty.count() and not tables.count():
        return [], 0
    rows = tables.evaluate_all("""tables=>tables.flatMap(t=>{
        const heads = Array.from(t.querySelectorAll('thead th'), e=>e.innerText.trim());
        return Array.from(t.querySelectorAll('tbody tr'),r=>Object.fromEntries(
            Array.from(r.cells,(c,i)=>[heads[i]||'',c.innerText.trim()])));
        })""")
    return academic.examinations(rows) if rows else ([], 1)


def schedule(page, today, n):
    tab = page.locator("[role=tab]").filter(has_text=WEEK)
    open_portal(page, "schedule", tab)
    tab.click()
    header = page.locator("table.k-scheduler-table:visible").nth(1)
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    weeks = []
    for i in range(n):
        day = sunday + timedelta(weeks=i)
        if i:
            page.locator("button:has(.fa-chevron-left):visible").click()
        first = day.strftime("%d/%m")
        header.filter(has_text=first).wait_for(timeout=8500)
        # Allow the scheduler to finish loading the selected week's grid.
        page.wait_for_timeout(1200)
        expected = [(day + timedelta(days=d)).strftime("%d/%m") for d in range(6)]
        dates = re.findall(r"\d{2}/\d{2}", header.inner_text())
        check_session(page)
        if dates != expected or page.locator("[role=dialog]:visible,.system-modal:visible").count():
            raise ValueError("unconfirmed calendar coverage")
        cards = page.locator(".k-event:visible").evaluate_all("""xs=>xs.map(x=>({
            when:x.getAttribute('aria-label'),description:x.querySelector('.description')?.innerText.trim(),
            hours:x.querySelector('.hours')?.innerText.trim()}))""")
        weeks.append((day, cards))
    return (*academic.lessons(weeks), sunday + timedelta(weeks=n))


def activities(m):
    if not m.url.startswith(MOODLE + "/course/view.php?"):
        raise ValueError("course unavailable")
    return m.locator("li.activity:visible").evaluate_all(r"""xs=>xs.filter(e=>
        /modtype_(quiz|assign|lesson|workshop|scorm)\b/.test(e.className)||!!e.querySelector('.activity-dates'))
        .map(e=>({module:e.id,title:e.querySelector('.activityname .instancename,.activityname')?.innerText.trim()||'',
                  type:e.className.match(/modtype_([a-z]+)\b/)?.[1]||'other',
                  href:e.querySelector('.activityname a[href]')?.href||'',
                  dates:e.querySelector('.activity-dates')?.innerText.trim()||''}))""")


def course_ids(links):
    out = []
    for link in links:
        url = urlsplit(link)
        if url.scheme != "https" or url.netloc != urlsplit(MOODLE).netloc or url.path != "/course/view.php":
            continue
        ids = parse_qs(url.query, keep_blank_values=True).get("id", [])
        if len(ids) == 1 and re.fullmatch(r"[1-9][0-9]{0,9}", ids[0]) and ids[0] not in out:
            out.append(ids[0])
    return out


def enrolled_courses(home, linked):
    """Use links displayed to this student. Never construct or probe an unlisted course ID."""
    from playwright.sync_api import TimeoutError as BrowserTimeout

    if not home.url.startswith(MOODLE + "/my/"):
        raise ValueError("unexpected dashboard")
    nav = home.locator("a[href*='/course/view.php']:visible")
    try:
        nav.first.wait_for(timeout=6000)
        home.wait_for_timeout(1300)
    except BrowserTimeout:
        pass
    ids = course_ids(nav.evaluate_all("xs => xs.map(x => x.href)"))
    initial = len(ids)
    overview = False
    if initial < linked:
        # Some Moodle themes include only a subset in the dashboard navigation.
        link = home.locator("a[href*='/my/courses.php']:visible")
        if MOODLE + "/my/courses.php" in link.evaluate_all("xs => xs.map(x => x.href)"):
            try:
                rsp = home.goto(MOODLE + "/my/courses.php", wait_until="domcontentloaded")
                if rsp and rsp.ok and home.url.split("?")[0] == MOODLE + "/my/courses.php":
                    cards = home.locator("#region-main a[href*='/course/view.php']:visible")
                    cards.first.wait_for(timeout=8500)
                    added = course_ids(cards.evaluate_all("xs => xs.map(x => x.href)"))
                    ids.extend(cid for cid in added if cid not in ids)
                    overview = True
            except BrowserTimeout:
                pass
    if not 1 <= len(ids) <= 70:
        raise ValueError("unexpected course count")
    return ids, dict(
        portal_links=linked,
        dashboard_courses=initial,
        overview_checked=overview,
        additional_courses=len(ids) - initial,
    )


def course_summary(tab, cid):
    """Collect only displayed course metadata and the dates supported by our parser."""
    heading = tab.locator("h1:visible").first
    name = heading.inner_text() if heading.count() else tab.title().split("|")[0]
    name = " ".join(name.split())[:160]
    if not name or "://" in name or "@" in name:
        name = "קורס Moodle"
    cards = [dict(card, course=cid) for card in activities(tab)]
    rows, issues, undated = academic.activities(cards)
    entry = dict(id=cid, name=name, deadlines=len(rows), undated=undated)
    for card in cards:
        if card["dates"].strip() or not re.fullmatch(r"module-\d+", card["module"]):
            continue
        kind = card["type"]
        title = " ".join(card["title"].split())[:160]
        activity = dict(
            kind=kind,
            title=title if title and "://" not in title and "@" not in title else "פעילות",
            module=card["module"],
            checked=False,
        )
        # Only open a displayed quiz information link. Launching a SCORM unit
        # or entering an attempt would change the student's activity.
        if kind == "quiz" and re.fullmatch(
            re.escape(MOODLE) + r"/mod/quiz/view\.php\?id=[1-9]\d{0,9}", card["href"]
        ):
            activity["_preview"] = card["href"]
        entry.setdefault("activities", []).append(activity)
    return rows, issues, entry


def review_undated(course, courses):
    """Inspect published date blocks. A time limit or open date is not a deadline."""
    checked = failed = recovered = 0
    for cid, (rows, _, entry) in courses.items():
        for item in list(entry.get("activities", [])):
            url = item.pop("_preview", None)
            if not url:
                continue
            if checked + failed >= 30:
                failed += 1
                continue
            try:
                rsp = course.goto(url, wait_until="domcontentloaded", timeout=12000)
                main = course.locator("#region-main:visible")
                if not rsp or not rsp.ok or course.url != url or main.count() != 1:
                    raise ValueError()
                labels = "\n".join(main.locator(".activity-dates:visible").all_inner_texts())
                if labels:
                    dates, issues, _ = academic.activities(
                        [dict(course=cid, module=item["module"], title=item["title"], dates=labels)]
                    )
                    if issues:
                        raise ValueError()
                    if dates:
                        rows.extend(dates)
                        entry["deadlines"] += len(dates)
                        entry["undated"] -= 1
                        entry["activities"].remove(item)
                        recovered += len(dates)
                item["checked"] = True
                checked += 1
                course.wait_for_timeout(350)
            except Exception:
                failed += 1
    return dict(
        quiz_checked=checked,
        preview_failed=failed,
        recovered_dates=recovered,
        scorm_undated=sum(
            a["kind"] == "scorm" for _, _, entry in courses.values() for a in entry.get("activities", [])
        ),
    )


def read_course(tab, courses, expected=None):
    dest = urlsplit(tab.url)
    if dest.scheme != "https" or dest.netloc != urlsplit(MOODLE).netloc:
        return "unknown"
    if dest.path == "/enrol/index.php":
        return "enrolment"
    if (
        dest.path == "/local/ws_rashim/login.php"
        and tab.get_by_text(re.compile(r"\bcourse\s+not\s+found\b", re.I)).first.is_visible()
    ):
        return "missing"
    if dest.path.startswith("/login/"):
        return "login"
    ids = course_ids([tab.url])
    if not ids or (expected and ids != [expected]):
        return "other"
    cid = ids[0]
    if cid in courses:
        return "duplicate"
    if not tab.locator("#page-course-view-topics, #region-main, .course-content").count():
        return "unreadable"
    courses[cid] = course_summary(tab, cid)
    return "read"


def course_row_name(button):
    # The outer r-collapse contains every course. Only the row owning this
    # button can supply its title. Fall back to the button position on drift.
    labels = button.evaluate("""b=>Array.from(
        b.closest('.item-header')?.querySelectorAll('.fields .primaries .field.first .value-content') || []
    ).filter(x=>x.getClientRects().length).map(x=>x.innerText)""")
    if len(labels) != 1:
        return ""
    name = " ".join(labels[0].split())[:160]
    return name if not re.search(r"@|://|\d{7}", name) else ""


def linked_courses(page, links, count, courses, missing_links, registrations=()):
    from . import course_links

    """Resolve a discrepancy through the portal's own Moodle navigation buttons."""
    from playwright.sync_api import Error
    from playwright.sync_api import TimeoutError as BrowserTimeout

    results = Counter()
    for i in range(count):
        check_session(page)
        if links.count() != count:
            break
        button = links.nth(i)
        if " ".join(button.inner_text().lower().split()) != "לאתר moodle":
            continue
        try:
            with page.expect_popup(timeout=10000) as popup:
                button.click()
            tab = popup.value
        except Error:
            break
        try:
            try:
                tab.wait_for_url(MOODLE + "/course/view.php?**", wait_until="domcontentloaded", timeout=7500)
            except BrowserTimeout:
                pass
            outcome = read_course(tab, courses)
            results[outcome] += 1
            if outcome == "missing":
                title = course_row_name(button)
                missing_links.append(
                    dict(
                        position=i + 1, row_name=title, **course_links.identity(button, title, registrations)
                    )
                )
            if outcome in ("unknown", "login"):
                break
        except Error:
            break
        finally:
            tab.close()
        page.wait_for_timeout(600)
    return results


def moodle(page, *, recheck=False):
    from . import course_links

    connect = page.get_by_role("button", name="moodle", exact=True)
    responses = []

    def posted(reply):
        if reply.url.partition("?")[0] == PORTAL + "/Portals/api/StudentCourses/Data" and reply.ok:
            responses.append(reply)

    page.on("response", posted)
    links = page.locator("button:visible").filter(has_text="לאתר moodle")
    try:
        open_portal(page, "courses", connect)
        links.first.wait_for()
    finally:
        page.remove_listener("response", posted)
    registrations = []
    if len(responses) == 1:
        try:
            posted_rows = responses[0].json()["courses"]["clientData"]
            if isinstance(posted_rows, list):
                registrations = posted_rows
        except Exception:
            pass
    linked = links.count()
    with page.expect_popup(timeout=18000) as popup:
        connect.click()
    home = popup.value
    home.wait_for_url(MOODLE + "/my/**", wait_until="domcontentloaded", timeout=22000)
    ids, metrics = enrolled_courses(home, linked)
    courses = {}
    outcomes = Counter()
    missing_links = []
    # Read the courses directly from the portal when the dashboard is missing
    # links. Skip a second fetch of every course already read through a popup.
    if (len(ids) < linked or recheck) and linked <= 15:
        outcomes = linked_courses(page, links, linked, courses, missing_links, registrations)
    direct = len(courses)
    before = len(missing_links)
    missing_links = course_links.reconcile(home, missing_links, courses)
    recovered = before - len(missing_links)
    home.close()
    course = page.context.new_page()
    for cid in ids:
        if cid in courses:
            continue
        rsp = course.goto(MOODLE + "/course/view.php?id=" + cid, wait_until="domcontentloaded")
        if rsp and rsp.ok:
            read_course(course, courses, expected=cid)
        course.wait_for_timeout(400)
    details = review_undated(course, courses)
    missing_dashboard = len(set(ids) - courses.keys())
    unresolved = (
        max(0, linked - direct - outcomes["duplicate"] - recovered)
        if outcomes
        else max(0, linked - len(courses))
    )
    gap = max(unresolved, missing_dashboard)
    rows = [row for items, _, _ in courses.values() for row in items]
    missing = sum(issues for _, issues, _ in courses.values())
    directory = [entry for _, _, entry in courses.values()]
    return (
        rows,
        missing + gap + details["preview_failed"],
        dict(
            metrics,
            **details,
            missing_links=missing_links,
            missing_courses=len(missing_links),
            catalog_recovered=recovered,
            portal_only=sum("code" in link for link in missing_links),
            courses=len(courses),
            gap=gap,
            directory=directory,
            undated=sum(entry["undated"] for entry in directory),
            direct_courses=direct,
            duplicate_links=outcomes["duplicate"],
            enrolment_links=outcomes["enrolment"],
            login_links=outcomes["login"],
            other_links=outcomes["other"],
            unreadable_links=outcomes["unreadable"],
        ),
    )


def scan(browser, session, full):
    today = datetime.now(store.TZ).date()
    page = fresh(browser, session)
    try:
        exams_list, exam_issues = exams(page)
        count = 44 if full else 3
        classes, issues, notices, through = schedule(page, today, count)
        result = dict(lessons=len(classes), exams=len(exams_list), weeks=count, notices=notices)
        rows = classes + exams_list
        if full:
            try:
                previous = session.get("coverage", {})
                dates, course_issues, metrics = moodle(
                    page, recheck=bool(previous.get("missing_courses") or previous.get("catalog_recovered"))
                )
                result.update(metrics, deadlines=len(dates), course_issues=course_issues)
                rows.extend(dates)
            except SignInRequired:
                raise
            except Exception:
                result.update(course_issues=1, course_failed=True)
        if wanted := session.get("_tracking"):
            from . import tickets

            result["_inbox"] = tickets.inbox(page, wanted)
        saved = snapshot(page)
        if session.get("_records"):
            from . import records

            try:
                result["_records"] = records.collect(page)
            except Exception:
                result["_records"] = {}
        return saved, rows, issues + exam_issues, today, through, result
    except SignInRequired:
        raise
    except Exception:
        # A session can expire while the scheduler is switching weeks.
        if not page.is_closed() and page.url.startswith(ROOT + "/"):
            check_session(page)
        raise
    finally:
        page.context.close()
