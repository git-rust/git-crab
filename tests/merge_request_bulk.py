"""Exercise the CE project MR list and its bulk-update sidebar."""
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import smoke
import work_item_session


def exercise(root, env):
    with smoke.cluster(root, env) as db:
        env = env | {"DATABASE_URL": db}
        auth = {user: "Bearer " + smoke.run(smoke.BINARY, "create-user", user, env=env).stdout.decode().strip()
                for user in ("owner", "developer", "reporter")}
        with smoke.application(root, env) as base, sync_playwright() as driver:
            listing = "/engineering/nested/bulk/-/merge_requests"
            action = listing + "/bulk_update"

            def api(path, data=None):
                status, raw = smoke.api(base, "/api/v4/" + path, auth["owner"],
                                        "GET" if data is None else "POST", data)
                assert status == (200 if data is None else 201), (path, status)
                return json.loads(raw)

            def project(name, **options):
                created = api("projects", {"name": name, "initialize_with_readme": True, **options})
                return "projects/" + str(created["id"])

            def create(scope, name):
                api(scope + "/repository/files/change", {"branch": name, "start_branch": "main",
                                                          "content": name, "commit_message": name})
                return api(scope + "/merge_requests", {"source_branch": name, "target_branch": "main",
                                                        "title": "Review " + name})

            # Ensure global IDs differ from project-local IIDs.
            other = create(project("external"), "outside")
            group = api("groups", {"name": "Engineering", "path": "engineering"})
            subgroup = api("groups", {"name": "Nested", "path": "nested", "parent_id": group["id"]})
            scope = project("bulk", namespace_id=subgroup["id"])
            selected = [create(scope, name) for name in ("alpha", "beta")]
            untouched = create(scope, "gamma")
            for username, level in [("reporter", 20), ("developer", 30)]:
                user = api("users?username=" + username)[0]
                api(scope + "/members", {"user_id": user["id"], "access_level": level})
            milestone = api(scope + "/milestones", {"title": "Launch"})
            api(scope + "/labels", {"name": "UX", "color": "#AABBDD"})
            api(f"groups/{group['id']}/labels", {"name": "Inherited", "color": "#BBCCDD"})

            def detail(mr):
                return api(scope + "/merge_requests/" + str(mr["iid"]))

            def allowed(user):
                status, raw = smoke.api(base, listing, auth[user])
                assert status == 200
                return b'data-can-bulk-update="true"' in raw and b'class="bulk-update"' in raw

            def submit(user, ids):
                payload = {"update": {"issuable_ids": ids, "state_event": "close"}}
                return smoke.api(base, action, auth[user], "POST", payload)[0]

            ids = ",".join(str(mr["id"]) for mr in selected)
            assert not allowed("reporter") and allowed("developer")
            labels = listing.removesuffix("/merge_requests") + "/labels.json?include_ancestor_groups=true"
            assert smoke.api(base, labels, auth["reporter"])[0] == 404
            status, raw = smoke.api(base, labels, auth["owner"])
            assert status == 200 and {label["title"] for label in json.loads(raw)} == {"Inherited", "UX"}
            assert submit("reporter", ids) in (403, 404)
            assert submit("developer", ids) in (403, 404)  # Cannot close another author's MRs.
            assert submit("owner", "") == 400
            assert submit("owner", f"{ids},{other['id']}") == 404
            assert all(detail(mr)["state"] == "opened" for mr in selected)

            browser = driver.chromium.launch(executable_path=env["CHROMIUM"])
            page = browser.new_page(locale="en-US", viewport={"width": 1512, "height": 920})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            work_item_session.sign_in(page, base, "owner", work_item_session.password(env, "owner"))

            def change(clear):
                page.goto(base + listing + ("?state=closed" if clear else ""))
                page.get_by_test_id("bulk-edit").click()
                panel = page.get_by_role("complementary", name="Bulk update", exact=True)
                button = panel.get_by_role("button", name="Update selected")
                expect(button).to_be_disabled()
                for mr in selected:
                    page.locator(f'.issuable-list input[type=checkbox][data-id="{mr["id"]}"]').check(force=True)
                expect(button).to_be_enabled()
                choices = [
                    ("combobox", "Select state", "option", "Open" if clear else "Closed"),
                    ("button", "Select assignee", "menuitem", "Unassigned" if clear else "owner @owner"),
                    ("button", "Select labels", "link", "UX"),
                    ("button", "Select milestone", "menuitem", "No milestone" if clear else "Launch"),
                    ("combobox", "Select subscription", "option", "Subscribe" if clear else "Unsubscribe"),
                ]
                for role, name, item, value in choices:
                    panel.get_by_role(role, name=name, exact=True).click()
                    panel.get_by_role(item, name=value, exact=True).click()
                    if name == "Select labels":
                        panel.get_by_role("button", name="Close", exact=True).click()
                    else:
                        page.keyboard.press("Escape")
                # CE reloads the list immediately on success. Read the actual server
                # response before navigation discards the browser's network body.
                results = []

                def capture(route):
                    reply = route.fetch(max_redirects=0)
                    results.append((reply.status, reply.json() if reply.status == 200 else None))
                    route.fulfill(response=reply)

                page.route(base + action, capture, times=1)
                with page.expect_response(lambda r: urlsplit(r.url).path == action):
                    button.click()
                assert results == [(200, {"notice": "2 merge_requests updated"})]
                expect(panel).not_to_be_visible(timeout=20000)

            change(False)
            for mr in selected:
                row = detail(mr)
                assert row["state"] == "closed" and row["assignee"]["username"] == "owner"
                assert row["labels"] == ["UX"] and row["milestone"]["id"] == milestone["id"]
                assert not row["subscribed"]
            assert detail(untouched)["state"] == "opened"
            change(True)
            for mr in selected:
                row = detail(mr)
                assert row["state"] == "opened" and row["assignee"] is None
                assert not row["labels"] and row["milestone"] is None and row["subscribed"]
            assert not errors, errors
            browser.close()
            api(scope + "/archive", {})
            assert not allowed("owner") and submit("owner", ids) == 403
            assert all(detail(mr)["state"] == "opened" for mr in selected)
            print("PASS: CE bulk MR state, assignee, labels, milestone, subscriptions, project scope and access")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-mr-bulk-") as directory:
        exercise(Path(directory), os.environ.copy())
