"""Check account settings with local Chromium, PostgreSQL and a synthetic mailbox."""

import base64
import os
from pathlib import Path
import struct
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import profile_settings_browser as profile
import smoke
from active_sessions_browser import check_active_sessions, check_remember
from work_item_session import password, sign_in

EMAILS = "/-/profile/emails"
TOKENS = "/-/user_settings/personal_access_tokens"
ADDRESS = "secondary@example.invalid"
IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aU04AAAAASUVORK5CYII="
)
ROTATE = """mutation rotatePersonalAccessToken($id: PersonalAccessTokenID!, $expiresAt: ISO8601Date) {
    personalAccessTokenRotate(input: {id: $id, expiresAt: $expiresAt}) {token errors}
}"""


def received_address(outbox, path="/profile/emails/confirmation"):
    for _ in range(100):
        if outbox.exists():
            links = [line for line in outbox.read_text().splitlines() if line.startswith("http://") and urlsplit(line).path == path]
            if links:
                return links[0]
        time.sleep(0.05)
    raise AssertionError("Confirmation mail did not arrive")


def check_address_preferences(page, context, browser, base, outbox, alice_password):
    origin = {"Origin": base}
    address = "new-primary@example.invalid"
    settings = base + profile.SETTINGS
    api_user = base + "/api/v4/user"
    old = context.request.get(api_user).json()["email"]

    def change_email(email, secret, expected):
        form = profile.open_form(page, base)
        form.locator("#user_email").fill(email)
        form.get_by_role("button", name="Update profile settings").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_test_id("password-prompt-field").fill(secret)
        dialog.get_by_role("button", name="Confirm password").click()
        expect(page.get_by_text(expected, exact=True)).to_be_visible()

    change_email(address, "intentionally-wrong", "Invalid password")
    assert context.request.get(api_user).json()["email"] == old
    change_email(address, alice_password, "Profile was successfully updated")
    assert context.request.get(api_user).json()["email"] == old
    expect(page.get_by_text(f"Confirmation pending for {address}.")).to_be_visible()

    link = received_address(outbox, "/users/confirmation")
    page.goto(link)
    expect(page).to_have_url(settings)
    assert context.request.get(api_user).json()["email"] == address
    assert context.request.get(link, max_redirects=0).status == 404
    with browser.new_context() as fresh:
        sign_in(fresh.new_page(), base, address, alice_password)
        assert fresh.request.get(api_user).json()["username"] == "alice"

    form = profile.open_form(page, base)
    form.get_by_label("Commit email").select_option(old)
    assert profile.save(page, form, base)["message"] == "Profile was successfully updated"
    assert context.request.get(api_user).json()["commit_email"] == old
    page.goto(base + "/-/profile/notifications")
    notification = page.locator("form.update-notifications")
    notification.get_by_role("combobox").click()
    page.get_by_role("option", name=old, exact=True).click()
    expect(notification.locator('input[name="user[notification_email]"]')).to_have_value(old)
    assert context.request.get(base + "/api/v4/notification_settings").json()["notification_email"] == old
    change_email(old, alice_password, "Profile was successfully updated")
    assert context.request.get(api_user).json()["email"] == old

    addresses = context.request.get(base + "/api/v4/user/emails").json()
    promoted = next(row for row in addresses if row["email"] == address)
    assert promoted["confirmed_at"] is not None
    delete_status = context.request.delete(base + f"/api/v4/user/emails/{promoted['id']}", headers=origin).status
    assert delete_status == 204, delete_status


def check_project_notification_menu(page, peer, project, settings, origin):
    assert peer.request.get(settings).status == 404
    assert peer.request.put(settings, headers=origin, data={"level": "disabled"}).status == 404
    button = page.get_by_test_id("notification-dropdown").get_by_role("combobox")
    for viewport, current, title, level in (
        ({"width": 390, "height": 844}, "Watch", "On mention", "mention"),
        (page.viewport_size, "On mention", "Watch", "watch"),
    ):
        page.set_viewport_size(viewport)
        assert page.goto(project["web_url"]).status == 200
        expect(page.locator("body")).to_have_attribute("data-page", "projects:show")
        expect(button).to_be_enabled()
        expect(button).to_have_attribute("aria-label", "Notification setting - " + current)
        expect(button).to_be_in_viewport()
        button.focus()
        button.press("Enter")
        option = page.get_by_role("option").filter(has_text=title)
        expect(option).to_be_in_viewport()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url == settings) as changed:
            option.click()
        assert changed.value.status == 200
        expect(button).to_have_attribute("aria-label", "Notification setting - " + title)
        expect(button).to_be_focused()
        assert page.request.get(settings).json()["level"] == level
        page.reload()
        expect(button).to_have_attribute("aria-label", "Notification setting - " + title)


def check_scoped_notifications(page, context, peer, base):
    api = base + "/api/v4"
    origin = {"Origin": base}

    def create(route, **fields):
        response = context.request.post(api + route, headers=origin, data=fields)
        assert response.status == 201, (route, response.status)
        return response.json()

    groups = [create("/groups", name=f"Team {n:02d}", path=f"team-{n:02d}") for n in range(21)]
    project = create("/projects", name="Inbox", path="inbox", namespace_id=groups[0]["id"],
                     visibility="private", initialize_with_readme=True)
    personal = create("/projects", name="Notebook", path="notebook", visibility="private")
    page.goto(base + "/-/profile/notifications")
    projects = page.locator("main #projects")
    expect(projects.locator(".project-name")).to_have_text("Notebook")
    expect(projects.get_by_test_id("notification-dropdown")).to_contain_text("Global")
    assert context.request.get(api + f"/projects/{personal['id']}/notification_settings").json()["level"] == "global"
    settings = api + f"/projects/{project['id']}/notification_settings"
    assert context.request.put(settings, headers=origin, data={"level": "watch"}).status == 200
    check_project_notification_menu(page, peer, project, settings, origin)
    page.goto(base + "/-/profile/notifications")
    teams = page.locator("main #groups")
    expect(teams.get_by_test_id("crud-count")).to_have_text("21")
    expect(teams.locator("ul.content-list > li")).to_have_count(20)
    expect(projects.locator(".project-name")).to_have_text(["Inbox", "Notebook"])
    inbox = projects.get_by_role("listitem").filter(has_text="Inbox")
    expect(inbox.locator(".namespace-name")).to_have_text("Team 00 /")
    expect(inbox.get_by_test_id("notification-dropdown")).to_contain_text("Watch")
    teams.get_by_test_id("kaminari-pagination-next").click()
    expect(teams.locator('[aria-current="page"]')).to_have_text("2")
    expect(teams.locator("ul.content-list > li")).to_have_count(1)
    expect(teams.get_by_role("link", name="Team 20")).to_be_visible()
    teams.get_by_test_id("notification-dropdown").get_by_role("combobox").click()
    with page.expect_response(lambda r: r.request.method == "PUT" and "/notification_settings" in r.url) as result:
        page.get_by_role("option").filter(has_text="On mention").click()
    assert result.value.status == 200
    level = context.request.get(api + f"/groups/{groups[-1]['id']}/notification_settings").json()
    assert level["level"] == "mention"
    teams.get_by_test_id("kaminari-pagination-prev").click()
    expect(teams.locator('[aria-current="page"]')).to_have_text("1")


def exercise(root, env):
    outbox = root / "mail"
    transport = root / "sendmail"
    transport.write_text('#!/bin/sh\ncat >> "$FORGE_TEST_MAILBOX"\n')
    transport.chmod(0o700)
    env |= {"FORGE_SENDMAIL": str(transport), "FORGE_TEST_MAILBOX": str(outbox)}
    with smoke.cluster(root, env) as dsn:
        env["DATABASE_URL"] = dsn
        for user in ("alice", "peer"):
            smoke.run(smoke.BINARY, "create-user", user, env=env)
        smoke.run(smoke.BINARY, "set-primary-email", "alice", "alice@example.invalid", env=env)
        alice_password = password(env, "alice")
        peer_password = password(env, "peer")
        with smoke.application(root, env) as base, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
            external = set()
            viewport = {"width": 1200, "height": 900}
            with profile.session(browser, base, viewport, external) as alice, \
                profile.session(browser, base, viewport, external) as peer, \
                profile.session(browser, base, viewport, external) as second:
                page, peer_page, second_page = alice.new_page(), peer.new_page(), second.new_page()
                sign_in(page, base, "alice", alice_password)
                sign_in(peer_page, base, "peer", peer_password)
                sign_in(second_page, base, "alice", alice_password)
                origin = {"Origin": base}
                owner = alice.request.get(base + "/api/v4/user").json()
                owner_path = base + f"/api/v4/users/{owner['id']}"
                avatar = owner["avatar_url"]

                form = profile.open_form(page, base)
                form.locator("#user_avatar-trigger").set_input_files(
                    {"name": "avatar.png", "mimeType": "image/png", "buffer": IMAGE}
                )
                crop = page.get_by_role("dialog")
                expect(crop.locator(".cropper-container")).to_be_visible()
                crop.get_by_role("button", name="Set new profile picture").click()
                expect(crop).to_be_hidden()
                assert profile.save(page, form, base)["avatar_changed"]
                served = peer.request.get(avatar)
                assert served.headers["content-type"] == "image/png"
                cropped = served.body()
                assert cropped.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", cropped[16:24]) == (200, 200)
                profile.open_form(second_page, base)
                expect(second_page.get_by_role("link", name="Remove avatar")).to_be_visible()

                # GlCrop serializes every image as a PNG. Exercise direct SVG rejection separately.
                rejected = alice.request.post(base + profile.SETTINGS, headers=origin | {"Accept": "application/json"},
                                              multipart={"_method": "put", "user[avatar]": {
                                                  "name": "unsafe.svg", "mimeType": "image/svg+xml", "buffer": b"<svg/>"}})
                assert rejected.json()["status"] == "error"
                assert peer.request.get(avatar).body() == cropped
                profile.open_form(page, base)
                page.get_by_role("link", name="Remove avatar").click()
                page.get_by_role("dialog").get_by_role("button", name="OK").click()
                expect(page).to_have_url(base + profile.SETTINGS)
                expect(page.get_by_role("link", name="Remove avatar")).to_be_hidden()
                assert peer.request.get(avatar).headers["content-type"] == "image/svg+xml"

                page.goto(base + EMAILS)
                page.get_by_test_id("toggle-email-address-field").click()
                page.get_by_test_id("email-address-field").fill(ADDRESS)
                page.get_by_test_id("add-email-address-button").click()
                email_row = page.get_by_test_id("email-row-content")
                expect(email_row).to_contain_text("Unverified")
                addresses = alice.request.get(base + "/api/v4/user/emails").json()
                linked = next(row for row in addresses if row["email"] == ADDRESS)
                assert linked["confirmed_at"] is None
                email_api = base + f"/api/v4/user/emails/{linked['id']}"
                delete_status = peer.request.delete(email_api, headers=origin).status
                assert delete_status == 404, delete_status
                denied = alice.request.post(base + profile.SETTINGS, headers=origin | {"Accept": "application/json"},
                                            form={"_method": "put", "user[public_email]": ADDRESS})
                assert denied.json()["status"] == "error"

                previous = received_address(outbox)
                outbox.unlink()
                # Advance the resend cooldown in the disposable database.
                smoke.run("psql", "-Xq", dsn, "-v", "ON_ERROR_STOP=1", "-c",
                          "UPDATE account_secondary_emails SET confirmation_sent_at=now()-interval '2 minutes' "
                          "WHERE username='alice'", env=env)
                email_row.get_by_role("link", name="Resend confirmation email").click()
                link = received_address(outbox)
                assert alice.request.get(previous, max_redirects=0).status == 404
                assert urlsplit(link).netloc == urlsplit(base).netloc
                assert page.goto(link).status == 200 and urlsplit(page.url).path == EMAILS
                expect(email_row).to_contain_text("Verified")
                assert alice.request.get(link, max_redirects=0).status == 404
                form = profile.open_form(page, base)
                form.locator("#user_public_email").select_option(ADDRESS)
                assert profile.save(page, form, base)["message"] == "Profile was successfully updated"
                assert peer.request.get(owner_path).json()["public_email"] == ADDRESS
                page.goto(base + EMAILS)
                email_row.get_by_test_id("delete-email-link").click()
                page.get_by_role("dialog").get_by_role("button", name="Remove", exact=True).click()
                expect(email_row).to_have_count(0)
                assert peer.request.get(owner_path).json()["public_email"] in (None, "")

                page.goto(base + TOKENS)
                page.get_by_test_id("create-token-dropdown").click()
                page.get_by_test_id("create-legacy-token-item").click()
                page.get_by_test_id("access-token-name-field").fill("Browser release client")
                page.get_by_role("checkbox", name="read_api").press("Space")
                page.get_by_test_id("create-token-button").click()
                token_input = page.get_by_test_id("created-access-token-field")
                expect(token_input).to_be_visible()
                original = token_input.input_value()

                def use_token(secret, expected):
                    result = peer.request.get(base + "/api/v4/user", headers={"PRIVATE-TOKEN": secret})
                    assert result.status == expected

                use_token(original, 200)
                page.goto(base + TOKENS)
                token_row = page.get_by_role("row").filter(has_text="Browser release client")
                expect(token_row).to_be_visible()
                token_row.get_by_role("button", name="Browser release client").click()
                drawer = page.locator("#contextual-panel-portal")
                expect(drawer.get_by_text("127.0.0.1", exact=True)).to_be_visible()
                token_list = alice.request.get(base + "/api/v4/personal_access_tokens").json()
                token_id = next(item["id"] for item in token_list if item["name"] == "Browser release client")
                forbidden = peer.request.post(base + "/api/graphql", headers=origin, data={
                    "query": ROTATE,
                    "variables": {"id": f"gid://gitlab/PersonalAccessToken/{token_id}"},
                }).json()
                assert forbidden.get("errors")
                drawer.get_by_test_id("rotate-token").click()
                page.get_by_role("dialog").get_by_role("button", name="Rotate").click()
                rotated_input = page.get_by_test_id("rotated-personal-access-token-field")
                expect(rotated_input).to_be_visible()
                rotated = rotated_input.input_value()
                assert rotated != original
                use_token(original, 401)
                use_token(rotated, 200)
                page.goto(base + TOKENS)
                token_row.get_by_role("button", name="Browser release client").click()
                drawer.get_by_test_id("revoke-token").click()
                page.get_by_role("dialog").get_by_role("button", name="Revoke").click()
                expect(token_row).to_have_count(0)
                use_token(rotated, 401)

                check_active_sessions(page, second, peer, base)
                check_address_preferences(page, alice, browser, base, outbox, alice_password)
                check_scoped_notifications(page, alice, peer, base)
                check_remember(page, browser, base, alice_password)
            assert not external, external
            browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-account-settings-") as directory:
        exercise(Path(directory), os.environ.copy())
    print("PASS: avatar, primary and secondary email, notification and commit addresses, PAT rotation and remember-me revocation")
