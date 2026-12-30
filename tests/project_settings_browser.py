"""Submit stock CE project settings and confirm persisted values and access via REST."""

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in


def ci_settings(page, call, api, path):
    page.goto(path + "/-/settings/ci_cd")
    expect(page.locator("body")).to_have_attribute("data-page", "projects:settings:ci_cd:show")
    original = call(api)
    page.get_by_role("button", name="Expand General pipelines").click()
    page.locator('label[for="project_ci_separated_caches"]').click()
    page.get_by_label("Timeout", exact=True).fill("1h 15m")
    with page.expect_navigation():
        page.locator("#js-general-pipeline-settings").get_by_role("button", name="Save changes").click()
    saved = call(api)
    assert saved["build_timeout"] == 4500
    assert saved["ci_separated_caches"] != original["ci_separated_caches"]

    def mutation(response):
        return response.url.endswith("/api/graphql") and "projectCiCdSettingsUpdate" in (response.request.post_data or "")

    page.get_by_role("button", name="Expand Artifacts").click()
    keep = page.get_by_role("switch", name="Keep artifacts from most recent successful jobs")
    with page.expect_response(mutation):
        keep.click()
    assert call(api)["keep_latest_artifact"] != saved["keep_latest_artifact"]
    page.get_by_role("button", name="Expand Variables").click()
    panel = page.get_by_test_id("variables-settings-content")
    panel.get_by_text("Maintainer", exact=True).click()
    with page.expect_response(mutation):
        panel.get_by_role("button", name="Save changes").click()
    assert call(api)["ci_pipeline_variables_minimum_override_role"] == "maintainer"

    page.get_by_test_id("add-ci-variable-button").click()
    page.get_by_test_id("ci-variable-key").locator("input").fill("DEPLOY_REGION")
    page.get_by_test_id("ci-variable-value").fill("test-region")
    with page.expect_response("**/-/variables") as response:
        page.get_by_test_id("ci-variable-confirm-button").click()
    assert response.value.ok
    expect(panel.get_by_text("DEPLOY_REGION", exact=True)).to_be_visible()
    page.get_by_test_id("ci-variable-drawer").get_by_test_id("cancel-button").click()
    page.get_by_test_id("edit-ci-variable-button").click()
    page.get_by_test_id("ci-variable-description").fill("Updated from settings")
    with page.expect_response("**/-/variables") as response:
        page.get_by_test_id("ci-variable-confirm-button").click()
    assert response.value.ok
    assert call(api + "/variables/DEPLOY_REGION")["description"] == "Updated from settings"
    page.get_by_test_id("ci-variable-drawer").get_by_test_id("cancel-button").click()
    page.get_by_test_id("edit-ci-variable-button").click()
    page.get_by_test_id("ci-variable-delete-button").click()
    modal = page.get_by_test_id("ci-variable-drawer-confirm-delete-modal")
    with page.expect_response("**/-/variables") as response:
        modal.get_by_role("button", name="Delete", exact=True).click()
    assert response.value.ok and not call(api + "/variables")


def lifecycle(page, call, api, path):
    def advanced():
        page.goto(path + "/edit")
        page.get_by_role("button", name="Expand Advanced").click()

    advanced()
    with page.expect_navigation():
        page.get_by_test_id("export-project-link").click()
    assert call(api + "/export")["export_status"] in {"queued", "started", "finished"}
    advanced()
    with page.expect_navigation():
        page.get_by_test_id("archive-button").click()
    assert call(api)["archived"]
    advanced()
    with page.expect_navigation():
        page.get_by_test_id("unarchive-button").click()
    assert not call(api)["archived"]
    advanced()
    page.get_by_test_id("delete-button").click()
    expect(page.get_by_test_id("confirm-delete-button")).to_be_disabled()
    page.get_by_test_id("confirm-name-field").fill(path[1:])
    with page.expect_navigation():
        page.get_by_test_id("confirm-delete-button").click()
    original = path
    path = "/" + call(api)["path_with_namespace"]
    assert path != original and page.url.endswith(path + "/edit")
    advanced()
    with page.expect_navigation():
        page.get_by_role("button", name="Restore", exact=True).click()
    assert call(api)["path_with_namespace"] == original[1:]
    assert page.url.endswith(original + "/edit")


def project_members(page, outsider, base, call, api, path):
    source = call("/api/v4/projects", {"name": "Source project", "path": "source-project", "visibility": "internal"})
    page.goto("/" + source["path_with_namespace"] + "/edit")
    page.get_by_role("button", name="Expand Visibility", exact=False).click()
    access = page.get_by_role("checkbox", name="Users can request access")
    expect(access).to_be_checked()
    page.get_by_text("Users can request access", exact=True).click()
    with page.expect_navigation():
        page.get_by_test_id("project-features-save-button").click()
    assert call(f"/api/v4/projects/{source['id']}")["request_access_enabled"] is False
    expect(access).not_to_be_checked()
    call(f"/api/v4/projects/{source['id']}/members", {"username": "reader", "access_level": 20})
    group = call("/api/v4/groups", {"name": "Invitees", "path": "invitees"})
    call(f"/api/v4/groups/{group['id']}/members", {"username": "colleague", "access_level": 30})
    page.goto(path + "/-/project_members")
    expect(page.get_by_test_id("page-heading-description")).to_contain_text("or invite another group.")
    page.get_by_role("button", name="Import from a project", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_test_id("project-select-dropdown").locator("button").first.click()
    dialog.get_by_role("option").filter(has_text="Source project").click()
    with page.expect_navigation():
        dialog.get_by_role("button", name="Import project members", exact=True).click()
    imported = page.get_by_role("row").filter(has_text="@reader")
    expect(imported).to_contain_text("Reporter")
    expect(imported.get_by_role("link", name="owner", exact=True)).to_have_attribute("href", base + "/owner")
    assert any(member["username"] == "reader" and member["access_level"] == 20 for member in call(api + "/members"))

    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_role("button", name="Invite a group", exact=True).click()
    dialog.get_by_test_id("group-select-dropdown").locator("button").first.click()
    dialog.get_by_role("option").filter(has_text="Invitees").click()
    with page.expect_navigation():
        dialog.get_by_test_id("invite-modal-submit").click()
    assert [share["group_id"] for share in call(api)["shared_with_groups"]] == [group["id"]]
    assert any(member["username"] == "colleague" and member["access_level"] == 10
               for member in call(api + "/members/all"))
    page.set_viewport_size({"width": 1440, "height": 900})
    page.get_by_test_id("groups-list-tab").click()
    row = page.get_by_role("row").filter(has_text="Invitees")
    row.get_by_role("button", name="Guest", exact=True).click()
    drawer = page.get_by_test_id("role-details-drawer")
    drawer.get_by_role("combobox").click()
    page.get_by_role("option", name="Reporter").first.click()
    with page.expect_response(lambda r: r.request.method == "PUT" and path + "/-/group_links/" in r.url) as updated:
        drawer.get_by_role("button", name="Update role").click()
    assert updated.value.status == 200 and updated.value.json() == {}
    drawer.get_by_role("button", name="Close drawer").click()
    page.reload()
    expect(row.get_by_role("button", name="Reporter", exact=True)).to_be_visible()
    assert any(member["username"] == "colleague" and member["access_level"] == 20
               for member in call(api + "/members/all"))
    link_url = updated.value.url
    headers = {"Origin": base}
    assert outsider.request.put(link_url, headers=headers, data={"group_access": 40}).status == 404
    other = link_url.replace(path + "/-/", "/" + source["path_with_namespace"] + "/-/")
    assert page.request.put(other, headers=headers, data={"group_access": 40}).status == 404
    for days in (8, 7):
        expiry = (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()
        response = page.request.put(link_url, headers=headers, data={"group_link": {"expires_at": expiry}})
        assert response.status == 200 and response.json()["expires_soon"] == (days == 7)
        assert expiry + "T00:00:00Z" in response.json()["expires_in"]
        share = call(api)["shared_with_groups"][0]
        assert share["expires_at"] == expiry and share["group_access_level"] == 20
    page.reload()
    with page.expect_response(lambda r: r.request.method == "PUT" and r.url == link_url) as cleared:
        row.get_by_test_id("clear-button").click()
    assert cleared.value.status == 200 and cleared.value.json() == {}
    assert call(api)["shared_with_groups"][0]["expires_at"] is None
    row.get_by_test_id("remove-group-link-button").click()
    with page.expect_navigation():
        dialog.get_by_role("button", name="Remove group", exact=True).click()
    assert call(api)["shared_with_groups"] == []
    assert all(member["username"] != "colleague" for member in call(api + "/members/all"))


def upload_avatar(page, base, path, content):
    return page.request.post(
        path + "/-/settings/general", headers={"Origin": base}, max_redirects=0,
        multipart={
            "update_section": "js-general-settings",
            "project[name]": "Invalid change",
            "project[description]": "This edit must not persist",
            "project[topics]": "",
            "project[avatar]": {"name": "photo.png", "mimeType": "image/png", "buffer": content},
        },
    )


def exercise(root, env):
    with smoke.cluster(root, env) as db:
        env = env | {"DATABASE_URL": db}
        tokens = {
            user: smoke.run(smoke.BINARY, "create-user", user, env=env).stdout.decode().strip()
            for user in ("owner", "outsider", "reader", "colleague")
        }
        with smoke.application(root, env) as base, sync_playwright() as driver:
            def call(path, body=None):
                method = "POST" if body else "GET"
                code, raw = smoke.api(base, path, "Bearer " + tokens["owner"], method, body)
                assert code == (201 if body else 200), (path, code)
                return json.loads(raw)

            team = call("/api/v4/groups", {"name": "Research", "path": "research"})
            tools = call("/api/v4/groups", {
                "name": "Tools", "path": "tools", "parent_id": team["id"],
            })
            project = call("/api/v4/projects", {
                "namespace_id": tools["id"], "name": "demo", "initialize_with_readme": True,
                "topics": ["rust"], "description": "Original description",
            })
            api = f"/api/v4/projects/{project['id']}"
            path = "/research/tools/demo"
            topic_search = {
                "query": """query searchProjectTopics($search: String, $organizationId: OrganizationsOrganizationID) {
                    topics(search: $search, organizationId: $organizationId) {
                        nodes { id name title avatarUrl }
                    }
                }""",
                "variables": {"search": "ru", "organizationId": "gid://gitlab/Organizations::Organization/1"},
            }
            for actor, expected in (("owner", ["rust"]), ("outsider", [])):
                code, raw = smoke.api(base, "/api/graphql", "Bearer " + tokens[actor], "POST", topic_search)
                assert code == 200 and "errors" not in json.loads(raw)
                topics = json.loads(raw)["data"]["topics"]["nodes"]
                assert [topic["name"] for topic in topics] == expected
            browser = driver.chromium.launch(executable_path=env["CHROMIUM"])
            page = browser.new_page(base_url=base, locale="en-US")
            sign_in(page, base, "owner", password(env, "owner"))
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(path + "?view=settings")
            expect(page).to_have_url(base + path + "/edit")
            expect(page.locator("body")).to_have_attribute("data-page", "projects:edit")
            expect(page.get_by_test_id("breadcrumb-links")).to_contain_text("General Settings")
            expect(page.get_by_test_id("project-name-field")).to_have_value("demo")
            permissions = page.get_by_test_id("visibility-features-permissions-content")
            expect(permissions.locator(".settings-content")).to_have_css("max-height", "1px")
            expect(page.locator("#project_description")).to_have_value("Original description")
            expect(page.get_by_text("Project avatar", exact=True)).to_be_visible()
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            page.locator('input[name="project[avatar]"]').set_input_files(
                {"name": "logo.png", "mimeType": "image/png", "buffer": png}
            )
            page.get_by_test_id("project-name-field").fill("Example project")
            page.locator("#project_description").fill('New description <hello> & "world"')
            with page.expect_navigation():
                page.get_by_test_id("save-naming-topics-avatar-button").click()
            saved = call(api)
            assert saved["name"] == "Example project" and saved["topics"] == ["rust"]
            avatar = saved["avatar_url"]
            response = page.request.get(avatar)
            assert response.ok and response.body() == png
            assert response.headers["content-type"] == "image/png"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert "no-store" in response.headers["cache-control"]
            assert smoke.api(base, api + "/avatar", "Bearer " + tokens["outsider"])[0] == 404
            for rejected in (b"<svg/>", png + bytes(200 * 1024)):
                assert upload_avatar(page, base, path, rejected).status == 400
                assert page.request.get(avatar).body() == png
                assert call(api)["name"] == saved["name"]
            expect(page.locator('.js-general-settings-form img[src*="/avatar"]')).to_be_visible()
            expect(page.get_by_test_id("save-naming-topics-avatar-button")).to_be_disabled()
            page.locator("#project_description").fill("Second edit without a new file")
            with page.expect_navigation():
                page.get_by_test_id("save-naming-topics-avatar-button").click()
            assert page.request.get(avatar).body() == png
            page.locator("#project_description").fill(saved["description"])
            page.get_by_role("button", name="Remove avatar", exact=True).click()
            with page.expect_navigation():
                page.get_by_test_id("save-naming-topics-avatar-button").click()
            assert call(api)["avatar_url"] is None
            assert page.request.get(avatar).status == 404
            expect(page.locator("#project_description")).to_have_value(saved["description"])
            page.get_by_role("button", name="Expand Visibility", exact=False).click()
            expect(permissions.locator(".settings-content")).to_have_css("max-height", "none")
            expect(page.locator('label[for="forking_access_level"]')).to_be_hidden()
            expect(page.locator('label[for="repository_access_level"]')).to_be_visible()
            page.get_by_role("switch", name="Git Large File Storage (LFS)").click()
            with page.expect_navigation():
                page.get_by_test_id("project-features-save-button").click()
            assert call(api)["lfs_enabled"] != saved["lfs_enabled"]

            page.goto(path + "/-/settings/merge_requests")
            expect(page.locator("body")).to_have_attribute("data-page", "projects:settings:merge_requests:show")
            removal = page.locator("#project_remove_source_branch_after_merge")
            original = saved["remove_source_branch_after_merge"]
            assert removal.is_checked() == original
            page.locator('label[for="project_remove_source_branch_after_merge"]').click()
            for control in ("project_merge_method_rebase_merge", "project_project_setting_attributes_squash_option_always",
                            "project_only_allow_merge_if_all_discussions_are_resolved"):
                page.locator(f'label[for="{control}"]').click()
            with page.expect_navigation():
                page.get_by_test_id("save-merge-request-changes-button").click()
            updated = call(api)
            assert updated["remove_source_branch_after_merge"] != original
            assert removal.is_checked() != original
            assert updated["merge_method"] == "rebase_merge"
            assert updated["squash_option"] == "always"
            assert updated["only_allow_merge_if_all_discussions_are_resolved"]
            expect(page.locator("#project_merge_method_rebase_merge")).to_be_checked()

            page.goto(path + "/edit")
            page.get_by_role("button", name="Expand Advanced").click()
            page.get_by_test_id("project-path-field").fill("renamed")
            with page.expect_navigation():
                page.get_by_test_id("change-path-button").click()
            path = "/research/tools/renamed"
            expect(page).to_have_url(base + path + "/edit")
            assert call(api)["path"] == "renamed"
            page.get_by_role("button", name="Expand Advanced").click()
            page.get_by_role("button", name="Select namespace").click()
            page.get_by_test_id("user-transfer-locations").get_by_text("owner", exact=True).click()
            page.get_by_test_id("transfer-project-button").click()
            expect(page.get_by_test_id("confirm-danger-modal-button")).to_be_disabled()
            page.get_by_test_id("confirm-danger-field").fill(path[1:])
            with page.expect_navigation():
                page.get_by_test_id("confirm-danger-modal-button").click()
            path = "/owner/renamed"
            expect(page).to_have_url(base + path + "/edit")
            assert call(api)["path_with_namespace"] == path[1:]

            ci_settings(page, call, api, path)
            lifecycle(page, call, api, path)
            call(api + "/variables", {
                "key": "HIDDEN_REGION", "value": "test-hidden-value", "masked_and_hidden": True,
            })
            query = {
                "query": """query Variables($path: ID!) {
                    project(fullPath: $path) { ciVariables(first: 10) { nodes { key value hidden } } }
                }""", "variables": {"path": path[1:]},
            }
            for actor in ("owner", "outsider"):
                code, raw = smoke.api(base, "/api/graphql", "Bearer " + tokens[actor], "POST", query)
                assert code == 200 and b"test-hidden-value" not in raw
                if actor == "owner":
                    variables = json.loads(raw)["data"]["project"]["ciVariables"]["nodes"]
                    assert variables == [{"key": "HIDDEN_REGION", "value": None, "hidden": True}]
                else:
                    assert b"HIDDEN_REGION" not in raw
            outsider = browser.new_page(base_url=base)
            sign_in(outsider, base, "outsider", password(env, "outsider"))
            for suffix in ("/edit", "/-/settings/merge_requests", "/-/settings/ci_cd"):
                assert outsider.goto(path + suffix).status == 404
            assert upload_avatar(outsider, base, path, png).status == 404
            assert call(api)["avatar_url"] is None
            project_members(page, outsider, base, call, api, path)
            assert not errors, errors
            browser.close()
    print("PASS: CE general, merge requests, CI/CD settings, project transfer, persistence and access")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-project-settings-") as directory:
        exercise(Path(directory), os.environ.copy())
