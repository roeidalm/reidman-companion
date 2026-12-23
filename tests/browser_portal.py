"""Offline browser regression check for the runtime image."""

import unittest
from unittest.mock import Mock

from playwright.sync_api import sync_playwright

from app import campus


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


if __name__ == "__main__":
    unittest.main()
