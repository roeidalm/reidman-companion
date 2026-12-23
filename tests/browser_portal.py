"""Offline browser regression check for the runtime image."""

import unittest
from pathlib import Path
from unittest.mock import Mock

from playwright.sync_api import sync_playwright

from app import campus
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

    def test_companion_on_mobile(self):
        with sync_playwright() as engine:
            browser = campus.browser(engine)
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.set_default_timeout(4000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            draft = dict(id="test", category="support", subject="Example", body="Body", state=None)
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
                cloud=cloud,
                changes=[change],
                drafts=[draft],
                topics=TOPICS,
                grants=[],
                calendar_links={},
            )

            def respond(route):
                path = route.request.url.removeprefix("https://example.invalid/")
                if path in ("", "campus.js", "campus.css"):
                    route.fulfill(path=Path("ui") / (path or "index.html"))
                elif path == "api/home":
                    route.fulfill(json=home)
                elif path == "api/calendar/status":
                    route.fulfill(json=cloud)
                elif path == "api/drafts/test/tracking":
                    draft.update(route.request.post_data_json)
                    route.fulfill(json={"ok": True})
                elif path == "api/grants":
                    home["grants"] = [dict(id="example", expires=300, **route.request.post_data_json)]
                    route.fulfill(json=dict(token="display-once"))
                else:
                    route.fulfill(json=dict(ok=True, queued=True))

            page.route("**/*", respond)
            page.goto("https://example.invalid/")
            page.locator(".changes .update").wait_for()
            page.locator('[data-action="portal-check"]').click()
            page.locator('nav a[href="#drafts"]').click()
            page.locator("[data-draft]").click()
            page.locator("#tracking input").fill("sample")
            page.locator("#tracking button").first.click()
            page.locator("#draft input:disabled").wait_for(state="attached")
            page.locator('nav a[href="#connect"]').click()
            page.get_by_text("בדיקת הפורטל הבאה", exact=False).wait_for()
            page.locator("#grant input").fill("Sample")
            page.locator("#grant select[name=category]").select_option("exam")
            page.locator("#grant button").click()
            self.assertEqual(page.locator("dialog input").input_value(), "display-once")
            page.locator(".close").click()
            page.locator("[data-revoke]").wait_for()
            self.assertEqual(errors, [])
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            browser.close()


if __name__ == "__main__":
    unittest.main()
