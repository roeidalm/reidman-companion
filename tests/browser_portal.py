"""Offline browser regression check for the runtime image."""

import unittest
from pathlib import Path
from unittest.mock import Mock

from playwright.sync_api import sync_playwright

from app import campus, course_links, desk, store, tickets
from app.topics import TOPICS


class BrowserPortal(unittest.TestCase):
    def test_restore(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})

            def respond(route):
                route.fulfill(status=status, content_type="text/html; charset=utf-8", body=html)

            page.route("**/*", respond)
            status = 200
            notice = '<div class="system-modal info-modal"><div class="body">עבר זמן רב מאז השימוש האחרון במערכת. יש להתחבר מחדש</div></div>'
            normal = f"<h1>{campus.EXAMS}</h1><p>לא נמצאו נתונים</p>"
            for html in (notice * 3, normal + notice):
                with self.assertRaises(campus.InactivityNotice):
                    campus.exams(page)
            html = '<input type="password">'
            with self.assertRaises(campus.SignInRequired) as raised:
                campus.exams(page)
            self.assertNotIsInstance(raised.exception, campus.InactivityNotice)
            html = normal + notice.replace("עבר זמן רב", "מידע")
            self.assertEqual(campus.exams(page), ([], 0))
            status, html = 503, notice
            with self.assertRaises(ValueError):
                campus.exams(page)
            browser.close()

    def test_renewal_on_official_login_screen(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            for needs_code in (True, False):
                page = campus.fresh(browser, {})
                entry = '<input type="text"><input type="password"><button onclick="advance()">כניסה</button>'
                prompt = """<div>הסיסמה נשלחה</div><input type="text">
                    <button onclick="location.href='./exams'">המשך</button>"""
                success = '<a href="/Portals/student/exams">בחינות</a>'
                after = prompt if needs_code else success
                html = entry + "<script>function advance(){document.body.innerHTML=`" + after + "`}</script>"

                def respond(route):
                    body = html if route.request.url == campus.ROOT + "/login" else success
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

                page.route("**/*", respond)
                guard = Mock()
                answer = Mock(return_value="000000")
                campus.sign_in(page, dict(username="example", password="fictional"), answer, guard)
                guard.assert_called_once()
                self.assertEqual(answer.call_count, int(needs_code))
                self.assertTrue(page.get_by_text("בחינות").is_visible())
                page.context.close()
            browser.close()

    def test_enrolled_courses_use_only_visible_unique_links(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})

            def respond(route):
                main = '<a href="/course/view.php?id=3">Course</a>'
                if route.request.url.endswith("/my/"):
                    body = main + '<a href="/my/courses.php">My courses</a>'
                else:
                    body = (
                        '<div id="region-main">'
                        + main
                        + """
                        <a href="/course/view.php?id=4">Course</a>
                        <a href="/course/view.php?id=4&amp;section=1">Repeated</a>
                        <a href="/course/view.php?id=2" hidden>Hidden</a>
                        <a href="https://example.invalid/course/view.php?id=6">Other</a></div>"""
                    )
                route.fulfill(status=200, content_type="text/html", body=body)

            page.route("**/*", respond)
            page.goto(campus.MOODLE + "/my/")
            ids, summary = campus.enrolled_courses(page, 2)
            self.assertEqual(ids, ["3", "4"])
            self.assertEqual(summary["additional_courses"], 1)
            self.assertTrue(summary["overview_checked"])
            browser.close()

    def test_course_direct_links_and_enrolment_screen(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})

            def respond(route):
                html = """<main id="region-main"><h1>Example course</h1>
                    <ul><li id="module-1" class="activity modtype_assign">
                      <span class="activityname">One</span>
                    </li></ul></main>"""
                route.fulfill(status=200, content_type="text/html", body=html)

            page.route("**/*", respond)
            courses = {}
            page.goto(campus.MOODLE + "/course/view.php?id=17")
            self.assertEqual(campus.read_course(page, courses, expected="18"), "other")
            self.assertEqual(campus.read_course(page, courses), "read")
            self.assertEqual(campus.read_course(page, courses), "duplicate")
            page.goto(campus.MOODLE + "/enrol/index.php?id=18")
            self.assertEqual(campus.read_course(page, courses), "enrolment")
            page.goto("https://example.invalid/course/view.php?id=18")
            self.assertEqual(campus.read_course(page, courses), "unknown")
            self.assertEqual(list(courses), ["17"])
            self.assertEqual(courses["17"][2]["undated"], 1)
            self.assertEqual(courses["17"][2]["activities"][0]["title"], "One")
            browser.close()

    def test_missing_link_title_is_scoped_to_its_own_row(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = browser.new_page()
            page.set_content(
                "<r-collapse>"
                + "".join(
                    '<collapse-item><div class="item-header"><div class="fields">'
                    '<div class="primaries"><div class="field first">'
                    f'<span class="value-content">Subject {i}</span></div></div>'
                    '<div class="secondaries"><span class="value-content">Ignore</span>'
                    "<button>Open</button></div></div></div></collapse-item>"
                    for i in range(1, 11)
                )
                + "</r-collapse>"
            )
            button = page.locator("button").nth(7)
            self.assertEqual(campus.course_row_name(button), "Subject 8")
            page.locator(".primaries").nth(7).evaluate("el=>el.remove()")
            self.assertEqual(campus.course_row_name(button), "")
            browser.close()

    def test_missing_course_and_safe_deadline_previews(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            p = campus.fresh(browser, {})
            seen = []

            def respond(route):
                url = route.request.url
                if "login.php" in url:
                    body = "<main>Course not found (example)</main>"
                elif "course/view" in url:
                    body = (
                        '<main id="region-main">'
                        + "".join(
                            f'<li id="module-{i}" class="activity modtype_{kind}"><div class="activityname"><a href="/mod/{kind}/view.php?id={i}">Sample {i}</a></div></li>'
                            for i, kind in enumerate(["quiz", "scorm", "quiz"], 1)
                        )
                        + "</main>"
                    )
                else:
                    seen.append(url)
                    dates = (
                        '<div class="activity-dates">סיום: 2 במאי 2032, 15:00</div>'
                        if url.endswith("=3")
                        else ""
                    )
                    body = f'<main id="region-main">{dates}<form action="startattempt.php"><button>Start</button></form></main>'
                route.fulfill(content_type="text/html; charset=utf-8", body=body)

            p.route("**/*", respond)
            courses = {}
            p.goto(campus.MOODLE + "/local/ws_rashim/login.php")
            self.assertEqual(campus.read_course(p, courses), "missing")
            p.goto(campus.MOODLE + "/course/view.php?id=12")
            self.assertEqual(campus.read_course(p, courses), "read")
            stats = campus.review_undated(p, courses)
            self.assertEqual([u.split("=")[-1] for u in seen], ["1", "3"])
            self.assertEqual(stats["recovered_dates"], 1)
            self.assertEqual(stats["scorm_undated"], 1)
            self.assertEqual(courses["12"][2]["undated"], 2)
            self.assertNotIn("_preview", str(courses))
            browser.close()

    def test_catalog_matches_year_course_and_group_before_reading(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})
            ref = dict(code="012345", group="3", year="תשצא")
            visits = []
            form = '<form method="get" action="/course/search.php"><input name="q"></form>'
            title = "Example (תשצא_ש_12345_3)"
            other = '<a href="/course/view.php?id=7">Example (תשצא_12345_30)</a><a href="/course/view.php?id=8">Example (תשצ_12345_3)</a>'
            link = '<a href="/course/view.php?id=9">' + title + "</a>"

            def respond(route):
                url = route.request.url.removeprefix(campus.MOODLE)
                visits.append(url)
                if url == "/my/":
                    html = form
                elif url == "/course/search.php?q=12345_3":
                    html = form + '<main id="region-main">' + results + "</main>"
                elif url == "/course/view.php?id=9":
                    if restricted:
                        # Playwright routes only the first request in a redirect chain.
                        html = """<script>history.replaceState(null,"","/enrol/index.php?id=9")</script>
                            <button>Enrol</button>"""
                    else:
                        html = '<main class="course-content"><h1>' + heading + "</h1></main>"
                else:
                    return route.abort()
                route.fulfill(body=html, content_type="text/html; charset=utf-8")

            page.context.route("**/*", respond)
            page.goto(campus.MOODLE + "/my/")
            courses = {}
            results = other
            self.assertEqual(course_links.resolve(page, ref, courses), "no_match")
            results = other + link + link.replace("id=9", "id=11")
            self.assertEqual(course_links.resolve(page, ref, courses), "ambiguous")
            self.assertFalse(any("view.php" in x for x in visits))
            results = other + link
            restricted = True
            self.assertEqual(course_links.resolve(page, ref, courses), "needs_access")
            restricted = False
            page.goto(campus.MOODLE + "/my/")
            heading = "Different (תשצא_12345_2)"
            self.assertEqual(course_links.resolve(page, ref, courses), "unverified")
            self.assertFalse(courses)
            heading = title
            page.goto(campus.MOODLE + "/my/")
            self.assertEqual(course_links.reconcile(page, [ref], courses), [])
            self.assertEqual(list(courses), ["9"])
            browser.close()

    def test_course_gap_reads_each_destination_once(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})
            viewed = []

            def respond(route):
                url = route.request.url
                if url == campus.ROOT + "/courses":
                    html = """<button onclick="window.open('https://moodle.reidman.co.il/my/')">moodle</button>"""
                    html += "".join(
                        f"""<button onclick="window.open('https://moodle.reidman.co.il/course/view.php?id={i}')">לאתר moodle</button>"""
                        for i in (3, 4)
                    )
                elif url == campus.MOODLE + "/my/":
                    html = '<a href="/course/view.php?id=3">Only one on dashboard</a>'
                else:
                    viewed.append(url)
                    html = '<main id="region-main"><h1>Course</h1></main>'
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

            page.context.route("**/*", respond)
            _, missing, metrics = campus.moodle(page)
            self.assertEqual(metrics["courses"], 2)
            self.assertEqual(metrics["direct_courses"], 2)
            self.assertEqual(metrics["gap"], 0)
            self.assertEqual(missing, 0)
            self.assertEqual(campus.course_ids(viewed), ["3", "4"])
            self.assertEqual(len([url for url in viewed if "view.php" in url]), 2)
            browser.close()

    def test_offline_ticket_submission_receipt_and_warnings(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})

            def respond(route):
                html = f"""<form id="teacher_ticket_form" method="post" onsubmit="event.preventDefault();
                     document.querySelector('output').hidden=false">
                     <a href="{desk.POLICY}">מדיניות הפרטיות</a>
                     <input type="hidden" name="form_fields[source]" value="6">
                     <select id="form-field-campus"><option>Example</option></select>
                     <select id="form-field-mainSubject"><option>תמיכה טכנית</option></select>
                     <select id="form-field-subSubject"><option>אפליקציה</option></select>
                     <textarea id="form-field-description" required></textarea>
                     <label for="form-field-fileUploadingField">PDF, jpg</label>
                     <input type="file" id="form-field-fileUploadingField" name="form_fields[fileUploadingField]" data-maxsize="2">
                     <button type="submit">שליחה</button>
                     <output class="elementor-message-success" hidden>מספר הפנייה: CASE-3456</output>
                     {"".join('<input required id="form-field-' + name + '">' for name in desk.IDENTITY)}
                     </form>"""
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

            page.context.route("**/*", respond)
            page.goto(desk.FORM)
            details = desk.inspect_form(page, "support:יישומון")
            self.assertEqual(details["url"], "https://land.reidman.co.il/service-ticket/?source=6")
            desk.fill(
                page,
                details,
                dict.fromkeys(desk.IDENTITY, "Example") | {"campus": "Example", "extras": {}},
                "Sample",
            )
            self.assertFalse(page.locator("output").is_visible())
            self.assertEqual(details["attachments"]["extensions"], ["pdf", "jpg"])
            desk.attach(page, dict(name="attachment.pdf", mimeType="application/pdf", buffer=b"%PDF-fiction"))
            source = page.locator('input[type="hidden"]')
            source.evaluate("e=>e.value='12'")
            with self.assertRaises(desk.FormChanged):
                desk.submit(page)
            source.evaluate("e=>{e.value='6';e.after(e.cloneNode())}")
            with self.assertRaises(desk.FormChanged):
                desk.submit(page)
            source.last.evaluate("e=>e.remove()")
            self.assertFalse(page.locator("output").is_visible())
            self.assertEqual(desk.submit(page), "CASE-3456")
            page.evaluate("document.body.prepend('A problem was detected')")
            with self.assertRaises(desk.FormChanged):
                desk.check_form(page)
            browser.close()

    def test_private_reply_from_reading_pane(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = campus.fresh(browser, {})

            def respond(route):
                title = "מענה לפנייה מספר TEST-345"
                html = f"""<div class="messages"><mat-button-toggle class="mat-button-toggle-checked">הודעות אישיות</mat-button-toggle>
                    <div class="list"><div class="item"><div class="message">
                    <div class="title">{title}</div>
                    <div class="title" onclick="document.querySelector('.view .body').innerText='More details'">{title}</div>
                    <div class="title" onclick="document.body.dataset.unrelated=1">Different subject</div></div></div></div>
                    <div class="view"><div class="title">{title}</div><div class="body">Sample answer</div></div></div>"""
                if route.request.url.endswith("/forumappeal"):
                    html = """<h2>בקשות שהוגשו</h2><div class="student-forum-appeal"><div class="list-wrapper">
                        <r-collapse>מספר פנייה TEST-345<br>סטטוס: בטיפול</r-collapse>
                        <r-collapse>מספר פנייה TEST-346<br>סטטוס: נסגרה</r-collapse></div></div>"""
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

            page.context.route("**/*", respond)
            records, errors = tickets.inbox(page, {"TEST-345": "key"})
            self.assertEqual(errors, 0)
            self.assertEqual(
                records,
                [
                    ("TEST-345", "portal", "processing", ""),
                    ("TEST-345", "messages", "answered", "Sample answer"),
                    ("TEST-345", "messages", "answered", "More details"),
                ],
            )
            self.assertIsNone(page.locator("body").get_attribute("data-unrelated"))
            browser.close()

    def test_companion_on_mobile(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.set_default_timeout(4000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            draft = dict(id="test", category="support", subject="Example", body="Body", state=None)
            review = dict(
                id="review",
                category="support:יישומון",
                subject="App",
                body="Example",
                state=None,
                can_prepare=True,
            )
            dispatches = []
            event = dict(
                id="lesson",
                title="Example",
                start="2032-07-04T09:00:00+03:00",
                end="2032-07-04T10:30:00+03:00",
                source="portal",
                status="confirmed",
                kind="lesson",
                location="",
            )
            change = dict(
                id="lesson", action="update", seen=100, start=event["start"], end=event["end"], moved=True
            )
            cloud = dict(
                portal=dict(status="ok", checked=100, next_check=1300), worker=dict(status="ok", checked=100)
            )
            home = dict(
                demo=False,
                events=[event],
                courses=[
                    dict(
                        id="17",
                        name="Example <mark>course</mark>",
                        deadlines=0,
                        undated=1,
                        activities=[
                            dict(
                                title="Question <mark>test</mark>",
                                kind="quiz",
                                module="module-1",
                                checked=True,
                            )
                        ],
                    )
                ],
                missing_links=[dict(position=2, name="Unresolved")],
                alerts=[dict(change, seq=7, source="calendar", title="Example", kind="lesson", unread=True)],
                cloud=cloud,
                changes=[change],
                drafts=[draft, review],
                topics=TOPICS,
                grants=[dict(id="managed", label="Reader", category="health", renewable=1, expires=300)],
                calendar_links={},
            )
            cloud["coverage"] = dict(gap=1, missing_courses=1, undated=1)
            devices = []
            page.add_init_script("""
                window.mockPushCount=0;
                Object.defineProperty(window,"Notification",{value:{
                    permission:"default",requestPermission:async()=>{window.mockPushCount++;return "granted"}
                }});
                Object.defineProperty(window,"PushManager",{value:{}});
                let subscription;
                const registration={pushManager:{
                    getSubscription:async()=>subscription,
                    subscribe:async options=>subscription={
                        options, endpoint:"https://companion.invalid/sample",
                        unsubscribe:async()=>{subscription=null}
                    }
                }};
                Object.defineProperty(navigator,"serviceWorker",{value:{
                    getRegistration:async()=>registration,register:async()=>registration,ready:Promise.resolve(registration)
                }});
            """)

            def respond(route):
                path = route.request.url.removeprefix("https://example.invalid/")
                if path in ("", "campus.js", "campus.css"):
                    route.fulfill(path=Path("ui") / (path or "index.html"))
                elif path.startswith("api/records/"):
                    area = path.split("/")[-1]
                    row = {
                        "grades": dict(course="ExampleCourse", year="Test", grade="0", components=[]),
                        "documents": dict(name="StudyForm", year="Test"),
                        "messages": dict(title="Message", date=100, body="<img src=bad> Test"),
                    }[area]
                    route.fulfill(json=dict(count=1, checked=100, status="ok", **{area: [row]}))
                elif path == "api/home":
                    route.fulfill(json=home)
                elif path == "api/alerts/read":
                    self.assertEqual(route.request.post_data_json, dict(through=7))
                    home["alerts"][0]["unread"] = False
                    route.fulfill(json={"ok": True})
                elif path == "api/alerts/devices":
                    route.fulfill(json={"devices": devices})
                elif path == "api/alerts/key":
                    route.fulfill(json={"key": "A" * 87})
                elif path == "api/alerts/device":
                    endpoint = route.request.post_data_json["endpoint"]
                    devices.append(dict(id=store.digest(endpoint), delayed=False))
                    route.fulfill(json={"ok": True})
                elif path == "api/alerts/remove":
                    devices.clear()
                    route.fulfill(json={"ok": True})
                elif path == "api/calendar/status":
                    route.fulfill(json=cloud)
                elif path == "api/drafts/review/prepare":
                    route.fulfill(
                        json=dict(
                            description="Example",
                            proof="mock",
                            form=dict(
                                topic="Support",
                                reason="App",
                                campuses=["Example"],
                                extras=[],
                                attachments=dict(extensions=["pdf"], max_bytes=desk.MAX_FILE),
                            ),
                        )
                    )
                elif path == "api/drafts/review/send":
                    dispatches.append(route.request.post_data_json)
                    review.update(
                        delivery="submitted",
                        state="submitted",
                        can_prepare=False,
                        reference="CASE-3456",
                        history=[
                            dict(source="messages", seen=100, body="<b>Sample reply</b>", state="answered")
                        ],
                    )
                    route.fulfill(json=dict(result="submitted"))
                elif path == "api/drafts/test/tracking":
                    draft.update(route.request.post_data_json)
                    route.fulfill(json={"ok": True})
                elif path == "api/drafts/review/email-preview":
                    route.fulfill(json=dict(reference="CASE-3456", body="Sample message", state=None))
                elif path == "api/drafts/review/reply":
                    payload = route.request.post_data_json
                    if payload["reference"] != review["reference"] or payload["channel"] != "phone":
                        route.fulfill(status=409, json={})
                        return
                    review["history"].insert(0, dict(source="manual-phone", seen=101, **payload))
                    review["state"] = payload["state"]
                    route.fulfill(json={"ok": True})
                elif path == "api/grants":
                    home["grants"] = [dict(id="example", expires=300, **route.request.post_data_json)]
                    route.fulfill(json=dict(token="display-once", endpoint="/api/agent/courses"))
                else:
                    route.fulfill(json=dict(ok=True, queued=True))

            page.route("**/*", respond)
            page.goto("https://example.invalid/")
            page.locator(".changes .update").wait_for()
            page.locator('[data-action="portal-check"]').click()
            self.assertEqual(page.locator("#unread").inner_text(), "1")
            page.locator('nav a[href="#alerts"]').click()
            page.locator(".changes .fresh").wait_for()
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            page.locator('[data-action="read"]').click()
            page.locator("#unread").wait_for(state="hidden")
            page.locator('[data-action="push-on"]').wait_for()
            self.assertEqual(page.evaluate("window.mockPushCount"), 0)
            page.locator('[data-action="push-on"]').click()
            page.locator('[data-action="push-off"]').click()
            page.locator('[data-action="push-on"]').wait_for()
            self.assertEqual(page.evaluate("window.mockPushCount"), 1)
            self.assertFalse(devices)
            page.locator('nav a[href="#services"]').click()
            for area in ("grades", "documents", "messages"):
                page.locator('[data-area="' + area + '"]').click()
                page.locator("dialog .record").wait_for()
                if area == "messages":
                    page.locator("dialog summary").click()
                    self.assertEqual(page.locator(".record-text").inner_text(), "<img src=bad> Test")
                    self.assertEqual(page.locator("dialog img").count(), 0)
                if area == "grades":
                    self.assertEqual(page.locator("dialog .tag").inner_text(), "0")
                self.assertTrue(
                    page.evaluate(
                        "document.querySelector('dialog').scrollWidth<=document.querySelector('dialog').clientWidth"
                    )
                )
                page.locator(".close").click()
                page.locator("dialog .record").wait_for(state="detached")
            page.get_by_text("Unresolved", exact=True).wait_for()
            page.locator(".directory summary").click()
            page.get_by_text("Question <mark>test</mark>", exact=False).wait_for()
            self.assertEqual(
                page.locator(".directory .list > a").get_attribute("href"),
                campus.MOODLE + "/course/view.php?id=17",
            )
            self.assertEqual(page.locator(".directory mark").count(), 0)
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            page.locator('nav a[href="#drafts"]').click()
            page.locator('[data-draft="review"]').click()
            self.assertEqual(page.locator("#draft a").get_attribute("href"), desk.FORM)
            page.locator('[data-action="prepare-ticket"]').click()
            form = page.locator("#send-ticket")
            for name, value in dict(
                firstName="Sample", lastName="User", email="sample@companion.invalid", phone="03" + "1" * 7
            ).items():
                form.locator(f"[name={name}]").fill(value)
            form.locator("select").select_option(label="Example")
            form.locator("button").click()
            self.assertFalse(dispatches)
            file = dict(name="private.pdf", mimeType="application/pdf", buffer=b"%PDF-sample")
            form.locator("input[type=file]").set_input_files(file)
            form.locator("[name=approveFile]").check()
            form.locator("[name=consent]").check()
            form.locator("input[type=file]").set_input_files(dict(file, name="replacement.pdf"))
            self.assertFalse(form.locator("[name=approveFile]").is_checked())
            self.assertFalse(form.locator("[name=consent]").is_checked())
            form.locator("[name=consent]").check()
            form.locator("button").click()
            self.assertFalse(dispatches)
            form.locator("[name=approveFile]").check()
            form.locator("button").click()
            page.get_by_text("CASE-3456", exact=True).wait_for()
            self.assertEqual(len(dispatches), 1)
            self.assertTrue(dispatches[0]["consent"])
            self.assertTrue(dispatches[0]["attachment"]["confirmed"])
            self.assertNotIn("replacement.pdf", str(dispatches))
            self.assertEqual(page.locator(".reply .ticket-content").inner_text(), "<b>Sample reply</b>")
            self.assertFalse(page.locator(".reply .ticket-content b").count())
            page.locator('[data-action="record-reply"]').click()
            reply = page.locator("#record-reply")
            reply.locator("summary").click()
            reply.locator("#email-file").set_input_files(
                dict(name="sample.eml", mimeType="message/rfc822", buffer=b"sample")
            )
            reply.locator('[data-action="email-preview"]').click()
            reply.locator("summary").wait_for(state="detached")
            self.assertEqual(reply.locator("textarea").input_value(), "Sample message")
            self.assertEqual(reply.locator("[name=channel]").input_value(), "email")
            self.assertEqual(len(dispatches), 1)
            page.locator(".close").click()
            page.locator('[data-action="record-reply"]').click()
            reply.locator("[name=channel]").select_option("phone")
            reply.locator("textarea").fill("<i>Example call</i>")
            reply.locator("button:not([type=button])").click()
            page.get_by_text("תיעוד ידני · טלפון", exact=True).wait_for()
            self.assertEqual(page.locator(".reply .ticket-content").first.inner_text(), "<i>Example call</i>")
            self.assertFalse(page.locator(".reply .ticket-content i").count())
            self.assertEqual(len(dispatches), 1)
            page.locator('[data-draft="test"]').click()
            page.locator("#tracking input").fill("sample")
            page.locator("#tracking button").first.click()
            page.locator("#draft input:disabled").wait_for(state="attached")
            page.locator('nav a[href="#connect"]').click()
            page.get_by_text("בדיקת הפורטל הבאה", exact=False).wait_for()
            page.get_by_text("חידוש אוטומטי מתעכב", exact=False).wait_for()
            page.get_by_role("button", name="ביטול גישה וחידוש").wait_for()
            page.locator("#grant input").fill("Sample")
            page.locator("#grant select[name=category]").select_option("courses")
            page.locator("#grant button").click()
            self.assertEqual(page.locator("dialog input").input_value(), "display-once")
            self.assertIn("/api/agent/courses", page.locator("dialog code").inner_text())
            page.locator(".close").click()
            page.locator("[data-revoke]").wait_for()
            self.assertEqual(errors, [])
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            browser.close()


if __name__ == "__main__":
    unittest.main()
