"""Offline browser regression check for the runtime image."""

import unittest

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
            for html in (notice * 3, normal + notice, '<input type="password">'):
                with self.assertRaises(campus.SignInRequired):
                    campus.exams(page)
            html = normal + notice.replace("עבר זמן רב", "מידע")
            self.assertEqual(campus.exams(page), ([], 0))
            status, html = 503, notice
            with self.assertRaises(ValueError):
                campus.exams(page)
            browser.close()


if __name__ == "__main__":
    unittest.main()
