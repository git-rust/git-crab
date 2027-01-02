"""Exercise the home and project dashboard on real PG, Chromium and Git."""
import json
import os
import secrets
import subprocess
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password as set_password, sign_in


def check_empty_dashboards(browser, base, env):
    for name in ("operator", "newcomer"):
        smoke.run(smoke.BINARY, "create-user", name, env=env)
        if name == "operator":
            smoke.run(smoke.BINARY, "grant-instance-admin", name, env=env)
        with browser.new_context(locale="en-US") as context:
            page = context.new_page()
            sign_in(page, base, name, set_password(env, name))
            expect(page.get_by_test_id("flash-container")).to_have_count(1)
            html = page.request.get(base + "/").text()
            assert html.count('id="js-global-alerts"') == 1
            if name == "newcomer":
                expect(page.get_by_test_id("homepage-greeting-header")).to_be_visible()
                expect(page.get_by_test_id("greeting-message")).to_be_visible()
                checked = 0
                for image in page.locator("img:visible").all():
                    src = image.evaluate("img => img.src")
                    if src.startswith(base + "/"):
                        assert page.request.get(src, max_redirects=0).status == 200
                        expect(image).to_have_js_property("complete", True)
                        assert image.evaluate("img => img.naturalWidth") > 0
                        checked += 1
                assert checked > 0
                page.goto(base + "/dashboard/projects")
            expect(page.get_by_test_id("welcome-title-content")).to_be_visible()


def application(root, env):
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        tokens = {
            name: smoke.run(smoke.BINARY, "create-user", name, env=env).stdout.decode().strip()
            for name in ("alice", "bob")
        }
        users = {name: smoke.auth(name, token) for name, token in tokens.items()}
        password = secrets.token_urlsafe(24)
        subprocess.run([smoke.BINARY, "set-password", "alice"], input=password+"\n", text=True,
                       env=env, check=True, stdout=subprocess.DEVNULL)
        with smoke.application(root, env) as base:
            def api(path, who=None, method="GET", data=None):
                code, raw = smoke.api(base, path, users.get(who), method, data)
                assert 200 <= code < 300, (path, code, raw[:400])
                return json.loads(raw) if raw else None

            def project(name, owner, visibility="private"):
                return api("/api/v4/projects", owner, "POST", {
                    "name": name, "path": name, "visibility": visibility, "initialize_with_readme": True,
                })

            private = project("confidential", "alice")
            shared = project("shared-example", "bob", "public")
            archived = project("retired", "alice")
            api("/api/v4/projects/"+str(archived["id"])+"/archive", "alice", "POST")
            api("/api/v4/projects/"+str(shared["id"])+"/star", "alice", "POST")
            api("/api/v4/projects/"+str(private["id"])+"/issues", "alice", "POST", {"title":"Show on home"})
            result = lambda tab, user: api("/api/dashboard/projects?tab="+tab, user)
            suggestions = "/search/autocomplete?term=confidential&filter=search&scope=projects"
            assert [item["id"] for item in api(suggestions, "alice")] == [private["id"]]
            assert api(suggestions, "bob") == []
            assert api(suggestions) == []
            assert result("personal", "alice")["counts"]["personal"] == 1
            assert [p["name"] for p in result("inactive", "alice")["items"]] == ["retired"]
            assert [p["name"] for p in result("starred", "alice")["items"]] == ["shared-example"]
            assert result("contributed", "alice")["items"][0]["id"] == private["id"]
            assert result("contributed", "bob")["items"] == [] or all(
                p["name"] == "shared-example" for p in result("contributed", "bob")["items"])
            anon = result("explore-active", None)
            assert anon["viewer"] is None and anon["counts"] == {}
            assert [p["name"] for p in anon["items"]] == ["shared-example"]
            assert smoke.api(base, "/api/dashboard/projects?tab=inactive")[0] == 401
            assert result("personal&namespace_path=alice&visibility_level=public", "alice")["total"] == 0
            assert smoke.api(base,"/api/dashboard/projects?sort=unknown",users["alice"])[0] == 400
            assert any("Show on home" in e["title"] for e in api("/api/dashboard/activity","alice"))
            assert all("Show on home" not in e["title"] for e in api("/api/dashboard/activity","bob"))
            with sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
                page = browser.new_page(locale="en-US")
                page.goto(base+"/users/sign_in")
                page.get_by_test_id("username-field").fill("alice")
                page.get_by_test_id("password-field").fill(password)
                page.get_by_test_id("sign-in-button").click()
                expect(page).to_have_url(base+"/")
                expect(page.locator("body")).to_have_attribute("data-page", "dashboard:projects:index")
                # The CE quick access widget initially shows frequently visited projects.
                with page.expect_response(lambda r:r.url==base+"/-/track_namespace_visits" and r.status==200):
                    page.get_by_role("link",name="alice / confidential",exact=True).click()
                page.goto(base+"/alice/confidential/-/work_items/1")
                page.goto(base+"/dashboard/home")
                expect(page.locator("body")).to_have_attribute("data-page", "dashboard:home")
                recent=page.get_by_test_id("homepage-quick-access-widget")
                expect(recent.get_by_role("link",name="Show on home")).to_be_visible()
                expect(page.get_by_test_id("greeting-name")).to_have_text("alice")
                expect(page.get_by_text("All your to-do items are done.",exact=False)).to_be_visible()
                activity=page.get_by_test_id("homepage-activity-widget")
                expect(activity.get_by_role("link",name="#1")).to_have_attribute("href","/alice/confidential/-/work_items/1")
                expect(activity.locator(".event-target-title")).to_contain_text("Show on home")
                setup=page.get_by_test_id("homepage-use-gitlab-locally-widget")
                setup.get_by_test_id("remove-button").click()
                expect(setup).to_have_count(0)
                page.get_by_text("Undo",exact=True).click()
                expect(setup).to_be_visible()
                page.get_by_role("tab",name="Build failed").click()
                expect(page.get_by_text("Sorry, your filter produced no results")).to_be_visible()
                page.get_by_role("tab", name="Projects", exact=True).click()
                expect(page.get_by_test_id("homepage-quick-access-widget").get_by_role("link", name="alice / confidential")).to_be_visible()
                activity.get_by_role("link",name="All activity").click()
                expect(page.locator("body")).to_have_attribute("data-page","dashboard:activity")
                page.locator("#issue_event_filter").click()
                expect(page.locator(".event-target-title")).to_contain_text("Show on home")
                page.get_by_role("tab",name="Starred projects").click()
                expect(page).to_have_url(base+"/dashboard/activity?filter=starred")
                expect(page.get_by_role("heading",name="No activities found")).to_be_visible()
                expect(page.locator(".event-target-title")).to_have_count(0)
                page.goto(base+"/dashboard/projects")
                expect(page.get_by_role("heading",name="Projects",exact=True)).to_be_visible()
                page.get_by_test_id("projects-dashboard-tab-title").filter(has_text="Starred").click()
                expect(page).to_have_url(base+"/dashboard/projects/starred")
                expect(page.get_by_role("link",name="bob / shared-example",exact=True)).to_be_visible()
                page.get_by_test_id("filtered-search-term-input").fill("no-such-project")
                page.locator("main").get_by_test_id("search-button").click()
                expect(page.get_by_role("heading",name="No results found")).to_be_visible()
                page.get_by_test_id("new-project-button").click()
                page.get_by_test_id("panel-link").filter(has_text="Create blank project").click()
                page.get_by_test_id("project-name").fill("Desk Project")
                page.get_by_test_id("select-namespace-dropdown").click()
                page.get_by_role("option").filter(has_text="alice").click()
                expect(page.get_by_test_id("project-path")).to_have_value("desk-project")
                page.get_by_test_id("project-create-button").click()
                expect(page).to_have_url(base+"/alice/desk-project")
                assert smoke.git(env, "ls-remote", base+"/alice/desk-project.git","refs/heads/main",
                                 credentials=users["alice"]).stdout
                anonymous = browser.new_page()
                assert anonymous.goto(base+"/explore").status == 200
                expect(anonymous).to_have_url(base+"/explore/projects/active")
                expect(anonymous.get_by_role("link",name="bob / shared-example",exact=True)).to_be_visible()
                expect(anonymous.get_by_text("alice / confidential")).to_have_count(0)
                anonymous.goto(base+"/dashboard/projects/personal")
                expect(anonymous).to_have_url(base+"/users/sign_in")
                check_empty_dashboards(browser, base, env)
                browser.close()
    print("PASS: Chromium home/activity, canonical project tabs, search, personal/inactive/starred/contributed membership, private ACL, anonymous explore, create blank project and clone")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-dashboard-") as tmp:
        application(Path(tmp), os.environ.copy())
