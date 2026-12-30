"""Verify the bundled UI against the local Caddy certificate and a private CI job."""

import re
import sys

from playwright.sync_api import Error, expect, sync_playwright


def verify(port, job, pin):
    if not (0 < port <= 65535 and job > 0 and re.fullmatch(r"[A-Za-z0-9+/]{43}=", pin)):
        raise ValueError("invalid disposable job or certificate")
    base = f"https://localhost:{port}"
    with sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--proxy-server=http://127.0.0.1:1",
            "--proxy-bypass-list=<-loopback>;" + base, "--ignore-certificate-errors-spki-list=" + pin,
        ])
        try:
            page = browser.new_page(locale="en-US", service_workers="block")
            page.context.route("**/*", lambda route: route.continue_()
                               if route.request.url.startswith(base + "/") else route.abort())
            page.context.route_web_socket("**/*", lambda socket: socket.close())
            login = base + "/users/sign_in"
            page.goto(login)
            page.locator('[name="user[login]"]').fill("owner")
            # Playwright's action log can include the value passed to fill().
            try:
                page.locator('[name="user[password]"]').fill(sys.stdin.readline().strip())
            except Error:
                raise RuntimeError("could not fill the sign-in form") from None
            with page.expect_response(lambda r: r.request.method == "POST" and r.url == login) as signed_in:
                page.get_by_test_id("sign-in-button").click()
            if signed_in.value.status != 303:
                raise ValueError("sign-in rejected")
            page.wait_for_url(lambda url: url != login)
            url = f"{base}/owner/saved/-/jobs/{job}"
            if page.goto(url).status != 200 or page.url != url:
                raise ValueError("private job unavailable")
            expect(page.get_by_test_id("job-name")).to_contain_text("check", timeout=30000)
            expect(page.get_by_test_id("job-header-content")).to_contain_text("Passed")
            log = page.get_by_test_id("job-log-content")
            expect(log).to_be_visible(timeout=30000)
            expect(log).to_contain_text("trace")
        finally:
            browser.close()


if __name__ == "__main__":
    verify(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
