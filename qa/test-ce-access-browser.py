"""Render synthetic responses only, with no server, accounts or credentials."""
import os
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import ce_access_sessions as sessions

BASE = "http://127.0.0.1:8517"
HTML = f'''<body data-project-id="13" data-project-full-path="{sessions.ROUTE}">
    <h1 data-testid="project-name-content">archive</h1></body>'''


class RenderedAccess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        engine = sync_playwright().start()
        cls.addClassCleanup(engine.stop)
        cls.browser = engine.chromium.launch(executable_path=os.environ.get("CHROMIUM"),
                                             args=sessions.isolate(BASE))
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(service_workers="block")
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(1200)

    def test_exact_visible_project_or_confirmed_denial(self):
        for status, body, expected in (
                (200, HTML, (200, "dom")), (404, "absent", (404, "denied")),
                (200, HTML.replace("13", "42"), None),
                (200, HTML.replace(">archive", ">other"), None),
                (200, HTML.replace("<h1", "<h1 hidden"), None),
                (403, '<body data-project-id="13">denied</body>', None),
                (404, '<span hidden data-project-id="13"></span>', None),
                (404, f'<span hidden data-project-full-path="{sessions.ROUTE}"></span>', None),
                (200, "blank", None), (403, HTML, None), (404, "asset.bin", None), (500, "down", None)):
            with self.subTest(status=status, expected=expected):
                self.page.route("**/*", lambda route: route.fulfill(status=status, body=body, content_type="text/html"))
                if expected:
                    self.assertEqual(sessions.overview(self.page, BASE, 13), expected)
                else:
                    with self.assertRaises(ValueError):
                        sessions.overview(self.page, BASE, 13)
                self.page.unroute("**/*")

    def test_only_a_same_origin_rendered_login_counts(self):
        target = BASE + sessions.LOGIN
        button = '<button data-testid="sign-in-button">Sign in</button>'

        def handle(route):
            # A real redirect can escape Playwright request interception.
            html = button + f'<script>history.replaceState(null,"","{target}")</script>'
            route.fulfill(status=200, body=html, content_type="text/html")

        self.page.route("**/*", handle)
        self.assertEqual(sessions.overview(self.page, BASE, 13), (200, "login"))
        target = BASE + "/unrelated"
        with self.assertRaises(ValueError):
            sessions.overview(self.page, BASE, 13)
        for url in ("http://example.invalid", BASE + "/wrong", "https://127.0.0.1:8517"):
            with self.assertRaises(ValueError):
                sessions.isolate(url)

    def test_developer_keeps_the_same_page_and_authenticated_context_after_revocation(self):
        contexts = []
        calls = []

        def intercept(page, base, project):
            self.assertEqual((base, project), (BASE, 13))
            contexts.append(page.context)
            cookie, = page.context.cookies()
            calls.append(cookie["value"])
            if len(calls) == 1:
                return 200, "dom"
            return 404, "denied"

        with patch.object(sessions, "overview", side_effect=intercept), \
                patch.object(sessions, "identity") as identity:
            with sessions.clients(self.browser, BASE, 13, {"developer": "visitor"}, {"developer": "lab=signed"}) as read:
                self.assertEqual(read("developer"), (200, "dom"))
                self.assertEqual(read("developer"), (404, "denied"))
        self.assertIs(contexts[0], contexts[1])
        self.assertEqual(calls, ["signed", "signed"])
        self.assertEqual(identity.call_count, 2)

    def test_identity_checks_the_session_holder(self):
        self.page.route("**/*", lambda route: route.fulfill(
            status=200, content_type="text/html", body='<script>window.gon={current_username:"visitor"}</script>'))
        sessions.identity(self.page, BASE, "visitor")
        with self.assertRaises(ValueError):
            sessions.identity(self.page, BASE, "someone-else")


if __name__ == "__main__":
    unittest.main()
