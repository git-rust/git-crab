"""Verify the bundled UI against the local Caddy certificate and a private CI job."""

import asyncio
import re
import sys

from playwright.async_api import Error, async_playwright, expect


TIMEOUT_MS = 15_000


async def verify(port, job, pin):
    if not (0 < port <= 65535 and job > 0 and re.fullmatch(r"[A-Za-z0-9+/]{43}=", pin)):
        raise ValueError("invalid disposable job or certificate")
    base = f"https://localhost:{port}"
    print("Launch Chromium", flush=True)
    async with async_playwright() as engine:
        browser = await engine.chromium.launch(headless=True, timeout=TIMEOUT_MS, args=[
            "--disable-background-networking", "--proxy-server=http://127.0.0.1:1",
            "--proxy-bypass-list=<-loopback>;" + base, "--ignore-certificate-errors-spki-list=" + pin,
        ])
        try:
            page = await browser.new_page(locale="en-US", service_workers="block")
            page.set_default_timeout(TIMEOUT_MS)
            await page.context.route(
                "**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort()
            )
            # Playwright 1.56 dispatches this callback on its event loop. A synchronous close deadlocks it.
            await page.context.route_web_socket("**/*", lambda socket: socket.close())
            print("Open the sign-in form", flush=True)
            login = base + "/users/sign_in"
            await page.goto(login)
            await page.locator('[name="user[login]"]').fill("owner")
            # Playwright's action log can include the value passed to fill().
            try:
                await page.locator('[name="user[password]"]').fill(sys.stdin.readline().strip())
            except Error:
                raise RuntimeError("could not fill the sign-in form") from None
            print("Submit the sign-in form", flush=True)
            async with page.expect_response(lambda r: r.request.method == "POST" and r.url == login) as signed_in:
                await page.get_by_test_id("sign-in-button").click()
            if (await signed_in.value).status != 303:
                raise ValueError("sign-in rejected")
            await page.wait_for_url(lambda url: url != login)
            print("Open the private CI job", flush=True)
            url = f"{base}/owner/saved/-/jobs/{job}"
            if (await page.goto(url)).status != 200 or page.url != url:
                raise ValueError("private job unavailable")
            print("Check the rendered job and trace", flush=True)
            await expect(page.get_by_test_id("job-name")).to_contain_text("check", timeout=TIMEOUT_MS)
            await expect(page.get_by_test_id("job-header-content")).to_contain_text("Passed")
            log = page.get_by_test_id("job-log-content")
            await expect(log).to_be_visible(timeout=TIMEOUT_MS)
            await expect(log).to_contain_text("trace")
        finally:
            print("Close Chromium", flush=True)
            await browser.close()


if __name__ == "__main__":
    asyncio.run(verify(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]))
