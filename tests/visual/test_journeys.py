import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from journeys import flow


class SlowDocument(BaseHTTPRequestHandler):
    def do_GET(self):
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
