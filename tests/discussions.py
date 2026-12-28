"""Exercise GitLab review discussions over HTTP, through the SDK and in Chromium."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import tempfile

import gitlab
import smoke


def exercise(root, browser):
    env = os.environ | {
        "GIT_AUTHOR_NAME": "Reviewer", "GIT_AUTHOR_EMAIL": "reviewer@example.invalid",
        "GIT_COMMITTER_NAME": "Reviewer", "GIT_COMMITTER_EMAIL": "reviewer@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    with smoke.cluster(root, env) as db:
        env["DATABASE_URL"] = db
        tokens = {name: smoke.run(smoke.BINARY, "create-user", name, env=env).stdout.decode().strip()
                  for name in ("owner", "writer", "reader", "stranger")}
        with smoke.application(root, env) as base:
            owner = smoke.auth("owner", tokens["owner"])
            gl = gitlab.Gitlab(base, private_token=tokens["owner"])
            project = gl.projects.create({"name": "discussions"})
            for role in ("reader", "writer"):
                assert smoke.api(base, "/api/projects/owner/discussions/members/"+role, owner,
                                 "PUT", {"role": role})[0] == 204
            work = root/"clone"
            smoke.git(env, "init", "-b", "main", work)

            def git(*args):
                return smoke.git(env, *args, cwd=work, credentials=owner).stdout.decode().strip()

            git("remote", "add", "origin", project.http_url_to_repo)
            old_path = 'Original name.txt'
            new_path = 'Новое имя.txt'
            (work/old_path).write_text("first\nremoved\n"+"context\n"*15)
            git("add", ".")
            git("commit", "-m", "Initial file")
            git("push", "origin", "main")
            git("switch", "-c", "feature")
            git("mv", old_path, new_path)
            (work/new_path).write_text("first\nadded\n"+"context\n"*15)
            git("add", ".")
            git("commit", "-m", "Rename and edit")
            git("push", "origin", "feature")
            mr = project.mergerequests.create({"source_branch": "feature", "target_branch": "main", "title": "Review"})
            prefix = f"/api/v4/projects/{project.id}/merge_requests/{mr.iid}/discussions"

            def api(path="", method="GET", payload=None, actor="owner"):
                return smoke.api(base, prefix+path, smoke.auth(actor, tokens[actor]), method, payload)

            assert api(actor="stranger")[0] == 404
            position = mr.diff_refs | {"position_type": "text", "old_path": old_path, "new_path": new_path, "new_line": 2}
            anchored = mr.discussions.create({"body": "Added line", "position": position})
            assert anchored.attributes["notes"][0]["position"] == position
            removed = mr.discussions.create({"body": "Removed line", "position": position | {"new_line": None, "old_line": 2}})
            context = mr.discussions.create({"body": "Context", "position": position | {"new_line": 3, "old_line": 3}})
            file_position = mr.diff_refs | {"position_type": "file", "old_path": old_path, "new_path": new_path}
            status, body = api("", "POST", {
                "body": "Review the renamed file", "position": file_position | {"new_line": 2, "old_line": None},
            }, "reader")
            assert status == 201, (status, body)
            file_thread = json.loads(body)
            file_note, = file_thread["notes"]
            assert file_note["type"] == "DiffNote" and file_note["position"] == file_position and file_note["resolvable"]
            file_route = "/" + file_thread["id"]
            assert api(file_route, actor="stranger")[0] == 404
            status, body = api(file_route, "PUT", {"resolved": True}, "writer")
            assert status == 200 and json.loads(body)["notes"][0]["resolved"]
            assert api("", "POST", {
                "body": "Unchanged path", "position": file_position | {"old_path": "README.md", "new_path": "README.md"},
            })[0] == 400
            for changes in ({"new_line": 10}, {"old_line": 2}, {"old_path": new_path},
                            {"position_type": "image"}, {"line_range": {}}, {"new_line": 0}):
                assert api("", "POST", {"body": "invalid", "position": position | changes})[0] == 400, changes
            assert api("", "POST", {"body": "private", "internal": True})[0] >= 400
            repo = next((root/"repos").glob("*.git"))
            fd = os.open(repo, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                assert api("", "POST", {"body": "stale lock", "position": position})[0] == 409
            finally:
                os.close(fd)
            git("commit", "--allow-empty", "-m", "Advance")
            git("push", "origin", "feature")
            assert api("", "POST", {"body": "stale", "position": position})[0] == 409
            assert api("", "POST", {"body": "stale file", "position": file_position})[0] == 409
            assert json.loads(api(file_route)[1])["notes"][0]["position"] == file_position
            assert anchored.notes.list()[0].position == position
            ordinary = mr.notes.create({"body": "Ordinary note"})
            individual = next(d for d in mr.discussions.list(iterator=True) if d.individual_note)
            assert individual.attributes["notes"][0]["id"] == ordinary.id
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda i: api("/"+individual.id+"/notes", "POST", {"body": f"Reply {i}"}, "reader")[0], range(2)))
            assert results == [201, 201], results
            assert not mr.discussions.get(individual.id).individual_note
            # CE applies page and per_page to the discussion list only.
            notes = individual.notes.list(get_all=True)
            assert len(notes) == 3
            assert {n.body for n in notes} == {"Ordinary note", "Reply 0", "Reply 1"}
            page = individual.notes.list(iterator=False, per_page=1, page=2)
            assert [n.id for n in page] == [n.id for n in notes]
            thread = mr.discussions.create({"body": "Thread"})
            note = thread.notes.create({"body": "Follow up"})
            assert note.author["username"] == "owner"
            relative = f"/{thread.id}/notes/{note.id}"
            assert api(relative, "PUT", {"body": "wrong actor"}, "reader")[0] == 403
            assert api("/"+thread.id, "PUT", {"resolved": True}, "reader")[0] == 403
            assert api("/"+thread.id, "PUT", {"resolved": True}, "writer")[0] == 200
            first = thread.notes.get(note.id)
            assert first.resolved and first.resolved_by["username"] == "writer"
            thread.resolved = True
            thread.save()
            again = thread.notes.get(note.id)
            assert first.resolved_at == again.resolved_at and again.resolved_by["username"] == "writer"
            assert api(relative, "PUT", {"resolved": False})[0] == 200
            note.body = "Updated"
            note.save()
            assert not thread.notes.get(note.id).resolved and mr.notes.get(note.id).body == "Updated"
            for method, body in (("GET", None), ("DELETE", None), ("PUT", {"body": "wrong thread"})):
                assert api(f"/{anchored.id}/notes/{note.id}", method, body)[0] == 404
            git("push", "origin", "HEAD:refs/heads/other-review")
            other = project.mergerequests.create({"source_branch": "other-review", "target_branch": "main", "title": "Another review"})
            assert smoke.api(base, prefix.replace(f"/{mr.iid}/", f"/{other.iid}/")+"/"+anchored.id, owner)[0] == 404
            assert {d.id for d in mr.discussions.list(iterator=True, per_page=2)} == {
                anchored.id, removed.id, context.id, thread.id, individual.id, file_thread["id"]}
            for item in thread.notes.list(): item.delete()
            assert api("/"+thread.id)[0] == 404
            assert api("/"+thread.id+"/notes", "POST", {"body": "orphan"})[0] == 404
            if browser:
                from playwright.sync_api import sync_playwright
                import work_item_session

                password = work_item_session.password(env, "owner")
                with sync_playwright() as driver:
                    chromium = driver.chromium.launch(executable_path=os.environ["CHROMIUM"])
                    page = chromium.new_page(locale="ru")
                    work_item_session.sign_in(page, base, "owner", password)
                    page.goto(base+"/owner/discussions/-/settings/merge_requests")
                    page.locator('label[for="project_only_allow_merge_if_all_discussions_are_resolved"]').click()
                    with page.expect_navigation():
                        page.get_by_test_id("save-merge-request-changes-button").click()
                    assert gl.projects.get(project.id).only_allow_merge_if_all_discussions_are_resolved
                    page.goto(mr.web_url)
                    page.get_by_text("Resolve all open discussions before merging.",exact=True).wait_for()
                    file_element = page.locator("#comments > li").filter(has_text="Review the renamed file")
                    file_element.get_by_text(new_path + " · " + file_position["head_sha"][:8], exact=True).wait_for()
                    page.get_by_test_id("diffs-tab").click()
                    page.get_by_role("button",name="Line comment").click()
                    page.get_by_label("Diff line").select_option(label="+2  added")
                    page.get_by_label("Comment on the selected line").fill("Selected in browser")
                    discussion_suffix = f"/merge_requests/{mr.iid}/discussions"
                    with page.expect_response(lambda response: response.url.endswith(discussion_suffix) and response.request.method == "POST") as posted:
                        page.get_by_role("button",name="Add line comment").click()
                    assert posted.value.status == 201
                    page.get_by_test_id("notes-tab").click()
                    page.get_by_text("Selected in browser",exact=True).wait_for()
                    created = next(n for n in mr.notes.list(get_all=True) if n.body == "Selected in browser")
                    assert created.position["new_line"] == 2 and created.position["old_path"] == old_path
                    assert created.position["head_sha"] == git("rev-parse", "HEAD")
                    element = page.locator("#comments > li").filter(has=page.get_by_text("Added line",exact=True))
                    element.get_by_role("button",name="Reply",exact=True).click()
                    element.get_by_label("Reply").fill("Reply in browser")
                    element.get_by_role("button",name="Send reply",exact=True).click()
                    element.get_by_text("Reply in browser",exact=True).wait_for()
                    element.get_by_role("button",name="Resolve discussion").click()
                    element.get_by_role("button",name="Reopen discussion").wait_for()
                    element.get_by_role("button",name="Reopen discussion").click()
                    element.get_by_role("button",name="Resolve discussion").wait_for()
                    chromium.close()
    print("PASS: GitLab MR discussions, rename and hunk anchors, stale and busy refs, concurrent replies, discussion pagination, permissions and thread resolution"+(", Chromium" if browser else ""))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", action="store_true")
    with tempfile.TemporaryDirectory(prefix="forge-discussion-") as tmp:
        exercise(Path(tmp), parser.parse_args().browser)
