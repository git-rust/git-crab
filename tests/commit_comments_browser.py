"""Post and read Markdown commit notes from owner, signed visitor and anonymous Chromium contexts."""
import os
from pathlib import Path
import tempfile

import requests
from playwright.sync_api import expect, sync_playwright

import smoke


def commit_actions(tab, base, project, owner, main_sha):
    api = base + f"/api/v4/projects/{project['id']}"
    response = requests.post(api + "/repository/commits", headers=owner, json={
        "start_branch": "main", "branch": "topic", "commit_message": "Add guide",
        "actions": [{"action": "create", "file_path": "guide.txt", "content": "Synthetic fixture"}],
    }, timeout=10)
    response.raise_for_status()
    topic_sha = response.json()["id"]
    for iid, action, sha, title in [
        (1, "cherry-pick", topic_sha, "Add guide"),
        (2, "revert", main_sha, 'Revert "Add two lines"'),
    ]:
        tab.goto(project["web_url"] + "/-/commit/" + sha)
        for reload in (False, True):
            if reload:
                tab.reload()
            tab.get_by_test_id("commit-options-dropdown").get_by_test_id("base-dropdown-toggle").click()
            for item in ("cherry-pick", "revert", "email-patches", "plain-diff"):
                expect(tab.get_by_test_id(item + "-link")).to_be_visible()
        tab.get_by_test_id(action + "-link").click()
        modal = tab.get_by_role("dialog")
        expect(modal.locator('[name="create_merge_request"]')).to_be_checked()
        modal.get_by_test_id("submit-commit").click()
        expect(tab.get_by_test_id("issuable-form-title-field")).to_have_value(title)
        tab.get_by_test_id("issuable-create-button").click()
        tab.wait_for_url(project["web_url"] + f"/-/merge_requests/{iid}")
        details = requests.get(api + f"/merge_requests/{iid}", headers=owner, timeout=10).json()
        assert details["source_branch"] == f"{action}-{sha[:8]}" and details["target_branch"] == "main"
    for branch, sha in [("main", main_sha), ("topic", topic_sha)]:
        tip = requests.get(api + "/repository/branches/" + branch, headers=owner, timeout=10).json()
        assert tip["commit"]["id"] == sha


def merged_action(tab, base, owner):
    def write(path, fields, method="POST"):
        response = requests.request(method, base + "/api/v4/" + path, headers=owner, json=fields, timeout=10)
        response.raise_for_status()
        return response.json()

    project = write("projects", {"name": "backport", "visibility": "private", "initialize_with_readme": True})
    scope = f"projects/{project['id']}"
    topic = write(scope + "/repository/commits", {
        "start_branch": "main", "branch": "topic", "commit_message": "Update guide",
        "actions": [{"action": "create", "file_path": "guide.txt", "content": "Synthetic fixture"}],
    })
    write(scope + "/repository/branches", {"branch": "development", "ref": "main"})
    review = write(scope + "/merge_requests", {
        "source_branch": "topic", "target_branch": "development", "title": "Update guide",
    })
    merged = write(scope + f"/merge_requests/{review['iid']}/merge", {
        "sha": topic["id"], "should_remove_source_branch": False,
    }, "PUT")
    assert merged["state"] == "merged"
    tab.goto(project["web_url"] + f"/-/merge_requests/{review['iid']}")
    button = tab.get_by_test_id("cherry-pick-button")
    expect(button).to_be_visible()
    tab.reload()
    expect(button).to_be_visible()
    button.click()
    tab.get_by_role("dialog").get_by_test_id("submit-commit").click()
    expect(tab.get_by_test_id("issuable-form-title-field")).to_have_value("Update guide")
    tab.get_by_test_id("issuable-create-button").click()
    tab.wait_for_url(project["web_url"] + "/-/merge_requests/2")
    details = requests.get(base + "/api/v4/" + scope + "/merge_requests/2", headers=owner, timeout=10).json()
    assert details["source_branch"] == "cherry-pick-" + merged["merge_commit_sha"][:8]
    assert details["target_branch"] == "main"


def exercise(root):
    env = os.environ.copy()
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"] = db
        tokens = {name:smoke.run(smoke.BINARY,"create-user",name,env=env).stdout.decode().strip()
                  for name in ("owner","visitor")}
        with smoke.application(root,env) as base, sync_playwright() as pw:
            owner = {"PRIVATE-TOKEN":tokens["owner"]}
            result = requests.post(base + "/api/v4/projects",headers=owner,json={
                "name":"commit-notes","visibility":"public","initialize_with_readme":True,
            },timeout=10)
            result.raise_for_status()
            project = result.json()
            api = base + "/api/v4/projects/" + str(project["id"]) + "/repository"
            requests.post(api + "/files/lines.txt", headers=owner, json={
                "branch":"main","content":"one\ntwo\n","commit_message":"Add two lines",
            },timeout=10).raise_for_status()
            commit = requests.get(api + "/commits/main",headers=owner,timeout=10).json()
            url = project["web_url"] + "/-/commit/" + commit["id"]
            expect.set_options(timeout=20000)
            browser = pw.chromium.launch(executable_path=env["CHROMIUM"])
            try:
                for user, body in [("owner","First **bold** comment"),("visitor","Another comment")]:
                    with browser.new_context(locale="en-US",extra_http_headers={"Authorization":smoke.auth(user,tokens[user])}) as context:
                        tab = context.new_page()
                        tab.goto(url)
                        timeline = tab.get_by_test_id("commit-timeline")
                        expect(timeline).to_be_visible()
                        if user == "owner":
                            form = tab.get_by_test_id("rd-diff-file")
                            form.locator('td[data-position="new"] [data-line-number="2"]').hover()
                            tab.get_by_test_id("new_discussion_toggle").click()
                        else:
                            form = timeline
                        form.get_by_test_id("reply-field").fill(body)
                        form.get_by_test_id("reply-comment-button").click()
                        expect(form).to_contain_text(body.replace("**", ""))
                        expect(form.get_by_test_id("author-name")).to_have_text(user)
                with browser.new_context(locale="en-US", extra_http_headers={
                    "Authorization": smoke.auth("owner", tokens["owner"]),
                }) as context:
                    commit_actions(context.new_page(), base, project, owner, commit["id"])
                    merged_action(context.new_page(), base, owner)
                tab = browser.new_page(locale="en-US")
                tab.goto(url)
                diff = tab.get_by_test_id("rd-diff-file")
                expect(diff.locator("strong").filter(has_text="bold")).to_have_text("bold")
                expect(diff.locator(".rd-diff-file-link")).to_have_attribute("href",project["web_url"].replace(base,"") + "/-/blob/" + commit["id"] + "/lines.txt")
                expect(tab.get_by_test_id("commit-timeline")).to_contain_text("Another comment")
                expect(tab.get_by_test_id("reply-field")).to_have_count(0)
                records = requests.get(api + "/commits/" + commit["id"] + "/comments",timeout=10).json()
                assert [(note["note"],note["line"],note["line_type"]) for note in records] == [
                    ("First **bold** comment",2,"new"),("Another comment",None,None)]
            finally:
                browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-commit-composer-") as directory:
        exercise(Path(directory))
    print("PASS: inline and general commit comments, authenticated nonmember, Markdown, anonymous read and persistence")
