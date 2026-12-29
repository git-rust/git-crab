"""Exercise the upstream CE appearance, language and text editor controls."""

import os
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in

PREFERENCES = "/-/profile/preferences"


def appearance(page, base):
    def save(control):
        with page.expect_response(
            lambda response: response.url == base + PREFERENCES
            and response.request.method in ("POST", "PUT")
        ) as update:
            control.click()
        assert update.value.ok

    def expect_theme(expected):
        response = page.request.get(base + "/api/v4/user")
        assert response.status == 200
        theme = response.json()["theme_id"]
        assert type(theme) is int and theme == expected

    def background():
        return page.locator("html").evaluate(
            'el => getComputedStyle(el).getPropertyValue("--gl-background-color-default").trim()'
        )

    def mode(name, css):
        save(page.locator("#color-mode").get_by_role("button", name=name, exact=True))
        expect(page.locator("html." + css)).to_have_count(1)
        expect(page.locator("#color-mode button.selected")).to_have_text(name)
        assert page.evaluate("window.gon.user_color_mode") == css

    expect(page.locator("html.gl-system.ui-neutral")).to_have_count(1)
    expect_theme(3)
    expect(page.locator("#color-mode button.selected")).to_have_text("Auto")
    expect(page.locator("#application-theme .preview svg")).to_have_count(6)
    expect(page.locator("#user_layout_fixed")).to_be_checked()
    container = page.locator(".content-wrapper .container-fluid").first
    width = container.bounding_box()["width"]
    light = background()
    assert light
    mode("Dark", "gl-dark")
    expect_theme(3)
    dark = background()
    assert dark and dark != light
    save(page.locator("label[for=user_theme_id_4]"))
    expect(page.locator("html.ui-blue")).to_have_count(1)
    expect_theme(4)
    # CE tints dark surfaces with the selected theme.
    dark = background()
    assert dark and dark != light
    save(page.locator("label[for=user_layout_fluid]"))
    expect(page.locator(".content-wrapper .container-limited")).to_have_count(0)
    assert container.bounding_box()["width"] > width
    for path in ("/dashboard/projects", "/alice/example", "/-/user_settings/profile", PREFERENCES):
        page.goto(base + path)
        expect(page.locator("html.gl-dark.ui-blue")).to_have_count(1)
        expect(page.locator(".content-wrapper .container-limited")).to_have_count(0)
        assert background() == dark
    page.emulate_media(color_scheme="dark")
    mode("Light", "gl-light")
    assert background() == light
    mode("Auto", "gl-system")
    assert background() == dark
    page.emulate_media(color_scheme="light")
    expect(page.locator("html.gl-dark")).to_have_count(0)
    assert background() == light
    expect(page.locator("#user_theme_id_4")).to_be_checked()
    expect_theme(4)
    expect(page.locator("#user_layout_fluid")).to_be_checked()
    for field, invalid in (("layout", "full"), ("theme_id", "6"), ("color_mode_id", "0")):
        denied = page.request.put(base + PREFERENCES, form={f"user[{field}]": invalid}, headers={"Origin": base})
        assert denied.status == 422
    expect_theme(4)
    updated = page.request.put(base + PREFERENCES, form={"user[theme_id]": "1"}, headers={"Origin": base})
    assert updated.ok
    page.reload()
    expect(page.locator("html.gl-system.ui-indigo")).to_have_count(1)
    expect_theme(1)
    expect(page.locator("#user_layout_fluid")).to_be_checked()
    page.goto(base + "/alice/example")
    page.emulate_media(color_scheme="dark")
    expect(page.locator("html.gl-system.gl-dark.ui-indigo")).to_have_count(1)
    assert background() != light
    page.emulate_media(color_scheme="light")
    expect(page.locator("html.gl-dark")).to_have_count(0)
    page.goto(base + PREFERENCES)
    expect(page.locator("#color-mode button.selected")).to_have_text("Auto")


def project_shortcuts(page, base):
    checkbox = page.get_by_label("Show shortcut buttons above files on project overview")
    keyboard = page.get_by_label("Enable keyboard shortcuts")
    project = base + "/alice/example"
    expect(checkbox).to_be_checked()
    expect(keyboard).to_be_checked()
    for visible in (False, True):
        checkbox.press("Space")
        keyboard.press("Space")
        with page.expect_response(base + PREFERENCES) as saved:
            page.get_by_role("button", name="Save changes").click()
        assert saved.value.ok
        page.goto(project)
        sidebar = page.get_by_test_id("project-page-sidebar")
        expect(sidebar.get_by_test_id("project-buttons")).to_have_count(int(visible))
        expect(sidebar.get_by_role("link", name="1 Commit", exact=True)).to_be_visible()
        assert page.evaluate("window.gon.keyboard_shortcuts_enabled") is visible
        page.goto(base + PREFERENCES)
        expect(checkbox).to_be_checked(checked=visible)
        expect(keyboard).to_be_checked(checked=visible)
    for field in ("project_shortcut_buttons", "keyboard_shortcuts_enabled"):
        assert page.request.put(base + PREFERENCES, form={f"user[{field}]": "2"},
                                headers={"Origin": base}).status == 422


def exercise(root, env):
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        token = smoke.run(smoke.BINARY, "create-user", "alice", env=env).stdout.decode().strip()
        secret = password(env, "alice")

        with smoke.application(root, env) as base, sync_playwright() as driver:
            status, _ = smoke.api(base, "/api/v4/projects", smoke.auth("alice", token), "POST",
                                  {"name": "example", "initialize_with_readme": True,
                                   "builds_access_level": "disabled"})
            assert status == 201
            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
            page = browser.new_page(color_scheme="light", viewport={"width": 1800, "height": 960})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            sign_in(page, base, "alice", secret)
            page.get_by_test_id("user-menu-toggle").click()
            page.get_by_test_id("preferences-item").click()
            expect(page).to_have_url(base + PREFERENCES)
            expect(page.locator("body")).to_have_attribute("data-page", "profiles:preferences:show")
            expect(page.locator("html")).to_have_attribute("lang", "en")
            project_shortcuts(page, base)
            page.goto(base + "/alice/example")
            buttons = page.get_by_test_id("project-buttons")
            setup = buttons.get_by_role("button", name="Set up CI/CD")
            expect(setup).to_be_disabled()
            reason = setup.locator("..")
            reason.focus()
            expect(reason).to_be_focused()
            expect(reason).to_have_attribute("title", "CI/CD is disabled for this project")
            reason.hover()
            expect(page.get_by_role("tooltip")).to_contain_text("CI/CD is disabled for this project")
            page.goto(base + PREFERENCES)
            appearance(page, base)
            form = page.locator("#profile-preferences-form")
            enabled = form.get_by_label("Enable default text editor")
            plain = form.locator("#user_text_editor_plain_text_editor")
            enabled.press("Space")
            expect(plain).to_be_disabled()
            enabled.press("Space")
            # The CE profile bundle immediately submits changes to radio fields.
            with page.expect_response(base + PREFERENCES) as editor_save:
                form.locator("label[for=user_text_editor_plain_text_editor]").click()
            assert editor_save.value.ok
            expect(plain).to_be_checked()
            form.get_by_role("combobox", name="Language English").click()
            page.get_by_role("option", name="Russian", exact=False).click()
            with page.expect_response(base + PREFERENCES) as language_save:
                form.get_by_role("button", name="Save changes").click()
            assert language_save.value.ok
            expect(page.get_by_text("Preferences saved.").last).to_be_visible()
            assert page.request.get(base + "/api/v4/user").json()["preferred_language"] == "ru"
            page.reload()
            expect(page.locator("html")).to_have_attribute("lang", "ru")
            expect(plain).to_be_checked()
            expect(form.locator('input[name="user[preferred_language]"]')).to_have_value("ru")

            assert page.request.put(base + PREFERENCES, form={"user[preferred_language]": "en"},
                                    headers={"Origin": "https://different.example"}).status == 403
            assert page.request.put(base + PREFERENCES, form={"user[preferred_language]": "unknown"},
                                    headers={"Origin": base}).status == 422
            with browser.new_context(viewport={"width": 390, "height": 844}) as fresh:
                tab = fresh.new_page()
                tab.goto(base + "/explore/projects")
                expect(tab.locator("html.gl-system.ui-neutral")).to_have_count(1)
                sign_in(tab, base, "alice", secret)
                tab.goto(base + PREFERENCES)
                expect(tab.locator("#color-mode button.selected")).to_be_visible()
                assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
                tab.goto(base + "/alice/example/-/releases/new")
                expect(tab.locator("html")).to_have_attribute("lang", "ru")
                expect(tab.locator("html.gl-system.ui-indigo")).to_have_count(1)
                expect(tab.locator(".content-wrapper .container-limited")).to_have_count(0)
                assert tab.evaluate("window.gon.text_editor") == "plain_text_editor"
            assert not errors, errors
            browser.close()
    print("PASS: CE color modes, theme, layout, language, text editor and same-origin validation")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-preferences-") as directory:
        exercise(Path(directory), os.environ.copy())
