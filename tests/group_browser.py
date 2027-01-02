"""Administer a subgroup from Chromium; verify members' live Git and browser access."""
from pathlib import Path
import os
import re
import secrets
import subprocess
import tempfile
import time
import gitlab
from playwright.sync_api import expect, sync_playwright
import smoke


def group_lifecycle(owner, visitor, admin):
    """Use the CE form and confirmation dialogs on an isolated group."""
    research=admin.groups.get("research")
    lab=admin.groups.create({"name":"Lab","path":"lab"})
    def edit(section="advanced-settings-content"):
        owner.goto(admin.groups.get(lab.id).web_url+"/-/edit")
        panel=owner.get_by_test_id(section)
        expect(owner.locator("body")).to_have_attribute("data-page","groups:edit")
        if section!="general-settings":
            panel.get_by_role("button",name="Expand").click()
        return panel
    assert visitor.goto(lab.web_url+"/-/edit").status==404
    panel=edit("general-settings")
    panel.get_by_test_id("group-name-field").fill("Lab tools")
    panel.locator("#group_description").fill("Engineering & development")
    with owner.expect_navigation():
        panel.get_by_test_id("save-name-visibility-settings-button").click()
    updated=admin.groups.get(lab.id)
    assert updated.name=="Lab tools" and updated.description=="Engineering & development"
    panel=edit("permissions-settings")
    panel.get_by_test_id("project-creation-level-dropdown").select_option("2")
    panel.locator("#group_two_factor_grace_period").fill("24")
    with owner.expect_navigation():
        panel.get_by_test_id("save-permissions-changes-button").click()
    updated=admin.groups.get(lab.id)
    assert updated.project_creation_level=="developer" and updated.two_factor_grace_period==24
    panel=edit()
    panel.locator("#group_path").fill("lab-tools")
    with owner.expect_navigation():
        panel.get_by_role("button",name="Change group URL").click()
    assert admin.groups.get(lab.id).path=="lab-tools"
    for action in ("archive","unarchive"):
        panel=edit()
        with owner.expect_navigation():
            panel.get_by_test_id(action+"-button").click()
        assert admin.groups.get(lab.id).archived==(action=="archive")
    panel=edit()
    panel.get_by_test_id("transfer-locations-dropdown").get_by_role("button").first.click()
    panel.get_by_test_id("group-transfer-item").filter(has_text=re.compile(r"^\s*Research\s*$")).click()
    panel.get_by_test_id("transfer-group-button").click()
    owner.get_by_test_id("confirm-danger-field").fill("lab-tools")
    with owner.expect_navigation():
        owner.get_by_test_id("confirm-danger-modal-button").click()
    for _ in range(50):
        if admin.groups.get(lab.id).parent_id==research.id:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("Group transfer failed")
    panel=edit()
    panel.get_by_test_id("delete-button").click()
    owner.get_by_test_id("confirm-name-field").fill("research/lab-tools")
    with owner.expect_navigation():
        owner.get_by_test_id("confirm-delete-button").click()
    assert admin.groups.get(lab.id).marked_for_deletion_on
    panel=edit()
    with owner.expect_navigation():
        panel.get_by_role("button",name="Restore",exact=True).click()
    assert not admin.groups.get(lab.id).pending_deletion


def exercise(root, env):
    with smoke.cluster(root,env) as db:
        env=env|{"DATABASE_URL":db}
        mailer=root/"capture-invitation"
        mailer.write_text("#!/bin/sh\ncat >/dev/null\n")
        mailer.chmod(0o700)
        env["FORGE_SENDMAIL"]=str(mailer)
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ["owner","visitor"]}
        future=smoke.run("psql","-XAtq",db,"-c","SELECT (statement_timestamp() AT TIME ZONE 'UTC')::date+3",env=env).stdout.decode().strip()
        with smoke.application(root,env) as base, sync_playwright() as driver:
            browser=driver.chromium.launch(executable_path=os.environ["CHROMIUM"])
            def page(user):
                password=secrets.token_urlsafe(24)
                subprocess.run([smoke.BINARY,"set-password",user],input=password+"\n",text=True,check=True,env=env,stdout=subprocess.DEVNULL)
                tab=browser.new_page(locale="en-US",timezone_id="UTC");tab.goto(base+"/users/sign_in")
                tab.get_by_test_id("username-field").fill(user);tab.get_by_test_id("password-field").fill(password)
                tab.get_by_test_id("sign-in-button").click();tab.wait_for_url(base+"/");return tab
            owner=page("owner");owner.goto(base+"/dashboard/groups")
            owner.get_by_test_id("new-group-button").click()
            owner.get_by_test_id("panel-link").filter(has_text="Create group").click()
            owner.get_by_test_id("group-name-field").fill("Research")
            owner.get_by_test_id("group-path-field").fill("research")
            owner.get_by_test_id("create-group-button").click()
            owner.get_by_role("heading",name="Research",exact=True).wait_for()
            root_url=owner.url
            errors=[]
            owner.on("pageerror",lambda error:errors.append(str(error)))
            def member_row():
                return owner.get_by_role("row").filter(has_text="@visitor")
            def invite(role):
                owner.get_by_role("button",name="Invite members",exact=True).click()
                dialog=owner.get_by_role("dialog",name="Invite members")
                dialog.get_by_test_id("members-token-select-input").fill("visitor")
                dialog.get_by_role("option",name="visitor").first.click()
                dialog.get_by_role("combobox",name="Role Guest").click()
                dialog.get_by_role("option",name=role).click()
                dialog.get_by_role("button",name="Grant temporary access").click()
                dialog.get_by_test_id("gl-datepicker-input").fill(future)
                dialog.get_by_role("heading").first.click()
                with owner.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/invitations")) as invited:
                    dialog.get_by_test_id("invite-modal-submit").click()
                assert invited.value.status==201
                row=member_row()
                expect(row.get_by_role("button",name=role,exact=True)).to_be_visible(timeout=12000)
                expect(row.get_by_role("textbox",name="Enter date")).to_have_value(future)
            def clear_expiration():
                with owner.expect_response(lambda r:r.request.method=="PUT" and "/-/members/" in r.url) as saved:
                    member_row().get_by_role("button",name="Clear date").click()
                assert saved.value.status==204
                expect(member_row().get_by_role("textbox",name="Enter date")).to_have_value("")
            def remove():
                member_row().get_by_role("button",name="More actions").click()
                owner.get_by_text("Remove member",exact=True).filter(visible=True).click()
                with owner.expect_navigation():
                    owner.get_by_test_id("remove-member-button").click()
            owner.goto(root_url+"/-/group_members")
            expect(owner.locator("body")).to_have_attribute("data-page","groups:group_members:index")
            invite("Developer")
            owner.goto(root_url)
            owner.get_by_test_id("new-subgroup-button").click()
            owner.get_by_test_id("group-name-field").fill("Tools")
            owner.get_by_test_id("group-path-field").fill("tools")
            owner.get_by_test_id("create-group-button").click()
            owner.get_by_role("heading",name="Tools",exact=True).wait_for()
            subgroup_url=owner.url
            owner.get_by_test_id("new-project-button").click()
            owner.locator('[data-testid="panel-link"][data-qa-panel-name="blank_project"]').click()
            owner.get_by_test_id("project-name").fill("Runner")
            owner.get_by_test_id("project-path").focus()
            expect(owner.get_by_test_id("project-path")).to_have_value("runner")
            owner.get_by_test_id("project-create-button").click()
            owner.get_by_test_id("file-name-link").filter(has_text="README.md").wait_for()
            assert owner.url.endswith("/research/tools/runner")
            admin=gitlab.Gitlab(base,private_token=tokens["owner"])
            project=admin.projects.get("research/tools/runner")
            owner.goto(base+"/?group=research")
            expect(owner).to_have_url(root_url)
            expect(owner.locator("body")).to_have_attribute("data-page","groups:show")
            owner.get_by_role("button",name="Show children of Tools").click()
            expect(owner.get_by_role("link",name="Runner",exact=True)).to_have_attribute("href","/research/tools/runner")
            for kind in ("projects","groups"):
                owner.get_by_role("tab",name="Shared "+kind).click()
                expect(owner.get_by_role("heading",name=f"This group has not been invited to any other {kind}.")).to_be_visible()
            with owner.expect_response(lambda r:"/children.json" in r.url and "active=false" in r.url) as inactive:
                owner.get_by_role("tab",name="Inactive").click()
            assert inactive.value.json()==[]
            owner.goto(root_url+"/-/edit")
            owner.get_by_test_id("permissions-settings").get_by_role("button",name="Expand").click()
            owner.get_by_test_id("project-creation-level-dropdown").select_option("2")
            with owner.expect_navigation():
                owner.get_by_test_id("save-permissions-changes-button").click()
            assert admin.groups.get("research").project_creation_level=="developer"
            visitor=page("visitor")
            visitor.goto(subgroup_url)
            visitor.get_by_role("heading",name="Tools",exact=True).wait_for()
            tools = admin.groups.get("research/tools")
            assert tools.project_creation_level == "developer"
            expect(visitor.get_by_test_id("new-project-button")).to_be_visible()
            tools.project_creation_level = "maintainer"
            tools.save()
            visitor.reload()
            expect(visitor.get_by_role("heading", name="Tools", exact=True)).to_be_visible()
            expect(visitor.get_by_test_id("new-project-button")).to_be_hidden()
            visitor.get_by_role("link",name="Runner",exact=True).click()
            visitor.get_by_test_id("file-name-link").filter(has_text="README.md").click()
            visitor.get_by_test_id("simple-blob-viewer-button").click()
            visitor.locator("main code[data-testid=content]").filter(has_text="# Runner").wait_for()
            visitor.goto(base+"/research/tools/runner/-/work_items")
            visitor.get_by_role("link",name="New item",exact=True).first.wait_for()
            assert visitor.goto(base+"/research/tools/runner?view=settings").status==404
            cred=smoke.auth("visitor",tokens["visitor"])
            assert smoke.git(env,"ls-remote",project.http_url_to_repo,"HEAD",credentials=cred).stdout
            members=project.web_url+"/-/project_members"
            visitor.goto(members)
            expect(visitor.get_by_role("button",name="Invite members",exact=True)).to_have_count(0)
            expect(visitor.get_by_role("row").filter(has_text="@visitor")).to_contain_text("Inherited from")
            owner.goto(members)
            expect(owner.locator("body")).to_have_attribute("data-page","projects:project_members:index")
            expect(member_row()).to_contain_text("Inherited from")
            owner.get_by_test_id("directMembers-tab-title").click()
            expect(member_row()).to_have_count(0)
            # Direct grants may only increase effective access, matching the API.
            invite("Maintainer")
            clear_expiration()
            direct=next(m for m in project.members.list() if m.username=="visitor")
            assert direct.access_level==40 and direct.expires_at is None
            assert project.members_all.get(direct.id).access_level==40
            remove()
            assert project.members_all.get(direct.id).expires_at==future
            expect(member_row()).to_contain_text("Inherited from")
            # Pending invitation actions use the CE row ID, never a token or email in the URL.
            status,_=smoke.api(base,f"/api/v4/projects/{project.id}/invitations",smoke.auth("owner",tokens["owner"]),"POST",
                               {"email":"planner@example.invalid","access_level":15})
            assert status==201
            visitor.goto(members)
            expect(visitor.get_by_test_id("invite-tab-title")).to_have_count(0)
            assert "planner@example.invalid" not in visitor.content()
            owner.goto(members)
            owner.get_by_test_id("invite-tab-title").click()
            pending=owner.get_by_role("row").filter(has_text="planner@example.invalid")
            expect(pending).to_contain_text("Planner")
            pending.get_by_test_id("delete-member-button").click()
            with owner.expect_navigation():
                owner.get_by_test_id("remove-member-button").click()
            expect(owner.get_by_test_id("invite-tab-title")).to_have_count(0)
            assert not project.invitations.list()
            owner.goto(root_url+"/-/group_members")
            clear_expiration()
            member_row().get_by_role("button",name="Developer",exact=True).click()
            drawer=owner.get_by_test_id("role-details-drawer")
            drawer.get_by_role("combobox").click()
            owner.get_by_role("option",name="Reporter").first.click()
            with owner.expect_response(lambda r:r.request.method=="PUT" and "/-/members/group/" in r.url) as updated:
                drawer.get_by_role("button",name="Update role").click()
            assert updated.value.status==204
            assert updated.value.request.post_data_json["access_level"]==20
            expect(drawer.get_by_text("Role was successfully updated.",exact=True)).to_be_visible()
            drawer.get_by_role("button",name="Close drawer").click()
            owner.reload()
            expect(member_row().get_by_role("button",name="Reporter",exact=True)).to_be_visible()
            assert project.members_all.get(direct.id).access_level==20
            remove()
            expect(member_row()).to_have_count(0)
            assert visitor.goto(project.web_url).status==404
            assert smoke.git(env,"ls-remote",project.http_url_to_repo,"HEAD",credentials=cred,check=False).returncode
            group_lifecycle(owner,visitor,admin)
            assert not errors, errors
            browser.close()
    print("PASS: Chromium group/subgroup/project creation, inherited role, nested browser navigation, role change and revocation confirmed by Git")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-group-browser-") as d: exercise(Path(d),os.environ.copy())
