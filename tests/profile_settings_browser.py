"""Exercise the native profile form on disposable Forge PostgreSQL and Chromium."""

from datetime import datetime
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

import smoke
import work_item_session

SETTINGS = "/-/user_settings/profile"
CHANGE = {
    "name": "Forge Example & QA",
    "pronouns": "they/them",
    "pronunciation": "FORJ ig-ZAM-puhl",
    "website_url": "https://example.test/forge",
    "location": "City, country",
    "job_title": "Profile tester",
    "company": "Forge Labs",
    "bio": "Test bio with ampersand & newline.\nSecond line.",
    "linkedin": "forge-example",
    "twitter": "@forgeexample",
    "discord": str(123_456_789_012_345_678),
    "bluesky": "did:plc:aaaaaaaaaaaaaaaaaaaaaaaa",
    "mastodon": "@forge@social.example.test",
    "github": "forge-example",
    "orcid": "0000-0000-0000-0001",
}


def session(browser, base, viewport, external, mobile=False):
    context = browser.new_context(locale="en-US", timezone_id="UTC", viewport=viewport,
                                  color_scheme="light", reduced_motion="reduce",
                                  is_mobile=mobile, has_touch=mobile)

    def only_forge(route):
        url = route.request.url
        if url.startswith(base + "/"):
            route.continue_()
        else:
            parsed = urlsplit(url)
            external.add((parsed.scheme, parsed.hostname))
            route.abort()

    context.route("**/*", only_forge)
    return context


def open_form(page, base):
    assert page.goto(base + SETTINGS).status == 200
    form = page.get_by_test_id("form-ready")
    expect(form.get_by_role("heading", name="Main settings")).to_be_visible()
    return form


def choose_zone(form, query):
    settings = form.locator(".user-time-preferences")
    settings.get_by_test_id("base-dropdown-toggle").press("Enter")
    search = settings.get_by_test_id("listbox-search-input")
    search.fill(query)
    option = settings.get_by_role("option").filter(has_text=query)
    expect(option).to_have_count(1)
    option.press("Enter")


def field(form, name):
    return form.locator(f'[name="user[{name}]"]')


def save(page, form, base):
    with page.expect_response(lambda response: urlsplit(response.url).path == SETTINGS and
                             response.request.method == "POST") as result:
        form.get_by_role("button", name="Update profile settings").press("Enter")
    response = result.value
    assert response.status == 200 and page.url == base + SETTINGS
    return response.json()


def capture(page, form, name):
    if output := os.environ.get("FORGE_PROFILE_ARTIFACTS"):
        destination = Path(output)
        destination.mkdir(parents=True, exist_ok=True)
        page.evaluate("document.fonts.ready")
        page.screenshot(path=destination / f"forge-profile-{name}.png",
                        mask=[form.locator("input:not([type=hidden]), textarea, .avatar-image")])


def saved_zone_profile(owner, base, timezone):
    def clock(at):
        suffix = "AM" if at.hour < 12 else "PM"
        return f"{at.hour % 12 or 12}:{at.minute:02d} {suffix}"

    zone = ZoneInfo(timezone)
    before = datetime.now(zone)
    response = owner.request.get(base + "/api/v4/user")
    after = datetime.now(zone)
    assert response.status == 200
    profile = response.json()
    assert "timezone" not in profile
    assert profile["local_time"] in (clock(before), clock(after))
    return profile


def exercise(root, env):
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        smoke.run(smoke.BINARY, "create-user", "alice", env=env)
        smoke.run(smoke.BINARY, "create-user", "peer", env=env)
        password = work_item_session.password(env, "alice")
        peer_password = work_item_session.password(env, "peer")
        external = set()
        large = {"width": 1440, "height": 1000}
        small = {"width": 390, "height": 844}
        with smoke.application(root, env) as base, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
            with session(browser, base, large, external) as owner, session(browser, base, large, external) as peer:
                page = owner.new_page()
                work_item_session.sign_in(page, base, "alice", password)
                form = open_form(page, base)
                capture(page, form, "desktop")
                assert owner.request.get(base + "/api/v4/user").json()["local_time"] is None
                assert field(form, "name").input_value() == "alice"
                assert not field(form, "id").is_editable()
                identifier = int(field(form, "id").input_value())
                expect(form.get_by_role("heading", name="Public avatar")).to_be_visible()
                avatar = form.locator(".avatar-image img")
                expect(avatar).to_have_attribute("src", re.compile(r"^/assets/no_avatar-[a-f0-9]{64}\.png$"))
                expect(avatar).to_have_js_property("complete", True)
                choose = form.get_by_role("button", name="Choose file")
                expect(choose).to_be_visible()
                assert choose.bounding_box()["x"] > avatar.bounding_box()["x"]
                search = page.locator("main").get_by_placeholder("Search page")
                search.fill("Time settings")
                expect(form.get_by_role("heading", name="Time settings")).to_be_visible()
                expect(choose).to_be_hidden()
                search.clear()
                expect(choose).to_be_visible()
                expect(form.locator("#user_avatar-trigger")).to_be_enabled()
                choose_zone(form, "New York")
                form.get_by_label("Include private contributions on your profile").check()
                form.get_by_label("Notify me when I am awarded an achievement").uncheck()
                status_message = "Reviewing the profile form"
                form.get_by_role("textbox", name="Status message").fill(status_message)

                field(form, "discord").fill("123")
                expect(form.get_by_text("Discord ID is too short", exact=False)).to_be_visible()
                for name, value in CHANGE.items():
                    field(form, name).fill(value)
                private = form.get_by_role("checkbox", name=re.compile("Don't display activity"))
                private.press("Space")
                expect(private).to_be_checked()
                assert save(page, form, base)["message"] == "Profile was successfully updated"
                expect(page.get_by_text("Profile was successfully updated", exact=True)).to_be_visible()
                own = saved_zone_profile(owner, base, "America/New_York")
                for name in ("name", "pronouns", "website_url", "location", "job_title", "bio", "discord"):
                    assert own[name] == CHANGE[name], name
                assert own["organization"] == CHANGE["company"]
                assert own["private_profile"] is True

                form = open_form(page, base)
                expect(form.get_by_role("textbox", name="Status message")).to_have_value(status_message)
                for name, value in CHANGE.items():
                    expect(field(form, name)).to_have_value(value)
                expect(form.get_by_role("checkbox", name=re.compile("Don't display activity"))).to_be_checked()
                field(form, "bio").fill("Do not store this if Discord is invalid")
                field(form, "discord").fill("invaliddiscordidabc")
                rejected = save(page, form, base)
                assert rejected["status"] == "error" and "discord" in rejected["message"].lower()
                expect(page.get_by_role("alert")).to_contain_text(re.compile("discord", re.IGNORECASE))
                assert owner.request.get(base + "/api/v4/user").json()["bio"] == CHANGE["bio"]
                invalid_zone = owner.request.put(
                    base + SETTINGS, form={"user[timezone]": "Unknown/Zone", "user[bio]": "Rejected"},
                    headers={"Origin": base, "Accept": "application/json"},
                )
                assert invalid_zone.status == 200
                assert invalid_zone.json() == {"status": "error", "message": "Time zone is invalid"}
                partial = owner.request.put(base + SETTINGS, form={"user[location]": "Updated city"},
                                            headers={"Origin": base, "Accept": "application/json"})
                assert partial.status == 200 and partial.json()["message"] == "Profile was successfully updated"
                reread = saved_zone_profile(owner, base, "America/New_York")
                assert reread["location"] == "Updated city"
                assert (reread["name"], reread["bio"], reread["organization"], reread["private_profile"]) == (
                    CHANGE["name"], CHANGE["bio"], CHANGE["company"], True,
                )

                other_page = peer.new_page()
                work_item_session.sign_in(other_page, base, "peer", peer_password)
                public = peer.request.get(base + f"/api/v4/users/{identifier}").json()
                assert public["name"] == CHANGE["name"] and public["bio"] == CHANGE["bio"]
                assert {"private_profile", "timezone"}.isdisjoint(public)
                [basic] = peer.request.get(base + "/api/v4/users?username=alice").json()
                assert basic["id"] == identifier and {"local_time", "timezone"}.isdisjoint(basic)
                assert peer.request.get(base + "/api/v4/user").json()["local_time"] is None
                peer_body = {
                    "_method": "put", "user[id]": str(identifier), "user[bio]": "Peer's own settings",
                    "user[timezone]": "Asia/Kathmandu",
                }
                posted = peer.request.post(base + SETTINGS, form=peer_body,
                                           headers={"Origin": base, "Accept": "application/json"})
                assert posted.status == 200 and posted.json()["message"] == "Profile was successfully updated"
                assert saved_zone_profile(peer, base, "Asia/Kathmandu")["bio"] == peer_body["user[bio]"]
                assert saved_zone_profile(owner, base, "America/New_York")["bio"] == CHANGE["bio"]
                assert owner.request.post(base + SETTINGS, form=peer_body, headers={"Origin": "https://other.test"}).status == 403
                with session(browser, base, large, external) as anonymous:
                    assert anonymous.request.get(base + "/api/v4/user").status == 401
                    guest = anonymous.request.get(base + SETTINGS, headers={"Accept": "text/html"}, max_redirects=0)
                    assert guest.status == 302 and guest.headers["location"] == "/users/sign_in"
                    assert anonymous.request.post(base + SETTINGS, form=peer_body, headers={"Origin": base}).status == 401

            with session(browser, base, small, external, mobile=True) as mobile:
                page = mobile.new_page()
                work_item_session.sign_in(page, base, "alice", password)
                form = open_form(page, base)
                expect(field(form, "bio")).to_have_value(CHANGE["bio"])
                capture(page, form, "mobile")
                for name in ("bio", "location", "github", "discord"):
                    field(form, name).fill("")
                control = form.get_by_role("checkbox", name=re.compile("Don't display activity"))
                control.press("Space")
                expect(control).not_to_be_checked()
                form.get_by_role("button", name="Clear status", exact=True).press("Enter")
                assert save(page, form, base)["message"] == "Profile was successfully updated"
                view = open_form(page, base)
                expect(view.get_by_label("Time zone",exact=True)).to_have_value("America/New_York")
                expect(view.get_by_label("Include private contributions on your profile")).to_be_checked()
                expect(view.get_by_label("Notify me when I am awarded an achievement")).not_to_be_checked()
                expect(view.get_by_role("textbox", name="Status message")).to_have_value("")
                for name in ("bio", "location", "github", "discord"):
                    expect(field(view, name)).to_have_value("")
                expect(view.get_by_role("checkbox", name=re.compile("Don't display activity"))).not_to_be_checked()
                assert page.locator(".profile-settings").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                choose_zone(view, "Default time zone")
                assert save(page, view, base)["message"] == "Profile was successfully updated"
                expect(open_form(page, base).get_by_label("Time zone", exact=True)).to_have_value("")
                assert mobile.request.get(base + "/api/v4/user").json()["local_time"] is None
            assert not external, external
            browser.close()
    print("PASS: native profile form desktop/mobile, keyboard/status, profile persistence and clearing, public API, validation and account isolation")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-profile-browser-") as directory:
        exercise(Path(directory), os.environ.copy())
