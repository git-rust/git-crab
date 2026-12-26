"""Exercise the CE project merge request list with two different sort orders."""
import os
from pathlib import Path
import re
import tempfile

import gitlab
from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in


def exercise(root):
    env = os.environ.copy()
    with smoke.cluster(root, env) as db:
        env["DATABASE_URL"] = db
        token = smoke.run(smoke.BINARY, "create-user", "owner", env=env).stdout.decode().strip()
        with smoke.application(root, env) as base, sync_playwright() as pw:
            gl = gitlab.Gitlab(base, private_token=token)
            project = gl.projects.create({"name": "reviews", "initialize_with_readme": True})
            for name in ("zulu", "alpha"):
                project.commits.create({
                    "branch": name, "start_branch": "main", "commit_message": name,
                    "actions": [{"action": "create", "file_path": name, "content": name}],
                })
                project.mergerequests.create({"title": "Review " + name, "source_branch": name,
                                              "target_branch": "main"})
            url = project.web_url + "/-/merge_requests"
            browser = pw.chromium.launch(executable_path=env["CHROMIUM"])
            context = browser.new_context(viewport={"width": 1440, "height": 844})
            page = context.new_page()
            expect.set_options(timeout=15000)
            sign_in(page, base, "owner", password(env, "owner"))
            assert page.goto(url).status == 200
            rows = page.get_by_role("link", name="Review zulu", exact=True)
            expect(rows.first).to_be_visible()

            def check(tab, closed):
                selection = "Closed 0" if closed else "Open"
                expect(tab.get_by_role("tab", name=selection, selected=True)).to_be_visible()
                links = tab.get_by_role("link", name="Review zulu", exact=True)
                if closed:
                    expect(tab.get_by_role("link", name=re.compile(r"^Review "))).to_have_count(0)
                else:
                    expect(links).to_have_count(1)
                    expect(links).to_have_attribute("href", "/owner/reviews/-/merge_requests/1")
                    expect(tab.get_by_role("link", name="Review alpha", exact=True)).to_have_count(0)

            for closed in (False, True):
                if closed:
                    page.goto(url)
                    page.get_by_test_id("closed-issuables-tab").click()
                    page.wait_for_url(lambda u: "state=closed" in u)
                else:
                    search = page.get_by_role("textbox", name="Search")
                    search.click()
                    page.keyboard.type("zulu")
                    page.get_by_role("button", name="Search", exact=True).click()
                    page.wait_for_url(lambda u: "search=zulu" in u)
                copied = page.url
                assert page.reload().status == 200
                check(page, closed)
                tab = context.new_page()
                assert tab.goto(copied).status == 200
                check(tab, closed)
                tab.close()
            page.goto(url)
            selector = page.get_by_role("combobox", name="Sort by:")
            selector.click()
            options = [option.inner_text().strip() for option in page.get_by_role("option").all()]
            assert len(options) >= 8
            page.keyboard.press("Escape")
            assert "Popularity" in options
            for label in options:
                if label == "Created date":
                    continue
                selector.click()
                with page.expect_response(lambda r: r.url.endswith("/api/graphql") and
                                          r.request.post_data_json.get("operationName") == "getProjectMergeRequests") as response:
                    page.get_by_role("option", name=label, exact=True).click()
                result = response.value.json()
                assert not result.get("errors"), (label, result.get("errors"))
                expect(page.get_by_role("link", name="Review alpha", exact=True)).to_be_visible()
                expect(rows.first).to_be_visible()
            # Pick a sort that reverses creation order and revisit without a query string.
            if "Title" in selector.inner_text():
                selector.click()
                with page.expect_response(lambda r: r.url.endswith("/api/graphql") and
                                          r.request.post_data_json.get("operationName") == "setSortPreference"):
                    page.get_by_role("option", name="Created date", exact=True).click()
            selector.click()
            with page.expect_response(lambda r: r.url.endswith("/api/graphql") and
                                      r.request.post_data_json.get("operationName") == "setSortPreference" and
                                      r.request.post_data_json["variables"]["input"]["mergeRequestsSort"] == "TITLE_DESC") as saved:
                page.get_by_role("option", name="Title", exact=True).click()
            result = saved.value.json()
            assert not result.get("errors") and not result["data"]["userPreferencesUpdate"]["errors"]
            page.goto(url)
            expect(selector).to_contain_text("Title")
            expect(page.get_by_role("link", name=re.compile(r"^Review "))).to_have_text(
                ["Review zulu", "Review alpha"])
            browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-mr-list-") as directory:
        exercise(Path(directory))
