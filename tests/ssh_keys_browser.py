"""Native GitLab CE SSH key pages on Forge with Chromium, Git and PostgreSQL."""

from datetime import date, timedelta
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import smoke
import work_item_session

INDEX = "/-/user_settings/ssh_keys"


def browser_context(browser, base, size, foreign_requests):
    width, height = (1440, 1000) if size == "desktop" else (390, 844)
    mobile = size == "mobile"
    session = browser.new_context(
        locale="en-US", timezone_id="UTC", viewport={"width": width, "height": height},
        color_scheme="light", reduced_motion="reduce", is_mobile=mobile, has_touch=mobile,
    )

    def allow_local(route):
        url = route.request.url
        if url.startswith(base + "/"):
            route.continue_()
        else:
            destination = urlsplit(url)
            foreign_requests.add((destination.scheme, destination.hostname))
            route.abort()

    session.route("**/*", allow_local)
    return session


def exercise(root, env):
    public_key = root / "user-key.pub"
    private_key = root / "user-key"
    title = "Disposable stock SSH key"
    smoke.run("ssh-keygen", "-q", "-t", "ed25519", "-C", title, "-N", "", "-f", private_key, env=env)
    wire = public_key.read_text().strip()
    expected_public_key = " ".join(wire.split()[:2])
    expected_md5 = smoke.run("ssh-keygen", "-lf", public_key, "-E", "md5", env=env).stdout.decode().split()[1][4:]
    expected_sha256 = smoke.run("ssh-keygen", "-lf", public_key, "-E", "sha256", env=env).stdout.decode().split()[1][7:]
    output = os.environ.get("FORGE_SSH_KEYS_ARTIFACTS")

    def capture(page, name):
        if output:
            destination = Path(output)
            destination.mkdir(parents=True, exist_ok=True)
            page.evaluate("document.fonts.ready")
            page.screenshot(path=destination / f"forge-{name}.png")

    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        token = smoke.run(smoke.BINARY, "create-user", "alice", env=env).stdout.decode().strip()
        smoke.run(smoke.BINARY, "create-user", "peer", env=env)
        password = work_item_session.password(env, "alice")
        peer_password = work_item_session.password(env, "peer")
        owner_api = smoke.auth("alice", token)
        with smoke.application(root, env) as base, sync_playwright() as driver:
            code, raw = smoke.api(base, "/api/v4/projects", owner_api, "POST", {
                "name": "demo", "initialize_with_readme": True, "visibility": "private",
            })
            assert code == 201, code
            remote = json.loads(raw)["ssh_url_to_repo"]
            host_public = smoke.run("ssh-keygen", "-y", "-f", root / "repos/.forge-ssh-host-key", env=env).stdout
            (root / "known-hosts").write_bytes(b"forge-test " + host_public)
            ssh = smoke.ssh_context(root, env, private_key)

            def repository_access():
                return smoke.git(ssh, "ls-remote", remote, check=False)

            assert repository_access().returncode != 0
            foreign_requests = set()
            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
            settings = base + INDEX
            with browser_context(browser, base, "desktop", foreign_requests) as peer_context:
                peer = peer_context.new_page()
                work_item_session.sign_in(peer, base, "peer", peer_password)
                for size in ("desktop", "mobile"):
                    with browser_context(browser, base, size, foreign_requests) as session:
                        page = session.new_page()
                        work_item_session.sign_in(page, base, "alice", password)
                        assert page.goto(settings).status == 200
                        search = page.get_by_placeholder("Search settings")
                        expect(search).to_be_visible()
                        expect(search).to_be_disabled()
                        expect(page.get_by_role(
                            "heading", name="There are no SSH keys with access to your account", level=1,
                        )).to_be_visible()
                        expect(page.locator("#ssh-key-empty-illustration")).to_have_js_property("complete", True)
                        capture(page, f"empty-{size}")
                        new_key = page.get_by_role("button", name="Add new key")
                        new_key.press("Enter")
                        public_input = page.get_by_test_id("key-public-key-field")
                        if page.locator('body').get_attribute('data-page') == 'user_settings:ssh_keys:index':
                            expect(public_input).to_be_visible()
                        else:
                            expect(public_input).to_be_focused()
                        expect(page.get_by_test_id("expiry-date-field")).to_be_visible()
                        assert date.fromisoformat(page.locator("#key_expires_at").input_value()) - date.today() >= timedelta(days=364)
                        capture(page, f"form-{size}")

                        if size == "desktop":
                            public_input.fill("Invalid test input")
                            page.get_by_test_id("key-title-field").fill(title)
                            page.get_by_test_id("add-key-button").click()
                            warning = page.get_by_role("heading", name="Are you sure?")
                            expect(warning).to_be_visible()
                            with page.expect_navigation():
                                page.get_by_role("button", name="Yes, add it").click()
                            expect(warning).to_be_hidden()
                            expect(page.get_by_role("alert")).to_contain_text("Expected an OpenSSH public key")
                            expect(public_input).to_have_value("")

                        public_input.fill(wire)
                        expect(page.get_by_test_id("key-title-field")).to_have_value(title)
                        page.locator("#key_usage_type").select_option("auth")
                        with page.expect_response(lambda r: r.url == settings and r.request.method == "POST") as created:
                            page.get_by_test_id("add-key-button").press("Enter")
                        assert created.value.status == 302
                        details_path = urlsplit(created.value.headers["location"]).path
                        assert details_path.startswith(INDEX + "/") and details_path.rsplit("/", 1)[1].isdigit()
                        details = base + details_path
                        page.wait_for_url(details)
                        expect(page.get_by_test_id("page-heading")).to_have_text("SSH Key: " + title)
                        breadcrumb = page.get_by_test_id("breadcrumb-links").get_by_role("link", name=title, exact=True)
                        expect(breadcrumb).to_have_attribute("href", details_path)
                        expect(page.get_by_test_id("usage")).to_have_text("Authentication")
                        expect(page.get_by_test_id("last-used")).to_have_text("Never")
                        expect(page.get_by_text(expected_md5, exact=True)).to_be_visible()
                        expect(page.get_by_text(expected_sha256, exact=True)).to_be_visible()
                        expect(page.locator("#ssh-public-key")).to_have_text(expected_public_key)
                        capture(page, f"details-{size}")

                        if size == "desktop":
                            session.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
                            page.get_by_role("button", name="Copy SSH key").press("Enter")
                            assert page.evaluate("navigator.clipboard.readText()") == expected_public_key
                            assert peer.goto(details).status == 404
                            delete_status = peer.request.delete(details, headers={"Origin": base}).status
                            assert delete_status == 404, delete_status
                            delete_status = session.request.delete(details, headers={"Origin": "https://other.test"}).status
                            assert delete_status == 403, delete_status
                            with browser_context(browser, base, size, foreign_requests) as guest:
                                attempt = guest.request.get(details, headers={"Accept": "text/html"}, max_redirects=0)
                                assert attempt.status == 302 and attempt.headers["location"] == "/users/sign_in"
                                delete_status = guest.request.delete(details, headers={"Origin": base}).status
                                assert delete_status == 401, delete_status

                        accessed = repository_access()
                        assert accessed.returncode == 0 and b"refs/heads/main" in accessed.stdout
                        page.get_by_test_id("breadcrumb-links").get_by_role("link", name="SSH keys").click()
                        row = page.get_by_test_id("ssh-keys-list").get_by_role("row").filter(has_text=title)
                        expect(row.get_by_test_id("usage-type")).to_have_text("Authentication")
                        expect(row.get_by_test_id("last-used")).not_to_have_text("Never")
                        expect(row.get_by_test_id("expires")).not_to_have_text("Never")
                        assert page.locator(".ssh-key-settings").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                        row.get_by_role("link", name=title).press("Enter")
                        page.wait_for_url(details)

                        remove = page.get_by_test_id("delete-ssh-key-button")
                        remove.press("Enter")
                        dialog = page.get_by_role("dialog", name="Are you sure you want to delete this SSH key?")
                        expect(dialog.get_by_text(title, exact=False)).to_be_visible()
                        capture(page, f"delete-{size}")
                        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
                        page.keyboard.press("Escape")
                        expect(dialog).not_to_be_visible()
                        assert repository_access().returncode == 0
                        remove.click()
                        with page.expect_response(lambda r: r.url == details and r.request.method == "POST") as deleted:
                            dialog.get_by_role("button", name="Delete", exact=True).click()
                        assert deleted.value.status == 302
                        expect(page).to_have_url(settings)
                        expect(page.get_by_text("There are no SSH keys with access to your account")).to_be_visible()
                        assert repository_access().returncode != 0
                        assert page.goto(details).status == 404
            assert not foreign_requests, foreign_requests
            browser.close()
    print("PASS: native CE SSH settings desktop/mobile, keyboard, owner isolation, clipboard, fingerprints, Git SSH access and revocation")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-key-browser-") as directory:
        exercise(Path(directory), os.environ.copy())
