"""Use Chromium to sign in, read and edit a private repository, then revoke the session."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
from time import sleep
from urllib.parse import urlsplit
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

import smoke


def auth_cookies(context):
    # The CE sidebar stores UI preferences independently of the session.
    return [cookie for cookie in context.cookies() if cookie["name"].startswith("forge_")]


def exercise(root, env):
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        token = smoke.run(smoke.BINARY, "create-user", "alice", env=env).stdout.decode().strip()
        credential = smoke.auth("alice", token)
        def set_password(password, username="alice"):
            subprocess.run([smoke.BINARY, "set-password", username], input=(password+"\n").encode(), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        smoke.run(smoke.BINARY, "set-primary-email", "alice", "alice@example.test", env=env)
        password = secrets.token_urlsafe(24)
        set_password(password)
        with smoke.application(root, env) as base, sync_playwright() as driver:
            code, raw = smoke.api(base, "/api/projects", credential, "POST", {"name": "demo"})
            assert code == 201, (code, raw)
            options = {"executable_path": env["CHROMIUM"]} if "CHROMIUM" in env else {}
            browser = driver.chromium.launch(**options)
            context = browser.new_context()
            page = context.new_page()
            token_query = context.request.get(base + "/api/v4/user", params={"private_token": token})
            assert token_query.status == 200 and token_query.json()["username"] == "alice"
            assert token_query.headers["referrer-policy"] == "no-referrer"
            assert context.request.get(base + "/api/v4/user", params={"private_token": token},
                                       headers={"PRIVATE-TOKEN":"invalid"}).status == 401
            listing = context.request.get(base + "/api/v4/projects", params={"private_token":token, "per_page":1})
            assert listing.status == 200 and token not in listing.headers.get("link","")
            page.goto(base + "/")
            assert page.url == base + "/users/sign_in"
            expect(page.get_by_test_id("login-page")).to_be_visible()
            expect(page).to_have_title("Sign in · GitCrab")
            expect(page.get_by_role("heading", name="GitCrab", exact=True)).to_be_visible()
            logo = page.get_by_alt_text("GitCrab")
            expect(logo).to_have_attribute("src", "/assets/shell/gitcrab.svg")
            expect(logo).to_have_js_property("complete", True)
            assert logo.evaluate("(image) => image.naturalWidth > 0")
            assert page.get_by_label("Username or primary email").input_value() == ""
            expect(page.get_by_test_id("username-field")).to_be_focused()
            login_url = base + "/users/sign_in"

            def form_token(sign_in_page):
                token = sign_in_page.locator('meta[name="csrf-token"]').get_attribute("content")
                assert token and len(token) == 43
                hidden = sign_in_page.get_by_test_id("sign-in-form").locator('input[name="authenticity_token"]')
                expect(hidden).to_have_value(token)
                return token

            def post_login(request, data, origin=base):
                return request.post(login_url, max_redirects=0, form=data, headers={"Origin": origin})

            def assert_expired_form(response):
                assert response.status == 422 and "This sign-in form has expired" in response.text()
                assert response.headers["cache-control"] == "no-store"

            def sign_in_cookie():
                return next(entry for entry in auth_cookies(context) if entry["name"] == "forge_login_form")

            initial_token = form_token(page)
            initial_context = sign_in_cookie()
            assert initial_context["httpOnly"] and initial_context["path"] == "/users"
            assert initial_context["sameSite"] == "Lax"
            local_form = {"user[login]": "alice", "user[password]": password}
            assert_expired_form(post_login(context.request, local_form))
            assert_expired_form(post_login(context.request, local_form | {"authenticity_token": "invalid"}))
            assert post_login(context.request, local_form | {"authenticity_token": initial_token},
                              origin="https://other.test").status == 403
            with browser.new_context() as independent:
                independent_page = independent.new_page()
                independent_page.goto(login_url)
                assert form_token(independent_page) != initial_token
                assert_expired_form(post_login(independent.request, local_form | {"authenticity_token": initial_token}))
                assert independent.request.get(base + "/api/v4/user").status == 401
            assert context.request.get(base + "/api/v4/user").status == 401
            account_id = context.request.get(
                base + "/api/v4/user", headers={"Authorization": credential}
            ).json()["id"]
            smoke.run(smoke.BINARY, "create-user", "audit-error", env=env)
            smoke.run("psql", dsn, "-c",
                      "UPDATE accounts SET password_hash='invalid-fixture-hash' WHERE username='audit-error'",
                      env=env)
            observed_audit = {}
            with browser.new_context() as audit_context:
                audit_page = audit_context.new_page()
                audit_page.goto(login_url)
                audit_token = form_token(audit_page)
                spoofed = "client-controlled-request-id"
                for login, secret, outcome, status in (
                    ("alice", "wrong-audit-password", "invalid_credentials", 422),
                    ("unknown-audit-account", "wrong-audit-password", "invalid_credentials", 422),
                    ("audit-error", "wrong-audit-password", "error", 500),
                    ("alice", password, "success", 303),
                ):
                    response = audit_context.request.post(
                        login_url + "?audit=untrusted-query", max_redirects=0,
                        form={"user[login]": login, "user[password]": secret,
                              "authenticity_token": audit_token},
                        headers={"Origin": base, "X-Request-Id": spoofed},
                    )
                    assert response.status == status
                    request_id = response.headers["x-request-id"]
                    assert UUID(request_id).version == 4 and request_id not in observed_audit
                    observed_audit[request_id] = outcome
                assert audit_context.request.get(base + "/api/v4/user").status == 200
            records = []
            for line in (root / "app.log").read_text().splitlines():
                if not line.startswith("{"):
                    continue
                event = json.loads(line)
                if event.get("event") == "password_login":
                    records.append(event)
            assert len(records) == len(observed_audit)
            for record in records:
                outcome = observed_audit.pop(record["correlation_id"])
                expected_fields = {"event", "time", "outcome", "correlation_id"}
                if outcome == "success":
                    expected_fields.add("user_id")
                    assert record["user_id"] == account_id
                assert set(record) == expected_fields and record["outcome"] == outcome
                assert datetime.fromisoformat(record["time"]).utcoffset() == timedelta(0)
            assert not observed_audit
            with browser.new_context(locale="ru-RU") as language_context:
                translated = language_context.new_page()
                translated.goto(base + "/users/sign_in")
                expect(translated.locator("html")).to_have_attribute("lang", "en")
                languages = translated.locator("footer")
                languages.get_by_role("combobox", name="English").press("Enter")
                languages.get_by_role("option", name="Русский").click()
                expect(translated.locator("html")).to_have_attribute("lang", "ru")
                expect(translated.get_by_label("Имя пользователя или основной адрес электронной почты")).to_be_focused()
                cookie = next(c for c in language_context.cookies() if c["name"] == "preferred_language")
                assert cookie["value"] == "ru" and not cookie["httpOnly"]
                translated.goto(base + "/users/sign_in")
                languages.get_by_role("combobox", name="Русский").click()
                languages.get_by_role("option", name="English").click()
                expect(translated.get_by_label("Username or primary email")).to_be_visible()
                translated.get_by_role("link", name="Forgot your password?").click()
                reset_link = "/users/password/edit?reset_password_token=" + "a" * 64
                for path, page_id, english, russian in (
                    ("/users/password/new", "passwords:new", "Email", "Электронная почта"),
                    (reset_link, "passwords:edit", "New password", "Новый пароль"),
                    ("/users/unlock/new", "devise:unlocks:new", "Email", "Электронная почта"),
                ):
                    if path != "/users/password/new":
                        translated.goto(base + path)
                    for current, target, label in (("English", "Русский", russian), ("Русский", "English", english)):
                        languages.get_by_role("combobox", name=current).click()
                        languages.get_by_role("option", name=target).click()
                        expect(translated.get_by_label(label, exact=True)).to_be_visible()
                        expect(translated).to_have_url(base + path)
                        expect(translated.locator("body")).to_have_attribute("data-page", page_id)
            def signin(secret, login="alice", remember=False):
                page.goto(base + "/users/sign_in")
                page.get_by_test_id("username-field").fill(login)
                page.get_by_test_id("password-field").fill(secret)
                reveal = page.get_by_role("button", name="Reveal password")
                reveal.click()
                assert page.get_by_test_id("password-field").get_attribute("type") == "text"
                page.get_by_role("button", name="Hide password").click()
                assert page.get_by_test_id("password-field").get_attribute("type") == "password"
                if remember:
                    page.get_by_role("checkbox", name="Remember me").press("Space")
                    expect(page.get_by_role("checkbox", name="Remember me")).to_be_checked()
                page.get_by_test_id("sign-in-button").click()
            signin("intentionally-wrong")
            expect(page.get_by_role("alert")).to_be_visible()
            assert auth_cookies(context) == [initial_context]
            assert form_token(page) == initial_token
            expect(page.get_by_test_id("username-field")).to_have_value("alice")
            expect(page.get_by_test_id("password-field")).to_be_focused()
            signin(password, "Alice@EXAMPLE.test", remember=True)
            page.wait_for_url(base + "/")
            expect(page.locator("body")).to_have_attribute("data-page", "dashboard:projects:index")
            cookies = auth_cookies(context)
            from time import time
            by_name = {cookie["name"]: cookie for cookie in cookies}
            assert set(by_name) == {"forge_session", "forge_remember"}
            assert abs(by_name["forge_remember"]["expires"] - time() - 14 * 86400) < 60
            assert abs(by_name["forge_session"]["expires"] - time() - 12 * 3600) < 60
            assert all(cookie["httpOnly"] and cookie["sameSite"] == "Lax" for cookie in cookies)
            assert all(token not in cookie["value"] for cookie in cookies) and "forge_" not in page.evaluate("document.cookie")
            assert context.request.get(base + "/api/v4/user").json()["username"] == "alice"
            assert context.request.get(login_url, max_redirects=0).headers["location"] == "/"
            already_signed_in = post_login(context.request, local_form | {"authenticity_token": initial_token})
            assert already_signed_in.status == 302 and already_signed_in.headers["location"] == "/"
            assert auth_cookies(context) == cookies
            project = context.request.get(base + "/api/v4/projects/alice%2Fdemo").json()["id"]
            url = base + f"/api/v4/projects/{project}/repository/files/hello"
            body = {"branch":"main", "commit_message":"Web session commit", "content":"hello"}
            assert context.request.post(url, data=body).status == 403
            assert context.request.post(url, data=body, headers={"Origin": "https://other.test"}).status == 403
            assert context.request.post(url, data=body, headers={"Origin":base}).status == 201
            assert context.request.get(base + "/alice/demo.git/info/refs?service=git-upload-pack").status == 401
            page.get_by_test_id("user-avatar-content").click()
            expect(page.get_by_test_id("sign-out-link")).to_be_visible()
            page.get_by_test_id("sign-out-link").click()
            page.wait_for_url(base + "/users/sign_in")
            assert [entry["name"] for entry in auth_cookies(context)] == ["forge_login_form"]
            assert form_token(page) != initial_token
            assert_expired_form(post_login(context.request, local_form | {"authenticity_token": initial_token}))
            assert context.request.get(base + "/api/v4/user").status == 401
            context.add_cookies(cookies)
            assert context.request.get(base + "/api/v4/user").status == 401
            context.clear_cookies()

            def create(path, data):
                status, raw = smoke.api(base, "/api/v4/" + path, credential, "POST", data)
                assert status == 201, (status, raw)
                return json.loads(raw)

            team = create("groups", {"name": "Team", "path": "team", "visibility": "private"})
            sub = create("groups", {"name": "Sub", "path": "sub", "parent_id": team["id"],
                                    "visibility": "private"})
            nested = create("projects", {"name": "docs", "namespace_id": sub["id"],
                                         "initialize_with_readme": True, "visibility": "private"})
            assert nested["path_with_namespace"] == "team/sub/docs"
            deep_link = base + "/team/sub/docs/-/blob/main/README.md?ref_type=heads"
            assert context.request.get(deep_link, headers={"Accept": "application/json"}).status == 404
            peer = smoke.run(smoke.BINARY, "create-user", "peer", env=env).stdout.decode().strip()
            forbidden = context.request.get(deep_link, max_redirects=0, headers={
                "Accept": "text/html", "Authorization": smoke.auth("peer", peer),
            })
            assert forbidden.status == 404 and "location" not in forbidden.headers
            peer_password = secrets.token_urlsafe(24)
            set_password(peer_password, "peer")
            with browser.new_context() as outsider:
                guest_page = outsider.new_page()
                guest_page.goto(login_url)
                login = post_login(outsider.request, {"authenticity_token": form_token(guest_page),
                                                       "user[login]": "peer", "user[password]": peer_password})
                assert login.status == 303
                assert outsider.request.get(base + "/api/v4/user").json()["username"] == "peer"
                refused = outsider.request.get(deep_link, max_redirects=0, headers={"Accept": "text/html"})
                assert refused.status == 404 and "location" not in refused.headers
                assert [entry["name"] for entry in auth_cookies(outsider)] == ["forge_session"]

            external_origins = set()
            local = urlsplit(base).netloc

            def allow_local(route):
                destination = urlsplit(route.request.url)
                if destination.netloc == local and destination.scheme == "http":
                    route.continue_()
                else:
                    external_origins.add((destination.scheme, destination.netloc))
                    route.abort()

            context.route("**/*", allow_local)
            try:
                with page.expect_response(lambda response: response.url == deep_link) as navigation:
                    page.goto(deep_link)
                assert navigation.value.status == 302, navigation.value.status
                assert navigation.value.headers["location"] == "/users/sign_in"
                assert navigation.value.headers["cache-control"] == "no-store"
                assert page.url == base + "/users/sign_in"
                cookies = {entry["name"]: entry for entry in auth_cookies(context)}
                assert set(cookies) == {"forge_return_to", "forge_login_form"}
                state = cookies["forge_return_to"]
                assert state["name"] == "forge_return_to" and state["httpOnly"] and state["path"] == "/users"
                signin("intentionally-wrong")
                expect(page.get_by_role("alert")).to_be_visible()
                signin(password)
                page.wait_for_url(deep_link)
                expect(page.get_by_test_id("blob-viewer-file-content")).to_contain_text("docs")
                assert [entry["name"] for entry in auth_cookies(context)] == ["forge_session"]
                assert not external_origins, external_origins
            finally:
                context.unroute("**/*", allow_local)
            rotated = secrets.token_urlsafe(26)
            set_password(rotated)
            assert context.request.get(base + "/api/v4/user").status == 401
            signin(password)
            expect(page.get_by_role("alert")).to_be_visible()
            signin(rotated)
            page.wait_for_url(base + "/")
            assert context.request.get(base + "/api/v4/user").status == 200
            assert smoke.api(base, "/api/v4/user", credential)[0] == 200
            # Enforce expiration independently of whether the browser has discarded its cookie.
            smoke.run("psql", dsn, "-c", "UPDATE browser_sessions SET expires_at=now()-interval '1 second'", env=env)
            assert context.request.get(base + "/api/v4/user").status == 401
            signin(rotated)
            page.wait_for_url(base + "/")
            live_cookie = auth_cookies(context)[0]
            browser.close()
        backup = root / "backup"
        smoke.run(smoke.BINARY, "backup", "--repos", root / "repos", "--destination", backup, env=env)
        restored = root / "restored"
        restored.mkdir()
        with smoke.cluster(restored, env) as fresh_dsn:
            fresh = env | {"DATABASE_URL": fresh_dsn}
            smoke.run(smoke.BINARY, "restore", "--source", backup, "--repos", restored / "repos", env=fresh)
            count = smoke.run("psql", fresh_dsn, "-AtX", "-c", "SELECT count(*) FROM browser_sessions", env=fresh)
            assert count.stdout.strip() == b"0"
            with smoke.application(restored, fresh) as restored_base, sync_playwright() as driver:
                browser = driver.chromium.launch(**options)
                context = browser.new_context()
                context.add_cookies([live_cookie])
                assert context.request.get(restored_base + "/api/v4/user").status == 401
                page = context.new_page()
                page.goto(restored_base + "/users/sign_in")
                page.get_by_test_id("username-field").fill("alice")
                page.get_by_test_id("password-field").fill(rotated)
                page.get_by_test_id("sign-in-button").click()
                page.wait_for_url(restored_base + "/")
                assert context.request.get(restored_base + "/api/v4/user").status == 200
                browser.close()
    print("PASS: Chromium username/password, sign-in authenticity token, private project deep link, session-authenticated file commit, origin checks, logout, reset, expiration, independent Git tokens and restore with a new session")


CANCEL_PASSKEY = """
navigator.credentials.get = () => {
  sessionStorage.passkeyPrompts = Number(sessionStorage.passkeyPrompts || 0) + 1;
  return Promise.reject(new DOMException("cancelled", "NotAllowedError"));
};
"""


def switch_language_after_submission(root, env):
    """Changing the language must not repeat the submission that led to the current page."""
    mailbox = root / "mail"
    mailer = root / "local-sendmail"
    mailer.write_text('#!/bin/sh\numask 077\ncat >> "$FORGE_TEST_MAIL"\n')
    mailer.chmod(0o700)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    # Passkeys need HTTPS or localhost.
    base = f"http://localhost:{port}"
    env = env | {"FORGE_SENDMAIL": str(mailer), "FORGE_TEST_MAIL": str(mailbox), "FORGE_PUBLIC_URL": base}
    with smoke.cluster(root, env) as dsn:
        env["DATABASE_URL"] = dsn
        smoke.run(smoke.BINARY, "create-user", "alice", env=env)
        smoke.run(smoke.BINARY, "set-primary-email", "alice", "alice@example.test", env=env)
        subprocess.run([smoke.BINARY, "set-password", "alice"], input=secrets.token_urlsafe(24) + "\n",
                       text=True, env=env, check=True, capture_output=True)
        with smoke.application(root, env, port=port), sync_playwright() as driver:
            options = {"executable_path": env["CHROMIUM"]} if "CHROMIUM" in env else {}
            browser = driver.chromium.launch(**options)
            page = browser.new_page()
            page.add_init_script(CANCEL_PASSKEY)
            posts = []

            def record(request):
                if request.method == "POST":
                    posts.append(urlsplit(request.url).path)

            page.on("request", record)

            def switch(current, target, language):
                footer = page.locator("footer")
                footer.get_by_role("combobox", name=current).click()
                footer.get_by_role("option", name=target).click()
                expect(page.locator("html")).to_have_attribute("lang", language)

            def switch_both_ways(role, english, russian):
                expect(page.get_by_role(role)).to_have_text(english)
                switch("English", "Русский", "ru")
                expect(page.get_by_role(role)).to_have_text(russian)
                switch("Русский", "English", "en")
                expect(page.get_by_role(role)).to_have_text(english)

            page.goto(base + "/users/password/new")
            page.get_by_label("Email").fill("alice@example.test")
            page.get_by_role("button", name="Reset password").click()
            expect(page.get_by_role("status")).to_be_visible()
            for _ in range(60):
                if mailbox.exists():
                    break
                sleep(.1)
            # A repeated request would send a second message once the first is a minute old.
            smoke.run("psql", dsn, "-c", "UPDATE account_password_resets SET requested_at=now()-interval '2 minutes'",
                      env=env)
            switch_both_ways(
                "status",
                "If your email address exists in our database, "
                "you will receive a password recovery link in a few minutes.",
                "Если адрес зарегистрирован, вы получите ссылку для восстановления пароля.",
            )
            assert posts == ["/users/password"]
            assert mailbox.read_text().count("Subject: Reset password instructions") == 1

            token = mailbox.read_text().split("reset_password_token=")[1].split()[0]
            page.goto(f"{base}/users/password/edit?reset_password_token={token}")
            page.get_by_test_id("password-field").fill("a long first password")
            page.get_by_test_id("password-confirmation-field").fill("a long second password")
            page.get_by_test_id("change-password-button").click()
            switch_both_ways(
                "alert",
                "Enter matching passwords between 12 and 1024 bytes.",
                "Введите одинаковые пароли длиной от 12 до 1024 байт.",
            )
            assert posts == ["/users/password"] * 2 and token not in page.url
            for field in ("password-field", "password-confirmation-field"):
                page.get_by_test_id(field).fill("a long first password")
            page.get_by_test_id("change-password-button").click()
            page.wait_for_url(base + "/users/sign_in")

            posts.clear()
            page.get_by_test_id("passkey-login-button").click()
            expect(page.get_by_test_id("passkey-authentication-try-again")).to_be_enabled()

            def starts():
                return len(posts), page.evaluate("Number(sessionStorage.passkeyPrompts)")

            assert starts() == (1, 1)
            switch("English", "Русский", "ru")
            expect(page.get_by_role("alert")).to_have_text("Вход с ключом доступа не завершён.")
            expect(page.get_by_role("button", name="Попробовать снова")).to_be_visible()
            switch("Русский", "English", "en")
            expect(page.get_by_role("alert")).to_have_text("Passkey sign-in was not completed.")
            assert starts() == (1, 1)
            page.get_by_role("button", name="Try again").click()
            expect(page.get_by_test_id("passkey-authentication-try-again")).to_be_enabled()
            assert starts() == (2, 2)
            browser.close()
    print("PASS: a language change keeps the recovery message, the rejected password and the passkey retry")


if __name__ == "__main__":
    for check in (exercise, switch_language_after_submission):
        with tempfile.TemporaryDirectory(prefix="forge-browser-login-") as directory:
            check(Path(directory), os.environ.copy())
