"""Project and MR squash settings, durable outcomes, and a policy change during Git computation."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile

import gitlab
from playwright.sync_api import expect, sync_playwright

import smoke
from merge_support import merge_tree_gate, submit_merge
from work_item_session import password, sign_in


def exercise(root):
    scripts, arm, held, resume = merge_tree_gate(root)
    env=os.environ|{"PATH":str(scripts)+":"+os.environ["PATH"],"GIT_AUTHOR_NAME":"A","GIT_COMMITTER_NAME":"A",
                    "GIT_AUTHOR_EMAIL":"a@test.invalid","GIT_COMMITTER_EMAIL":"a@test.invalid"}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("owner","member")}
        auth={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(root,env,with_process=True) as (base,service):
            admin=gitlab.Gitlab(base,private_token=tokens["owner"])
            member=gitlab.Gitlab(base,private_token=tokens["member"])
            member.auth()
            project=admin.projects.create({"name":"test","squash_option":"default_on","initialize_with_readme":True,"merge_method":None})
            assert project.squash_option=="default_on" and admin.projects.list()[0].squash_option=="default_on"
            project.members.create({"user_id":member.user.id,"access_level":30})
            project_url=f"/api/v4/projects/{project.id}"
            def edit_project(fields,actor="owner"):
                return smoke.api(base,project_url,auth[actor],"PUT",fields)
            assert edit_project({"squash_option":"never"},"member")[0]==403
            project.only_allow_merge_if_all_discussions_are_resolved=True
            project.save()
            assert admin.projects.get(project.id).squash_option=="default_on"
            assert edit_project({"squash_option":"invalid"})[0]>=400
            def policy(value):
                status,body=edit_project({"squash_option":value})
                assert status==200 and json.loads(body)["only_allow_merge_if_all_discussions_are_resolved"]
            work=root/"clone"
            smoke.git(env,"clone",project.http_url_to_repo,work,credentials=auth["owner"])
            def git(*args):
                return smoke.git(env,*args,cwd=work,credentials=auth["owner"])
            initial=git("rev-parse","HEAD").stdout.decode().strip()
            (work/"change").write_text("new\n")
            git("add",".")
            git("commit","-m","Source")
            head=git("rev-parse","HEAD").stdout.decode().strip()
            git("push","origin","HEAD:feature")
            author=member.projects.get(project.id)
            def review(branch,**fields):
                project.branches.create({"branch":branch,"ref":initial})
                return author.mergerequests.create({"source_branch":"feature","target_branch":branch,"title":branch}|fields)
            def accept(mr,fields):
                return smoke.api(base,project_url+f"/merge_requests/{mr.iid}/merge",auth["owner"],"PUT",
                                 {"sha":head,"base_sha":initial}|fields)
            def retained(mr):
                return project.mergerequests.get(mr.iid)
            automatic=review("automatic")
            explicit=review("preference",squash=False)
            assert automatic.squash and automatic.squash_on_merge
            assert not explicit.squash and not explicit.squash_on_merge
            policy("default_off")
            assert retained(automatic).squash_on_merge and not retained(explicit).squash_on_merge
            explicit.squash=True
            explicit.save()
            assert retained(explicit).squash_on_merge
            with sync_playwright() as playwright:
                chromium=playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=chromium.new_page(locale="en-US")
                sign_in(page,base,"owner",password(env,"owner"))
                page.goto(project.web_url+"/-/settings/merge_requests")
                page.locator('label[for="project_project_setting_attributes_squash_option_always"]').click()
                with page.expect_navigation():
                    page.get_by_test_id("save-merge-request-changes-button").click()
                assert project.mergerequests.get(automatic.iid).squash_on_merge and admin.projects.get(project.id).squash_option=="always"
                expect(page.locator("#project_project_setting_attributes_squash_option_always")).to_be_checked()
                submit_merge(page, explicit.web_url, head, squash=True, required=True, squash_message="Browser result")
                chromium.close()
            merged=retained(explicit)
            assert merged.state=="merged" and merged.squash_on_merge
            assert project.branches.get("feature").commit["id"]==head
            assert project.branches.get("preference").commit["id"]==merged.squash_commit_sha==merged.merge_commit_sha
            commit=project.commits.get(merged.squash_commit_sha)
            assert commit.title=="Browser result" and commit.parent_ids==[initial]
            assert accept(automatic,{"squash":False})[0]==405
            assert accept(automatic,{"strategy":"merge_commit"})[0]==405
            arm.write_text(f"{initial} {head}")
            with ThreadPoolExecutor(1) as threads:
                pending=threads.submit(accept,automatic,{})
                try:
                    smoke.wait_for(held.exists,service,root/"app.log")
                    assert not pending.done() and project.branches.get("automatic").commit["id"]==initial
                    policy("never")
                    assert not pending.done(), "merge returned before the policy change took effect"
                finally:resume.touch()
                assert pending.result()[0]==405
            assert project.branches.get("automatic").commit["id"]==initial and retained(automatic).state=="opened"
            assert retained(automatic).squash and not retained(automatic).squash_on_merge
            assert accept(automatic,{"squash":True})[0]==405
            assert accept(automatic,{})[0]==200
            assert retained(automatic).merge_commit_sha==head and retained(automatic).squash_commit_sha is None
            policy("always")
            mr_by_id={mr.iid:mr for mr in project.mergerequests.list()}
            assert not mr_by_id[automatic.iid].squash_on_merge
            assert mr_by_id[explicit.iid].squash_commit_sha==merged.squash_commit_sha
            assert accept(automatic,{})[0]==200
            assert accept(automatic,{"squash":True})[0]==409
            assert accept(explicit,{"squash_commit_message":"Browser result"})[0]==200
            inherited=review("forced",squash=False)
            assert inherited.squash_on_merge
            policy("default_off")
            ordinary=review("plain")
            assert not ordinary.squash_on_merge
    print("PASS: four project policies, per-MR overrides, direct SDK and Chromium edits, conflict at publication after a policy switch, list/detail and retry retain the committed outcome")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-squash-policy-") as temp:
        exercise(Path(temp))
