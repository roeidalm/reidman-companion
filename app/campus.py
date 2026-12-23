"""Official student UI in a fresh server-side browser. No personal browser profile."""

import json
import re
import shutil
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


def moodle(page):
    connect = page.get_by_role("button", name="moodle", exact=True)
    open_portal(page, "courses", connect)
    links = page.locator("button:visible").filter(has_text="לאתר moodle")
    links.first.wait_for()
    linked = links.count()
    with page.expect_popup(timeout=18000) as popup:
        connect.click()
    home = popup.value
    home.wait_for_url(MOODLE + "/my/**", timeout=22000)
    ids, metrics = enrolled_courses(home, linked)
    course = page.context.new_page()
    cards = []
    checked = 0
    for cid in ids:
        rsp = course.goto(MOODLE + "/course/view.php?id=" + cid, wait_until="domcontentloaded")
        if not rsp or not rsp.ok or course_ids([course.url]) != [cid]:
            continue
        if not course.locator("#page-course-view-topics, #region-main, .course-content").count():
            continue
        checked += 1
        cards.extend(dict(card, course=cid) for card in activities(course))
        course.wait_for_timeout(400)
    rows, missing, undated = academic.activities(cards)
    gap = max(len(ids), linked) - checked
    return rows, missing + gap, dict(metrics, courses=checked, gap=gap, undated=undated)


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
                dates, course_issues, metrics = moodle(page)
                result.update(metrics, deadlines=len(dates), course_issues=course_issues)
                rows.extend(dates)
            except SignInRequired:
                raise
            except Exception:
                result.update(course_issues=1, course_failed=True)
        return snapshot(page), rows, issues + exam_issues, today, through, result
    except SignInRequired:
        raise
    except Exception:
        # A session can expire while the scheduler is switching weeks.
        if not page.is_closed() and page.url.startswith(ROOT + "/"):
            check_session(page)
        raise
    finally:
        page.context.close()
