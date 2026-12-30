"""Exercise the CE device list, revocation dialog and remembered logins."""

import os
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in

SESSIONS = "/-/user_settings/active_sessions"


def check_active_sessions(page, second, peer, base):
    page.goto(base + SESSIONS)
    search = page.get_by_placeholder("Search settings")
    expect(search).to_be_visible()
    expect(search).to_be_disabled()
    system = "macOS" if "Mac OS" in page.evaluate("navigator.userAgent") else "GNU/Linux"
    expect(page.get_by_role("listitem").filter(has_text=f"Chrome on {system}")).to_have_count(2)
    expect(page.get_by_text("Last accessed on")).to_be_visible()
    page.get_by_role("link", name="Revoke").click()
    page.get_by_role("dialog").get_by_role("button", name="Revoke").click()
    expect(page.get_by_role("link", name="Revoke")).to_have_count(0)
    assert second.request.get(base + "/api/v4/user").status == 401
    assert peer.request.get(base + "/api/v4/user").status == 200


def check_remember(page, browser, base, alice_password):
    with browser.new_context(user_agent="Mozilla/5.0 (Linux) Firefox/145.0") as revoked, \
            browser.new_context(user_agent="Mozilla/5.0 (Linux) Chrome/145.0") as remembered:
        for device in (revoked, remembered):
            tab = device.new_page()
            tab.goto(base + "/users/sign_in")
            tab.get_by_test_id("username-field").fill("alice")
            tab.get_by_test_id("password-field").fill(alice_password)
            tab.get_by_role("checkbox", name="Remember me").press("Space")
            tab.get_by_test_id("sign-in-button").click()
            expect(tab).to_have_url(base + "/")
            assert any(cookie["name"] == "forge_remember" for cookie in device.cookies())
        remembered.clear_cookies(name="forge_session")
        assert remembered.request.get(base + "/api/v4/user").status == 200
        assert any(cookie["name"] == "forge_session" for cookie in remembered.cookies())

        page.goto(base + SESSIONS)
        device = page.get_by_role("listitem").filter(has_text="Firefox on GNU/Linux")
        device.get_by_role("link", name="Revoke").click()
        page.get_by_role("dialog").get_by_role("button", name="Revoke").click()
        expect(device).to_have_count(0)
        assert revoked.request.get(base + "/api/v4/user").status == 401
        assert remembered.request.get(base + "/api/v4/user").status == 200
        remembered.clear_cookies(name="forge_session")
        assert remembered.request.get(base + "/api/v4/user").status == 401
        assert page.request.get(base + "/api/v4/user").status == 200


def exercise(root, env):
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        for user in ("alice", "peer"):
            smoke.run(smoke.BINARY, "create-user", user, env=env)
        alice_password = password(env, "alice")
        peer_password = password(env, "peer")
        with smoke.application(root, env) as base, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
            page, peer, second = browser.new_page(), browser.new_page(), browser.new_page()
            sign_in(page, base, "alice", alice_password)
            sign_in(peer, base, "peer", peer_password)
            sign_in(second, base, "alice", alice_password)
            check_active_sessions(page, second, peer, base)
            check_remember(page, browser, base, alice_password)
            browser.close()
    print("PASS: active session list, CE revoke dialog, cross-account isolation and remembered logins")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-active-sessions-") as directory:
        exercise(Path(directory), os.environ.copy())
