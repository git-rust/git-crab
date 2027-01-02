"""Exercise project-local MR URLs, the two-step form, tabs, scopes and actual patch streams."""
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright

import smoke
import work_item_session


def pipeline_reports(page, api, api_root, url):
    branch = "reports"
    config = "check:\n  script: echo check\n  rules:\n    - if: '$CI_PIPELINE_SOURCE == \"api\"'\n"
    api(api_root + "/repository/commits", "POST", {
        "branch": branch, "start_branch": "main", "commit_message": "Configure CI",
        "actions": [{"action": "create", "file_path": ".gitlab-ci.yml", "content": config}],
    }, 201)
    review = api(api_root + "/merge_requests", "POST", {
        "source_branch": branch, "target_branch": "main", "title": "Check reports",
    }, 201)
    pipeline = api(api_root + "/pipeline", "POST", {"ref": branch}, 201)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.goto(f"{url}/{review['iid']}/reports").ok
    expect(page.get_by_text("Pipeline is running", exact=True)).to_be_visible()
    link = page.get_by_role("link", name="View running pipeline")
    expect(link).to_have_attribute("href", urlsplit(pipeline["web_url"]).path)
    api(f"{api_root}/pipelines/{pipeline['id']}/cancel", "POST")
    expect(link).to_have_count(0, timeout=20000)
    widget = page.request.get(f"{url}/{review['iid']}/cached_widget.json").json()
    assert widget["pipeline"]["active"] is False
    assert widget["pipeline"]["iid"] == pipeline["iid"]
    assert widget["pipeline"]["project_path"] == urlsplit(url).path.split("/-/")[0]
    return review["iid"]


def publish_review(page, api, api_root, url, iid):
    """The open overview must pick up both published threads without a reload."""
    review = f"{api_root}/merge_requests/{iid}"
    assert page.goto(f"{url}/{iid}").ok
    form = page.get_by_test_id("comment-form")
    editor = form.locator("textarea:visible").and_(form.get_by_test_id("comment-field"))
    switch = form.get_by_role("button", name="Switch to plain text editing")
    expect(editor.or_(switch)).to_be_visible()
    if not editor.is_visible():
        switch.click()

    def submit(button, suffix):
        with page.expect_response(lambda r: r.request.method == "POST" and
                                  urlsplit(r.url).path.removesuffix(".json").endswith(suffix)) as sent:
            button.click()
        assert sent.value.status == 200

    comments = ["Check the report format", "Include the job status"]
    for text, action in zip(comments, ("start-review-button", "add-to-review-button")):
        editor.fill(text)
        submit(form.get_by_test_id(action), "/drafts")
    assert [row["note"] for row in api(review + "/draft_notes")] == comments
    page.locator('button[data-testid="review-drawer-toggle"]').click()
    submit(page.get_by_test_id("submit-review-button"), "/drafts/publish")
    assert not api(review + "/draft_notes")
    published = [note["body"] for group in api(review + "/discussions")
                 for note in group["notes"] if note["resolvable"]]
    assert sorted(published) == sorted(comments)
    for text in comments:
        expect(page.get_by_test_id("noteable-note-container").filter(has_text=text)).to_be_visible()
    expect(page.get_by_test_id("discussions-counter-text")).to_contain_text("2 open threads")


def sidebar_activity(page, api, api_root):
    review = api_root + "/merge_requests/1"
    tracker = page.get_by_test_id("time-tracker")
    dialog = page.get_by_role("dialog")
    expect(tracker).to_contain_text("No estimate or time spent")
    tracker.get_by_test_id("set-time-estimate-button").click()
    dialog.locator("#time-estimate").fill("1h 30m")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(tracker).to_contain_text("1h 30m")
    tracker.get_by_test_id("add-time-entry-button").click()
    dialog.locator("#time-spent").fill("30m")
    dialog.locator("#summary").fill("Check the estimate")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog).to_be_hidden()
    page.reload()
    expect(tracker).to_contain_text("Spent 30m")
    stats = api(review + "/time_stats")
    assert stats["time_estimate"] == 5400 and stats["total_time_spent"] == 1800
    tracker.get_by_test_id("reportLink").click()
    expect(dialog).to_contain_text("Check the estimate")
    dialog.get_by_role("button", name="Delete time spent").click()
    expect(tracker.get_by_test_id("estimateOnlyPane")).to_be_visible()
    assert api(review + "/time_stats")["total_time_spent"] == 0
    page.reload()

    title = "Browser controlled link"
    api(api_root + "/issues", "POST", {"title": title}, 201)
    sidebar = page.get_by_test_id("related-work-items-container")
    sidebar.get_by_test_id("add-work-item-button").click()
    search = dialog.get_by_placeholder("Search existing items", exact=False)
    search.click()
    search.fill("Browser controlled")
    expect(dialog.get_by_role("option", name=title)).to_have_attribute("aria-selected", "true")
    search.press("Enter")
    dialog.get_by_test_id("add-work-item-confirm").click()
    expect(dialog).to_be_hidden()
    page.reload()
    expect(sidebar).to_contain_text(title)
    sidebar.get_by_role("button", name="Remove work item").click()
    expect(sidebar).to_contain_text("None")
    page.reload()
    expect(sidebar).to_contain_text("None")


def sidebar_attributes(page, api, path):
    def saved_operation(name):
        return page.expect_response(lambda r: urlsplit(r.url).path == "/api/graphql" and
                                    name in (r.request.post_data or ""))

    api(path, "PUT", {"assignee_ids": [], "labels": "", "milestone_id": 0})
    page.reload()
    assignees = page.get_by_test_id("assignee-block-container")
    with saved_operation("mergeRequestSetAssignees"):
        assignees.get_by_text("assign yourself", exact=False).click()
    expect(assignees).to_contain_text("owner")
    labels = page.get_by_test_id("sidebar-labels")
    labels.get_by_text("Edit", exact=True).click()
    page.get_by_text("UX", exact=True).filter(visible=True).first.click()
    with saved_operation("mergeRequestSetLabels"):
        page.get_by_test_id("title-content").click()
    expect(labels.get_by_test_id("selected-label-content")).to_have_text("UX")
    milestones = page.get_by_test_id("sidebar-milestones")
    milestones.get_by_text("Edit", exact=True).click()
    with saved_operation("mergeRequestSetMilestone"):
        page.get_by_text("Launch", exact=True).filter(visible=True).first.click()
    expect(milestones.get_by_test_id("milestone-link")).to_have_text("Launch")
    saved = api(path)
    assert saved["assignees"][0]["username"] == "owner"
    assert saved["labels"] == ["UX"]
    assert saved["milestone"]["title"] == "Launch"


def live_reviewers(editor, viewer, viewer_url, project_api, api, reader_id, reviewer_id):
    """Both CE sidebars receive committed reviewer changes from different servers."""
    updates = []
    note_updates = []
    subscribed = False

    def receive(payload):
        nonlocal subscribed
        frame = json.loads(payload)
        if frame.get("type") == "confirm_subscription":
            if json.loads(frame["identifier"]).get("operationName") == "mergeRequestReviewersUpdated":
                subscribed = True
        message = frame.get("message")
        if isinstance(message, dict):
            if json.loads(frame["identifier"]).get("channel") == "Noteable::NotesChannel":
                note_updates.append(message)
            data = (message.get("result") or {}).get("data") or {}
            updated = data.get("mergeRequestReviewersUpdated")
            if updated:
                updates.append([(u["username"], u["mergeRequestInteraction"]["reviewState"])
                                for u in updated["reviewers"]["nodes"]])

    def watch(socket):
        if urlsplit(socket.url).path == "/cable":
            socket.on("framereceived", receive)

    viewer.on("websocket", watch)
    with viewer.expect_websocket(lambda socket: urlsplit(socket.url).path == "/cable") as opened:
        assert viewer.goto(viewer_url).ok
    socket = opened.value
    box = editor.get_by_test_id("reviewers-block-container")
    reader = viewer.get_by_test_id("reviewers-block-container")
    for sidebar in (box, reader):
        sidebar.get_by_test_id("reviewer").get_by_text("reviewer", exact=True).wait_for()
    if not subscribed:
        socket.wait_for_event("framereceived", predicate=lambda _: subscribed, timeout=10000)
    expect(reader.get_by_test_id("reviewers-edit-button")).to_have_count(0)
    for section in ("assignee-block-container", "sidebar-labels", "sidebar-milestones"):
        expect(viewer.get_by_test_id(section).get_by_text("Edit", exact=True)).to_have_count(0)

    def select(assigned):
        box.get_by_test_id("reviewers-edit-button").click()
        with editor.expect_response(lambda r: urlsplit(r.url).path == "/api/graphql" and
                                    "mergeRequestSetReviewers" in (r.request.post_data or "")) as updated:
            if assigned:
                editor.get_by_role("option").filter(has_text="@reviewer").click()
            else:
                editor.get_by_role("button", name="Unassign", exact=True).click()
            editor.get_by_test_id("title-content").click()
        assert updated.value.ok
        expected = ["reviewer"] if assigned else []
        assert [u["username"] for u in api(project_api + "/merge_requests/1")["reviewers"]] == expected
        expect(box.get_by_test_id("reviewer")).to_have_count(len(expected), timeout=15000)

    select(False)
    expect(reader.get_by_test_id("reviewer")).to_have_count(0, timeout=15000)
    select(True)
    expect(reader.get_by_test_id("reviewer")).to_have_count(1, timeout=15000)
    assigned = [("reviewer", "UNREVIEWED")]
    assert updates == [[], assigned]

    # REST and GraphQL mutations must drive the same two open sidebars.
    path = project_api + "/merge_requests/1"
    for ids in ([], [reviewer_id]):
        api(path, "PUT", {"reviewer_ids": ids})
        for sidebar in (box, reader):
            expect(sidebar.get_by_test_id("reviewer")).to_have_count(len(ids), timeout=15000)
    assert updates == [[], assigned, [], assigned]
    for action, state in [("approve", "APPROVED"), ("unapprove", "UNAPPROVED")]:
        with socket.expect_event("framereceived", predicate=lambda _: updates[-1] == [("reviewer", state)],
                                 timeout=15000):
            api(path + "/" + action, "POST", {}, 201, actor="reviewer")
    assert updates[4:] == [[("reviewer", "APPROVED")], [("reviewer", "UNAPPROVED")]]
    before = list(updates)
    assert not note_updates
    publish = path + "/draft_notes/bulk_publish"
    api(publish, "POST", {"note": "Summary for both readers"}, 204)
    for tab in (editor, viewer):
        expect(tab.get_by_test_id("noteable-note-container").filter(has_text="Summary for both readers")).to_be_visible()
    assert note_updates == [{"event": "updated"}]

    # Revoke while the page is open. Wait for a heartbeat after the next change
    # so a stale subscription cannot pass the test before the server delivers it.
    api(project_api + "/members/" + str(reader_id), "DELETE", status=204)
    assert viewer.request.get(viewer_url).status == 404
    select(False)
    api(publish, "POST", {"note": "Summary after revocation"}, 204)
    expect(editor.get_by_test_id("noteable-note-container").filter(has_text="Summary after revocation")).to_be_visible()
    socket.wait_for_event("framereceived", predicate=lambda data: json.loads(data).get("type") == "ping", timeout=10000)
    assert updates == before
    assert note_updates == [{"event": "updated"}]
    viewer.close()


def exercise(root):
    env = os.environ | {
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(root / "gitconfig"),
        "GIT_AUTHOR_NAME": "Reviewer", "GIT_COMMITTER_NAME": "Reviewer",
        "GIT_AUTHOR_EMAIL": "review@local.invalid", "GIT_COMMITTER_EMAIL": "review@local.invalid",
    }
    with smoke.cluster(root, env) as db:
        env["DATABASE_URL"] = db
        tokens = {user: smoke.run(smoke.BINARY, "create-user", user, env=env).stdout.decode().strip()
                  for user in ("owner", "reviewer", "outsider")}
        auth = {u: smoke.auth(u, token) for u, token in tokens.items()}
        with smoke.application(root, env) as base:
            def api(path, method="GET", data=None, status=200, actor="owner"):
                actual, raw = smoke.api(base, path, auth[actor], method, data)
                assert actual == status, (path, actual, raw[:140])
                return json.loads(raw) if raw else None

            group = api("/api/v4/groups", "POST", {"name":"parent","path":"parent"}, 201)
            sub = api("/api/v4/groups", "POST", {"name":"child","path":"child","parent_id":group["id"]}, 201)
            project = api("/api/v4/projects", "POST", {"name":"reviews","namespace_id":sub["id"],"initialize_with_readme":True}, 201)
            api_root = "/api/v4/projects/" + str(project["id"])
            project_path = "/parent/child/reviews"
            review_path = project_path + "/-/merge_requests"
            url = base + review_path
            checkout = root / "git"
            smoke.git(env,"clone",project["http_url_to_repo"],str(checkout),credentials=auth["owner"])
            branch = "feature/update-docs"
            smoke.git(env,"switch","-c",branch,cwd=checkout)
            (checkout / "one.txt").write_text("a real browser review\n")
            (checkout / "sample.bin").write_bytes(bytes([0,1,0,2,3]))
            smoke.git(env,"add","one.txt","sample.bin",cwd=checkout)
            smoke.git(env,"commit","-m","Describe how to configure",cwd=checkout)
            smoke.git(env,"push","origin",branch,cwd=checkout,credentials=auth["owner"])
            commit = smoke.git(env,"rev-parse","HEAD",cwd=checkout).stdout.strip().decode()
            reviewer = api("/api/v4/users?username=reviewer")[0]
            api(api_root+"/members","POST",{"user_id":reviewer["id"],"access_level":30},201)
            def form(path, fields):
                request = Request(base + api_root + path, data=urlencode(fields).encode(),
                                  headers={"Authorization": auth["owner"], "Content-Type": "application/x-www-form-urlencoded"})
                with urlopen(request) as response:
                    assert response.status == 201
                    return json.load(response)
            milestone = form("/milestones", {"title":"Launch","description":"Milestone from the QA client"})
            form("/labels", {"name":"UX","color":"#AABBDD"})
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=env.get("CHROMIUM","chromium"))
                page=browser.new_page(locale="en-US", viewport={"width":1512,"height":920})
                work_item_session.sign_in(page,base,"owner",work_item_session.password(env,"owner"))
                errors=[]
                page.on("pageerror", lambda error: errors.append(str(error)))
                assert page.goto(url).status==200
                page.get_by_test_id("new-merge-request-button").click()
                source = page.locator('[data-qa-compare-side="source"]')
                source.get_by_test_id("base-dropdown-toggle").click()
                page.get_by_test_id("listbox-search-input").filter(visible=True).fill("update-docs")
                page.get_by_role("option",name=branch,exact=True).click()
                page.get_by_test_id("compare-branches-button").click()
                page.get_by_test_id("issuable-form-title-field").fill("Review documentation")
                description = page.locator("form.merge-request-form textarea:visible").first
                description.fill("Describe the **setup** in plain English.")
                page.get_by_test_id("assign-to-me-link").click()
                page.locator(".js-reviewer-search").click()
                reviewers = page.locator(".merge-request-reviewer")
                reviewers.get_by_text("@reviewer",exact=True).first.click()
                page.get_by_test_id("issuable-form-title-field").click()
                page.locator(".issue-milestone button").first.click()
                page.get_by_text("Launch",exact=True).click()
                page.get_by_test_id("issuable-label-dropdown").click()
                page.get_by_text("UX",exact=True).click()
                page.get_by_test_id("issuable-form-title-field").click()
                page.get_by_test_id("issuable-create-button").click()
                page.wait_for_url(url + "/1")
                page.get_by_test_id("title-content").wait_for()
                page.goto(base + project_path + "/-/branches")
                page.get_by_role("button", name="More actions", exact=True).first.click()
                page.get_by_test_id("delete-merged-branches-button").click()
                dialog = page.get_by_role("dialog")
                confirm = dialog.get_by_test_id("delete-merged-branches-confirmation-button")
                expect(confirm).to_be_disabled()
                dialog.get_by_role("textbox").fill("delete")
                expect(confirm).to_be_enabled()
                dialog.get_by_test_id("delete-merged-branches-cancel-button").click()
                expect(dialog).to_be_hidden()
                badge = page.get_by_test_id("branch-container").filter(has_text=branch).get_by_role("link", name="!1")
                expect(badge).to_have_attribute("title", "Open - Review documentation")
                badge.click()
                page.wait_for_url(url + "/1")
                for name in ["notes-tab","commits-tab","diffs-tab"]:
                    expect(page.get_by_test_id(name)).to_be_visible()
                expect(page.get_by_role("link", name="Pipelines 0", exact=True)).to_be_visible()
                expect(page.get_by_test_id("related-work-items-container")).to_contain_text("Work items")
                expect(page.get_by_text("No estimate or time spent", exact=True)).to_be_visible()
                page.locator('a[data-action="reports"]').first.click()
                expect(page.get_by_text("No pipeline results yet", exact=True)).to_be_visible()
                page.reload()
                expect(page.get_by_text("No pipeline results yet", exact=True)).to_be_visible()
                page.get_by_test_id("notes-tab").get_by_role("link").click()
                assert page.get_by_test_id("title-content").inner_text()=="Review documentation"
                expect(page.get_by_test_id("description-content")).to_have_text("Describe the setup in plain English.")
                expect(page.get_by_test_id("description-content").locator("strong")).to_have_text("setup")
                assert page.get_by_test_id("description-content").locator("strong").inner_text()=="setup"
                expect(page.get_by_test_id("assignee-block-container")).to_contain_text("owner")
                sidebar_activity(page, api, api_root)
                sidebar_attributes(page, api, api_root + "/merge_requests/1")
                viewer_id=api("/api/v4/users?username=outsider")[0]["id"]
                api(api_root+"/members","POST",{"user_id":viewer_id,"access_level":20},201)
                # Each process exclusively locks its repository root. The peer
                # serves the same stable Git refs and shares the PostgreSQL DB.
                peer = root / "peer"
                shutil.copytree(root / "repos", peer / "repos")
                with smoke.application(peer, env) as other:
                    viewer = browser.new_page(locale="en-US", viewport=page.viewport_size)
                    work_item_session.sign_in(viewer, other, "outsider", work_item_session.password(env, "outsider"))
                    live_reviewers(page, viewer, other + review_path + "/1", api_root, api, viewer_id, reviewer["id"])
                awards=page.locator(".js-noteable-awards")
                awards.get_by_test_id("add-reaction-button").click()
                page.get_by_label("Search for an emoji").fill("heart")
                expect(page.get_by_test_id("category-buttons")).not_to_be_visible()
                with page.expect_response(lambda r:r.request.method=="POST" and "award_emoji" in r.url) as awarded:
                    page.get_by_role("button",name="heart",exact=True).click()
                assert awarded.value.status==201
                expect(awards.locator('[data-emoji-name="heart"] .js-counter')).to_have_text("1")
                assert page.get_by_test_id("milestone-link").inner_text()=="Launch"
                assert page.get_by_test_id("selected-label-content").inner_text()=="UX"
                field = page.get_by_test_id("comment-field")
                frame = page.get_by_test_id("comment-form")
                frame.get_by_role("button", name="Switch to plain text editing").click()
                field.fill("Checked on Chromium")
                field.evaluate("(el)=>el.setSelectionRange(11,19)")
                field.press("ControlOrMeta+b")
                assert field.input_value()=="Checked on **Chromium**"
                frame.get_by_test_id("preview-toggle").click()
                frame.locator(".js-vue-md-preview strong",has_text="Chromium").wait_for()
                frame.get_by_test_id("preview-toggle").click()
                field.evaluate("(el)=>el.setSelectionRange(el.value.length,el.value.length)")
                with page.expect_file_chooser() as picker:
                    frame.get_by_test_id("button-attach-file").click()
                picker.value.set_files({
                    "name":"example.txt", "mimeType":"text/plain", "buffer":b"MR attachment\n"
                })
                expect(field).to_have_value(re.compile(r"/uploads/"))
                page.get_by_role("button",name="Comment",exact=True).click()
                note = page.get_by_test_id("noteable-note-container")
                note.locator("strong",has_text="Chromium").wait_for()
                attachment = note.get_by_role("link",name="example.txt").get_attribute("href")
                assert "/-/project/"+str(project["id"])+"/uploads/" in attachment
                download = urljoin(base,attachment)
                response = page.request.get(download, headers={"Authorization": auth["owner"]})
                assert response.status == 200 and response.body() == b"MR attachment\n"
                assert page.request.get(download, headers={"Authorization": auth["outsider"]}).status == 404
                discussion_root = api_root + "/merge_requests/1/discussions"
                assert api(discussion_root)[0]["individual_note"]
                page.get_by_test_id("comment-field").fill("Please review the example")
                frame.get_by_test_id("comment-button").locator("button[aria-expanded]").click()
                frame.get_by_role("option",name="Start thread",exact=False).click()
                with page.expect_response(lambda r:r.request.method=="POST" and urlsplit(r.url).path.endswith(("/notes","/notes.json"))) as submitted:
                    frame.get_by_role("button",name="Start thread",exact=True).click()
                assert submitted.value.status==200
                page.get_by_test_id("discussion-content").get_by_text("Please review the example",exact=True).wait_for()
                assert any(not group["individual_note"] for group in api(discussion_root))
                page.get_by_role("link",name="Commits 1",exact=True).click()
                page.get_by_role("link",name="Describe how to configure",exact=True).wait_for()
                page.get_by_role("link",name="Changes 2",exact=True).click()
                changes=page.locator("#diffs")
                changes.get_by_text("a real browser review",exact=False).first.wait_for()
                page.goto(url+"/1/diffs?view=parallel&w=1")
                changes.get_by_test_id("hunk-lines-parallel").first.wait_for()
                changes.get_by_role("combobox",name="Side-by-side",exact=True).click()
                page.get_by_role("option",name="Inline",exact=True).click()
                changes.get_by_test_id("hunk-lines-inline").first.wait_for()
                edit = page.get_by_test_id("edit-title-button")
                assert edit.get_attribute("href").endswith("/1/edit")
                edit.click()
                page.wait_for_url(url+"/1/edit")
                page.get_by_role("heading",name="Edit merge request !1").wait_for()
                assert page.get_by_test_id("issuable-form-title-field").input_value()=="Review documentation"
                description.fill("**Updated** branch documentation.")
                api(api_root+"/labels","POST",{"name":"Concurrent","color":"#445566"},201)
                api(api_root+"/merge_requests/1","PUT",{"add_labels":"Concurrent"})
                page.get_by_role("button",name="Save changes",exact=True).click()
                page.wait_for_url(url+"/1")
                page.get_by_test_id("description-content").locator("strong",has_text="Updated").wait_for()
                assert set(api(api_root+"/merge_requests/1")["labels"])=={"UX","Concurrent"}
                page.get_by_test_id("mr-code-dropdown").get_by_test_id("base-dropdown-toggle").click()
                assert page.get_by_test_id("download-email-patches-menu-item").get_attribute("href").endswith("/1.patch")
                assert page.get_by_test_id("download-plain-diff-menu-item").get_attribute("href").endswith("/1.diff")
                desktop = page.viewport_size
                reports_iid = pipeline_reports(page, api, api_root, url)
                page.set_viewport_size(desktop)
                publish_review(page, api, api_root, url, reports_iid)
                assert not errors, errors
                browser.close()
            mr=api(api_root+"/merge_requests/1")
            assert mr["web_url"]==url+"/1" and mr["sha"]==commit and mr["prepared_at"] and mr["milestone"]["id"]==milestone["id"]
            updated=api(api_root+"/merge_requests/1","PUT",{"title":"Renamed proposal"})
            assert updated["updated_at"]>mr["updated_at"]
            status, diff = smoke.api(base, review_path+"/1.diff",auth["owner"])
            base_sha = smoke.git(env,"rev-parse","HEAD^",cwd=checkout).stdout.strip().decode()
            expected_diff = smoke.git(env,"diff","--full-index",base_sha,commit,"--",cwd=checkout).stdout
            assert status==200 and diff==expected_diff and b"Binary files " in diff
            status, patch = smoke.api(base, review_path+"/1.patch",auth["owner"])
            expected_patch = smoke.git(env,"format-patch","--stdout","--binary","--signature=GitLab",
                                       base_sha+".."+commit,"--",cwd=checkout).stdout
            assert status==200 and patch==expected_patch and b"GIT binary patch" in patch
            for suffix in ["/1","/1.diff","/1.patch","/1/commits","/1/reports","/1/edit","/new",""]:
                assert smoke.api(base,review_path+suffix,auth["outsider"])[0]==404
            assert smoke.api(base,review_path+"/3",auth["owner"])[0]==404
            native="/api/projects/"+quote("parent/child",safe="")+"/reviews/reviews/"
            item=api(native+"1")["review"]
            assert api(native+item["id"])["review"]==item
            print("PASS: canonical nested MR creation, labels/assignee/milestone, integrated Chromium tabs, comment, exact patch/diff SHA, UUID aliases and ACLs")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-mr-ui-") as tmp:
        exercise(Path(tmp))
