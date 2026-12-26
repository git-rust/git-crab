import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from urllib.error import HTTPError

from playwright.sync_api import Error, sync_playwright

from capture import context, launch, restrict_network
from fixture import ISSUE, api
from journeys import flow, project_issue_id


class SlowDocument(BaseHTTPRequestHandler):
    def do_GET(self):
        if getattr(self.server, 'redirect', None):
            self.send_response(302)
            self.send_header('Location', self.server.redirect)
            self.end_headers()
            return
        if self.path == '/target':
            self.server.reached = True
        if self.path == '/slow.js':
            time.sleep(0.65)
            content, kind = b'// parser blocked', 'application/javascript'
        elif self.path == '/slow/article':
            content = b'<!doctype html><head><script src="/slow.js"></script></head><body>Marker</body>'
            kind = 'text/html'
        else:
            content, kind = b'<a href="/slow/article">Open</a>', 'text/html'
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


class JourneyNavigation(unittest.TestCase):
    def test_issue_identity_comes_from_the_authenticated_fixture_project(self):
        ctx = Mock()
        fixture = {"path": "owner/project", "issue": 7}
        response = ctx.request.get.return_value
        response.status = 200
        valid = {"id": 93, "iid": 7, "title": ISSUE}
        response.json.return_value = valid
        self.assertEqual(project_issue_id(ctx, "http://127.0.0.1", fixture), 93)
        ctx.request.get.assert_called_once_with(
            "http://127.0.0.1/api/v4/projects/owner%2Fproject/issues/7", max_redirects=0
        )
        for invalid in ({"iid": 8}, {"title": "another issue"}, {"id": True}, {"id": 0}, {"id": "93"}):
            response.json.return_value = valid | invalid
            self.assertIsNone(project_issue_id(ctx, "http://127.0.0.1", fixture))
        response.json.return_value = valid | {"iid": True}
        self.assertIsNone(project_issue_id(ctx, "http://127.0.0.1", fixture | {"issue": 1}))
        response.json.return_value = valid
        for code in (302, 401, 403, 404, 503):
            response.status = code
            self.assertIsNone(project_issue_id(ctx, "http://127.0.0.1", fixture))

    def test_local_only_blocks_redirect_before_it_reaches_the_other_origin(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), SlowDocument) as source, \
                ThreadingHTTPServer(('127.0.0.1', 0), SlowDocument) as other, sync_playwright() as pw:
            other.reached = False
            source.redirect = f'http://127.0.0.1:{other.server_port}/target'
            base = f'http://127.0.0.1:{source.server_port}'
            for server in (source, other):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
            try:
                with self.assertRaises(HTTPError) as error:
                    api({'base': base, 'token': 'synthetic', 'no_redirects': True}, '/user')
                self.assertEqual(error.exception.code, 302)
                browser = launch(pw, base, True)
                ctx = context(browser, 'mobile', True)
                blocked = set()
                restrict_network(ctx, base, blocked)
                page = ctx.new_page()
                with self.assertRaises(Error):
                    page.goto(base, timeout=5000)
                self.assertIn(('http', '127.0.0.1', other.server_port), blocked)
                self.assertFalse(other.reached)
                page.close()
                source.redirect = None
                self.assertEqual(ctx.new_page().goto(base).status, 200)
                browser.close()
            finally:
                for server in (source, other):
                    server.shutdown()

    def test_slow_document_and_missing_marker(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), SlowDocument) as server, sync_playwright() as pw:
            base = f'http://127.0.0.1:{server.server_port}'
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM'))
                ctx = browser.new_context()
                row = flow(ctx, base, '/slow', 'article', '', ['Open'], 'Marker')
                self.assertEqual(row['result'], 'passed')
                self.assertEqual(row['destination'], '/slow/article')
                self.assertEqual(row['deep_link_destination'], row['destination'])
                missing = flow(ctx, base, '/slow', 'missing', '', ['Open'], 'Absent', timeout=3000)
                self.assertEqual(missing['result'], 'missing-link-or-content')
                self.assertEqual(missing['failed_step'], 'read destination content')
                self.assertEqual(ctx.pages, [])
                browser.close()
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    unittest.main()
