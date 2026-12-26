"""Exercise GitLab CE labels and milestone tabs in project and nested group scopes."""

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
        tokens = {
            user: smoke.run(smoke.BINARY, "create-user", user, env=env).stdout.decode().strip()
            for user in ["owner", "outsider", "assignee", "reviewer"]
        }
        smoke.run("psql", "-Xq", db, "-v", "ON_ERROR_STOP=1", "-c",
                  """UPDATE accounts SET display_name='Renée "Delivery" & Application Engineering Team'
                     WHERE username='assignee'""")
        with smoke.application(root, env) as base, sync_playwright() as driver:
            def call(path, body=None):
                method = "POST" if body else "GET"
                code, raw = smoke.api(base, path, "Bearer " + tokens["owner"], method, body)
                assert code == (201 if body else 200), (path, code)
                return json.loads(raw)

            parent = call("/api/v4/groups", {"name": "Research", "path": "research"})
            group = call("/api/v4/groups", {
                "name": "Tools", "path": "tools", "parent_id": parent["id"],
            })
            project = call("/api/v4/projects", {
                "namespace_id": group["id"], "name": "demo", "initialize_with_readme": True,
            })
            api = f"/api/v4/projects/{project['id']}"
            group_api = f"/api/v4/groups/{group['id']}"
            project_path = "/research/tools/demo/-/"
            group_path = "/groups/research/tools/-/"
            call(api + "/labels", {"name": "Fix", "color": "#2456aa"})
            label_id = call(api + "/labels")[0]["id"]
            code, raw = smoke.api(base, "/api/graphql", "Bearer " + tokens["outsider"], "POST", {
                "query": "mutation updateLabel($input: LabelUpdateInput!) { labelUpdate(input: $input) { errors } }",
                "variables": {"input": {"id": f"gid://gitlab/Label/{label_id}", "archived": True}},
            })
            assert code == 200 and json.loads(raw)["data"]["labelUpdate"] is None
            assert not call(api + "/labels")[0]["archived"]
            browser = driver.chromium.launch(executable_path=env["CHROMIUM"])
            page = browser.new_page(base_url=base, locale="en-US")
            sign_in(page, base, "owner", password(env, "owner"))
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(project_path + "labels")
            expect(page.locator("body")).to_have_attribute("data-page", "projects:labels:index")
            with page.expect_response("**/labels/set_priorities") as saved:
                page.get_by_role("button", name="Prioritize", exact=True).click()
            assert saved.value.ok and call(api + "/labels")[0]["priority"] is not None
            page.reload()
            with page.expect_response("**/remove_priority") as saved:
                page.get_by_role("button", name="Remove priority", exact=True).click()
            assert saved.value.ok and call(api + "/labels")[0]["priority"] is None

            def toggle_archive(archived):
                page.get_by_role("button", name="Label actions dropdown").click()
                with page.expect_response(
                    lambda res: res.url.endswith("/api/graphql")
                    and "updateLabel" in (res.request.post_data or "")
                ) as saved:
                    page.get_by_test_id("toggle-archive-label-action").click()
                assert saved.value.ok
                labels = call(api + "/labels?archived=" + str(archived).lower())
                assert [l["name"] for l in labels] == ["Fix"]

            toggle_archive(True)
            page.get_by_role("tab", name="Archived", exact=True).click()
            toggle_archive(False)
            page.get_by_role("tab", name="Active", exact=True).click()
            page.get_by_role("button", name="Label actions dropdown").click()
            page.get_by_test_id("delete-label-action").click()
            page.get_by_test_id("delete-button").click()
            page.get_by_role("link", name="Generate a default set of labels").click()
            expect(page.get_by_role("link", name="bug", exact=True)).to_be_visible()
            assert len(call(api + "/labels")) == 8

            page.goto(group_path + "labels")
            expect(page.locator("body")).to_have_attribute("data-page", "groups:labels:index")
            page.get_by_role("link", name="New label", exact=True).click()
            page.get_by_test_id("label-title-field").fill("Triage")
            page.get_by_test_id("label-create-button").click()
            page.get_by_role("button", name="Label actions dropdown").click()
            page.get_by_role("link", name="Edit", exact=True).click()
            page.get_by_test_id("label-title-field").fill("Ready")
            page.get_by_role("button", name="Save changes", exact=True).click()
            expect(page.get_by_role("link", name="Ready", exact=True)).to_be_visible()
            assert [label["name"] for label in call(group_api + "/labels")] == ["Ready"]
            page.goto(project_path + "labels")
            inherited = page.locator(".js-label-list-item").filter(has_text="Ready")
            expect(inherited).to_be_visible()
            expect(inherited.get_by_role("button", name="Label actions dropdown")).to_have_count(0)

            page.goto(group_path + "milestones")
            page.get_by_test_id("new-group-milestone-link").click()
            page.get_by_test_id("milestone-title-field").fill("Launch")
            page.get_by_test_id("create-milestone-button").click()
            expect(page.locator("body")).to_have_attribute("data-page", "groups:milestones:show")
            expect(page.get_by_test_id("milestone-title-content")).to_have_text("Launch")
            milestone = call(group_api + "/milestones")[0]
            assignee = call("/api/v4/users?username=assignee")[0]
            reviewer = call("/api/v4/users?username=reviewer")[0]
            for member in (assignee, reviewer):
                call(api + "/members", {"user_id": member["id"], "access_level": 30})
            for title in ("Test launch", "Check delivery"):
                call(api + "/issues", {
                    "title": title, "milestone_id": milestone["id"], "labels": "Ready",
                    "assignee_id": assignee["id"],
                })
            call(api + "/repository/files/change", {
                "branch": "topic", "start_branch": "main", "content": "change", "commit_message": "Start review",
            })
            assigned_review = call(api + "/merge_requests", {
                "title": "Launch review", "source_branch": "topic", "target_branch": "main",
                "milestone_id": milestone["id"], "labels": "Ready", "assignee_id": reviewer["id"],
            })
            assert assigned_review["assignee"]["id"] == reviewer["id"]
            page.goto(group_path + "milestones")
            page.get_by_test_id("milestone-link").get_by_role("link").click()
            issue = page.get_by_role("link", name="Test launch", exact=True)
            expect(issue).to_have_attribute("href", project_path + "work_items/1")
            page.get_by_role("tab", name="Merge requests").click()
            review = page.get_by_role("link", name="Launch review", exact=True)
            expect(review).to_have_attribute("href", project_path + "merge_requests/1")

            # CE Milestoneish counts distinct assignees of visible issues only.
            def participants(view, count):
                tab = view.get_by_role("tab", name="Participants")
                expect(tab.locator(".gl-badge-content")).to_have_text(str(count))
                tab.click()
                rows = view.locator("#tab-participants ul.bordered-list")
                expect(rows).to_be_attached()
                links = rows.get_by_role("link")
                expect(links).to_have_count(count)
                return links

            link = participants(page, 1)
            expect(link).to_have_attribute("href", "/assignee")
            display = assignee["name"]
            assert len(display) > 40
            expect(link).to_have_attribute("title", display)
            expect(link.locator("strong")).to_have_text(display[:37] + "...")
            expect(link.locator("small")).to_have_text("assignee")
            link.click()
            expect(page).to_have_url(assignee["web_url"])
            expect(page.get_by_test_id("user-profile-header")).to_contain_text("@assignee")
            page.goto(group_path + "milestones/1")
            page.get_by_role("tab", name="Labels").click()
            expect(page.locator("#tab-labels")).to_contain_text("Ready")
            page.get_by_role("link", name="Close milestone", exact=True).click()
            expect(page.get_by_role("link", name="Reopen milestone")).to_be_visible()
            assert call(group_api + "/milestones")[0]["state"] == "closed"
            beta = call(api + "/milestones", {"title": "Project beta"})
            call(api + "/issues", {
                "title": "Private review", "milestone_id": beta["id"], "confidential": True,
                "assignee_id": reviewer["id"],
            })
            page.goto(project_path + "milestones")
            expect(page.locator("body")).to_have_attribute("data-page", "projects:milestones:index")
            page.get_by_test_id("milestone-link").filter(has_text="Project beta").get_by_role("link").click()
            expect(page.locator("body")).to_have_attribute("data-page", "projects:milestones:show")
            expect(page.get_by_test_id("milestone-title-content")).to_have_text("Project beta")
            expect(participants(page, 1)).to_have_attribute("href", "/reviewer")
            page.goto("/dashboard/milestones")
            expect(page.locator("body")).to_have_attribute("data-page", "dashboard:milestones:index")
            title = page.get_by_test_id("milestone-link")
            expect(title).to_have_count(1)
            expect(title).to_contain_text("Project beta")
            page.get_by_role("tab", name="Closed").click()
            expect(title).to_contain_text("Launch")
            expect(title.get_by_role("link")).to_have_attribute("href", group_path + "milestones/1")
            page.get_by_role("button", name="Select project to create milestone").click()
            page.get_by_role("option", name="Tools", exact=True).click()
            page.get_by_role("link", name="New milestone in Tools").click()
            expect(page.locator("body")).to_have_attribute("data-page", "groups:milestones:new")

            for scope in (project_path, group_path):
                for route in ("labels", "milestones", "milestones/1"):
                    status, _ = smoke.api(base, scope + route, "Bearer " + tokens["outsider"])
                    assert status == 404, (scope, route, status)
            outsider = browser.new_page(base_url=base)
            sign_in(outsider, base, "outsider", password(env, "outsider"))
            response = outsider.goto("/dashboard/milestones?state=all")
            assert response.ok
            expect(outsider.get_by_test_id("milestone-link")).to_have_count(0)
            expect(outsider.locator("main")).not_to_contain_text("Project beta")
            expect(outsider.locator("main")).not_to_contain_text("Launch")
            guest = call("/api/v4/users?username=outsider")[0]
            call(api + "/members", {"user_id": guest["id"], "access_level": 10})
            outsider.goto(project_path + "milestones/1")
            expect(outsider.get_by_test_id("milestone-title-content")).to_have_text("Project beta")
            participants(outsider, 0)
            expect(outsider.locator("#tab-participants")).not_to_contain_text("reviewer")
            assert not errors, errors
            browser.close()
    print("PASS: CE labels, archiving, milestone dashboard, tabs, state transitions and access")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-planning-") as directory:
        exercise(Path(directory), os.environ.copy())
