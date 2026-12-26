"""Custom two-parent commit messages, exact retries, and no-op merge rejection."""
import json
import os
from pathlib import Path
import tempfile

import gitlab
from playwright.sync_api import sync_playwright

import smoke
from merge_support import submit_merge
from work_item_session import password, sign_in


def exercise(root):
    env=os.environ|{"GIT_AUTHOR_NAME":"A","GIT_COMMITTER_NAME":"A","GIT_AUTHOR_EMAIL":"a@test.invalid","GIT_COMMITTER_EMAIL":"a@test.invalid"}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        token=smoke.run(smoke.BINARY,"create-user","owner",env=env).stdout.decode().strip()
        auth=smoke.auth("owner",token)
        with smoke.application(root,env) as base:
            owner=gitlab.Gitlab(base,private_token=token)
            project=owner.projects.create({"name":"messages","initialize_with_readme":True,"merge_method":"ff"})
            checkout=root/"clone"
            smoke.git(env,"clone",project.http_url_to_repo,checkout,credentials=auth)
            def git(*args):
                return smoke.git(env,*args,cwd=checkout,credentials=auth).stdout.decode().strip()
            initial=git("rev-parse","HEAD")
            git("commit","--allow-empty","-m","Proposed")
            git("push","origin","HEAD:topic")
            head=git("rev-parse","HEAD")
            def create(branch):
                project.branches.create({"branch":branch,"ref":initial})
                return project.mergerequests.create({"source_branch":"topic","target_branch":branch,"title":"Proposal"})
            def merge(mr,payload,suffix=""):
                return smoke.api(base,f"/api/v4/projects/{project.id}/merge_requests/{mr.iid}/merge"+suffix,auth,"PUT",payload)
            mr=create("manual")
            message="Integrate proposal\n\nТема и подробности"
            payload={"strategy":"merge_commit","merge_commit_message":message,"sha":head,"base_sha":initial}
            # A permitted fast-forward cannot carry a merge message. A disallowed
            # method fails the project policy check before validating this pairing.
            assert project.merge_method=="ff"
            assert merge(mr,payload|{"strategy":"fast_forward"})[0]==400
            assert merge(mr,payload)[0]==405
            project.merge_method="merge"
            project.save()
            assert owner.projects.get(project.id).merge_method=="merge"
            assert merge(mr,payload|{"strategy":"fast_forward"})[0]==405
            assert merge(mr,payload|{"merge_commit_message":" "})[0]==400
            assert merge(mr,payload|{"merge_commit_message":"x"*4097})[0]==400
            assert merge(mr,payload,"?merge_commit_message=Different")[0]==400
            assert project.branches.get("manual").commit["id"]==initial
            assert project.mergerequests.get(mr.iid).state=="opened"
            status,response=merge(mr,payload)
            assert status==200,response
            result=json.loads(response)["merge_commit_sha"]
            git("fetch","origin")
            assert git("show","-s","--format=%B",result)==message
            assert git("show","-s","--format=%P",result).split()==[initial,head]
            assert merge(mr,payload)[0]==200
            assert merge(mr,payload|{"merge_commit_message":"Another message"})[0]==409
            (checkout/"proposal").write_text("Browser change\n")
            git("add","proposal")
            git("commit","-m","Browser change")
            git("push","origin","HEAD:topic")
            head=git("rev-parse","HEAD")
            web=create("web")
            with sync_playwright() as playwright:
                browser=playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=browser.new_page(locale="en-US")
                sign_in(page,base,"owner",password(env,"owner"))
                submit_merge(page, web.web_url, head, squash=False, merge_message="From Chromium")
                browser.close()
            published=project.mergerequests.get(web.iid)
            assert published.state=="merged" and published.squash_commit_sha is None
            assert project.branches.get("web").commit["id"]==published.merge_commit_sha
            commit=project.commits.get(published.merge_commit_sha)
            assert commit.title=="From Chromium" and commit.parent_ids==[initial,head]
            git("fetch","origin","web")
            assert git("show",published.merge_commit_sha+":proposal")=="Browser change"
            same=create("caught-up")
            git("push","origin","HEAD:caught-up")
            assert merge(same,{"sha":head,"base_sha":head,"should_remove_source_branch":True})[0]==409
            assert project.mergerequests.get(same.iid).state=="opened" and project.branches.get("topic").commit["id"]==head
    print("PASS: native browser and v4 multiline custom merge messages, Git parents and content, precise retry, stale/no-op target preserves source")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-merge-message-") as temp:
        exercise(Path(temp))
