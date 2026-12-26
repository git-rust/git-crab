"""CE Basic Search, sidebar counts, scoped results and confidential work items."""

import json
import os
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in


def exercise(root, env):
    with smoke.cluster(root, env) as db:
        env = env | {"DATABASE_URL": db}
        owner = smoke.run(smoke.BINARY, "create-user", "owner", env=env).stdout.decode().strip()
        smoke.run(smoke.BINARY, "create-user", "atlasreader", env=env)
        with smoke.application(root, env) as base, sync_playwright() as driver:
            def create(endpoint, data):
                code, raw = smoke.api(base, "/api/v4/" + endpoint, "Bearer " + owner, "POST", data)
                assert code == 201, (endpoint, code)
                return json.loads(raw)

            group = create("groups", {"name": "Atlas team", "path": "atlasspace"})
            private = create("projects", {"namespace_id": group["id"], "name": "atlasprivate",
                                          "initialize_with_readme": True})
            public = create("projects", {"name": "atlaspublic", "visibility": "public",
                                         "initialize_with_readme": True})
            project = "projects/" + str(private["id"])
            other = "projects/" + str(public["id"])
            create(project + "/issues", {"title": "Atlas private work"})
            create(project + "/repository/files/change", {
                "branch": "topic", "start_branch": "main", "content": "change", "commit_message": "Start review",
            })
            create(project + "/merge_requests", {
                "title": "Atlas review", "source_branch": "topic", "target_branch": "main",
            })
            create(project + "/milestones", {"title": "Atlas milestone"})
            create(other + "/issues", {"title": "Atlas public work"})
            create(other + "/issues", {"title": "Atlas <private>", "confidential": True})

            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
            page = browser.new_page(base_url=base, locale="en-US")
            sign_in(page, base, "owner", password(env, "owner"))
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            start = "/search?search=atlas"
            page.get_by_test_id("super-topbar-search-button").click()
            page.get_by_test_id("global-search-input").fill("atlas")
            page.locator('a[href*="/search?"][href*="search=atlas"]').first.click()
            expect(page.locator("body")).to_have_attribute("data-page", "search:show")
            results = page.locator(".js-search-results")
            expect(results).to_contain_text("atlasprivate")
            expect(results).to_contain_text("atlaspublic")
            expect(results.locator(".project-row").first).to_have_css("display", "table-row")
            tabs = page.get_by_test_id("search-filter")
            expect(tabs).to_contain_text("Work items")
            for scope, text, count in [
                ("groups", "Atlas team", "1"),
                ("work_items", "Atlas <private>", "3"),
                ("merge_requests", "Atlas review", "1"),
                ("milestones", "Atlas milestone", "1"),
                ("users", "atlasreader", "1"),
            ]:
                response = page.request.get(f"/search/count?search=atlas&scope={scope}")
                assert response.ok and response.json()["count"] == count, scope
                tabs.locator(f'a[href*="scope={scope}"]').click()
                expect(results).to_contain_text(text)
            page.goto(start + f"&project_id={private['id']}&scope=work_items")
            expect(results).to_contain_text("Atlas private work")
            expect(results).not_to_contain_text("Atlas public work")
            page.goto(start + "&scope=work_items&confidential=yes")
            expect(results).to_contain_text("Atlas <private>")
            expect(results).not_to_contain_text("Atlas public work")
            page.goto(start + "&scope=merge_requests&state=closed")
            expect(page.get_by_role("heading", name="No results found")).to_be_visible()
            guest = browser.new_page(base_url=base, locale="en-US")
            guest.goto(start)
            expect(guest.locator(".js-search-results")).to_contain_text("atlaspublic")
            expect(guest.locator(".js-search-results")).not_to_contain_text("atlasprivate")
            guest.goto(start + "&scope=work_items")
            expect(guest.locator(".js-search-results")).to_contain_text("Atlas public work")
            assert "Atlas private work" not in guest.content() and "Atlas &lt;private&gt;" not in guest.content()
            assert guest.request.get("/search/count?search=atlas&scope=work_items").json()["count"] == "1"
            assert guest.request.get(start + f"&project_id={private['id']}").status == 404
            assert guest.request.get(start + "&scope=users").status == 404
            create(project + "/repository/files/extra", {
                "branch": "second", "start_branch": "main", "content": "other", "commit_message": "Another review",
            })
            create(project + "/merge_requests", {
                "title": "Atlas second", "source_branch": "second", "target_branch": "main",
            })
            scope = f"&project_id={private['id']}&scope=merge_requests"
            for index, (side, branch) in enumerate([("source", "topic"), ("target", "main")]):
                endpoint = f"/-/autocomplete/merge_request_{side}_branches.json?project_id={private['id']}"
                assert guest.request.get(endpoint).json() == []
                page.goto(start + scope)
                form = page.get_by_role("form", name="Search filters")
                form.get_by_role("button", name="Search", exact=True).nth(index).click()
                picker = form.get_by_role("combobox", name="Search", exact=True)
                option = form.get_by_role("option", name=branch, exact=True)
                expect(option).to_be_visible()
                expect(picker).to_be_focused()
                picker.fill("unmatched")
                expect(form.get_by_text("No matching results", exact=True)).to_be_visible()
                picker.fill(branch)
                expect(option).to_be_visible()
                expect(form.get_by_role("option")).to_have_count(1)
                option.click()
                form.get_by_role("button", name="Apply", exact=True).click()
                param = f"{side}_branch={branch}"
                page.wait_for_url(lambda url: param in url)
                rest = page.request.get(f"/api/v4/{project}/merge_requests?{param}").json()
                assert len(rest) == index + 1
                for _ in range(2):
                    expect(results.get_by_role("link", name="Atlas")).to_have_count(len(rest))
                    for review in rest:
                        expect(results.get_by_role("link", name=review["title"])).to_have_attribute(
                            "href", f"/{private['path_with_namespace']}/-/merge_requests/{review['iid']}")
                    expect(tabs.locator('a[href*="scope=merge_requests"]')).to_contain_text(str(len(rest)))
                    assert page.reload().status == 200
                excluded = f"/search/count?search=atlas{scope}&state=opened&not[{side}_branch]={branch}"
                assert page.request.get(excluded).json()["count"] == str(2 - len(rest))
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(start)
            expect(page.get_by_role("button", name="Filters", exact=True)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.goto("/search?search=%3Cscript%3E")
            expect(page.get_by_test_id("empty-state-description")).to_contain_text("<script>")
            assert not errors, errors
            browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gitcrab-search-") as directory:
        exercise(Path(directory), os.environ.copy())
    print("PASS: CE search tabs, counts, filters, project context, guest and confidential visibility")
