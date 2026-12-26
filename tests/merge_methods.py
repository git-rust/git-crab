"""Verify all project merge methods against actual Git parents, file trees and races."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile
from urllib.parse import urlsplit

import gitlab
from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in


def exercise(root):
    bindir=root/"wrappers"
    bindir.mkdir()
    armed,waiting,resume=(root/name for name in ("armed","waiting","resume"))
    git_exe=shlex.quote(shutil.which("git"))
    q=lambda p:shlex.quote(str(p))
    wrapper=bindir/"git"
    wrapper.write_text(f"""#!/bin/sh
if [ "$3" = merge-tree ] && [ "$4" = --write-tree ] && [ -f {q(armed)} ] &&
   [ "$(cat {q(armed)})" = "$8 $9" ] && mv {q(armed)} {q(waiting)} 2>/dev/null; then
    for i in $(seq 1 450); do [ -f {q(resume)} ] && break; sleep .025; done
    [ -f {q(resume)} ] || exit 1
fi
exec {git_exe} "$@"
""")
    wrapper.chmod(0o700)
    env=os.environ|{"PATH":str(bindir)+":"+os.environ["PATH"],"GIT_AUTHOR_NAME":"A","GIT_COMMITTER_NAME":"A",
                    "GIT_AUTHOR_EMAIL":"a@test.invalid","GIT_COMMITTER_EMAIL":"a@test.invalid"}
    with smoke.cluster(root,env) as dsn:
        env["DATABASE_URL"]=dsn
        tokens={name:smoke.run(smoke.BINARY,"create-user",name,env=env).stdout.decode().strip() for name in ("owner","author")}
        auth={name:smoke.auth(name,t) for name,t in tokens.items()}
        with smoke.application(root,env,with_process=True) as (base,service):
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            writer=gitlab.Gitlab(base,private_token=tokens["author"])
            writer.auth()
            project=owner.projects.create({"name":"methods","merge_method":"merge","initialize_with_readme":True})
            assert project.merge_method=="merge" and owner.projects.list()[0].merge_method=="merge"
            project.members.create({"user_id":writer.user.id,"access_level":30})
            author=writer.projects.get(project.id)
            purl=f"/api/v4/projects/{project.id}"
            def policy(method):
                code,body=smoke.api(base,purl,auth["owner"],"PUT",{"merge_method":method})
                assert code==200 and json.loads(body)["merge_method"]==method,(code,body)
            assert smoke.api(base,purl,auth["author"],"PUT",{"merge_method":"ff"})[0]==403
            clone=root/"clone"
            smoke.git(env,"clone",project.http_url_to_repo,clone,credentials=auth["owner"])
            def git(*args):
                return smoke.git(env,*args,cwd=clone,credentials=auth["owner"]).stdout.decode().strip()
            def commit(file,contents):
                (clone/file).write_text(contents+"\n")
                git("add",file)
                git("commit","-m",contents)
                return git("rev-parse","HEAD")
            initial=git("rev-parse","HEAD")
            git("switch","-c","topic")
            commit("feature","one")
            head=commit("feature","two")
            git("push","origin","topic")
            git("switch","-c","divergent",initial)
            side=commit("target-only","target")
            git("push","origin","divergent")
            def review(branch,target):
                project.branches.create({"branch":branch,"ref":target})
                return author.mergerequests.create({"title":branch,"source_branch":"topic","target_branch":branch})
            def accept(mr,params=None):
                return smoke.api(base,purl+f"/merge_requests/{mr.iid}/merge",auth["owner"],"PUT",{"sha":head}|(params or {}))
            def check(mr):
                key=mr.iid
                return json.loads(smoke.api(base,f"/api/projects/owner/methods/reviews/{key}/mergeability",auth["owner"])[1])["status"]
            def parents(sha):
                return git("show","-s","--format=%P",sha).split()
            for mode in ("merge","ff","rebase_merge"):
                policy(mode)
                for divergent,original in [(False,initial),(True,side)]:
                    for squash in (False,True):
                        name=mode.replace("_","-")+("-side" if divergent else "-line")+("-squash" if squash else "-plain")
                        mr=review(name,original)
                        if divergent and mode!="merge":
                            assert check(mr)=="rebase_required"
                            assert accept(mr,{"squash":squash})[0]==409
                            assert project.branches.get(name).commit["id"]==side
                            continue
                        if not divergent:
                            assert check(mr)==("fast_forward" if mode=="ff" else "merge_commit_required")
                        opts={"squash":squash}
                        if squash:opts["squash_commit_message"]="Inner "+name
                        if mode!="ff":opts["merge_commit_message"]="Outer "+name
                        code,body=accept(mr,opts)
                        assert code==200,(mode,divergent,squash,code,body)
                        saved=project.mergerequests.get(mr.iid)
                        result,squashed=saved.merge_commit_sha,saved.squash_commit_sha
                        assert result==project.branches.get(name).commit["id"] and saved.sha==head and saved.squash==squash
                        git("fetch","origin",name)
                        assert git("show",result+":feature")=="two"
                        if divergent: assert git("show",result+":target-only")=="target"
                        if squash:
                            assert git("show","-s","--format=%s",squashed)=="Inner "+name and parents(squashed)==[initial]
                            assert git("show","-s","--format=%an",squashed)=="author"
                            assert git("ls-tree","--name-only",squashed).splitlines()==["README.md","feature"]
                        else:assert squashed is None
                        if mode=="ff":assert result==(squashed if squash else head)
                        else:
                            assert parents(result)==[original,squashed if squash else head]
                            assert git("show","-s","--format=%s",result)=="Outer "+name
                            assert git("show","-s","--format=%an",result)=="owner"
                        listed=next(r for r in project.mergerequests.list() if r.iid==mr.iid)
                        assert listed.merge_commit_sha==result and listed.sha==head and listed.squash_commit_sha==squashed
                        assert accept(mr,opts)[0]==200
                        if squash:
                            assert accept(mr,opts|{"squash_commit_message":"changed"})[0]==409
                        if mode!="ff":assert accept(mr,opts|{"merge_commit_message":"changed"})[0]==409
            policy("merge")
            stale=review("policy-race",side)
            armed.write_text(f"{side} {head}")
            with ThreadPoolExecutor(1) as pool:
                job=pool.submit(accept,stale,{"squash":True})
                try:
                    smoke.wait_for(waiting.exists,service,root/"app.log")
                    assert not job.done() and project.branches.get("policy-race").commit["id"] == side
                    policy("ff")
                    assert not job.done(), "merge returned before the policy change took effect"
                finally:resume.touch()
                assert job.result()[0]==405
            assert project.branches.get("policy-race").commit["id"]==side
            assert accept(stale,{"strategy":"merge_commit"})[0]==405
            web=review("via-browser",initial)
            with sync_playwright() as playwright:
                browser=playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=browser.new_page(locale="en-US")
                sign_in(page,base,"owner",password(env,"owner"))
                page.goto(project.web_url+"/-/settings/merge_requests")
                page.locator('label[for="project_merge_method_rebase_merge"]').click()
                with page.expect_navigation():
                    page.get_by_test_id("save-merge-request-changes-button").click()
                assert owner.projects.get(project.id).merge_method=="rebase_merge"
                expect(page.locator("#project_merge_method_rebase_merge")).to_be_checked()
                assert page.goto(web.web_url).status == 200
                widget = page.locator("#js-vue-mr-widget")
                button = widget.get_by_test_id("merge-button")
                expect(button).to_be_enabled(timeout=20000)
                remove = widget.locator("#remove-source-branch-input")
                if remove.is_checked():
                    widget.locator('label[for="remove-source-branch-input"]').click()
                expect(remove).not_to_be_checked()
                squash = widget.locator('input[name="squash"]')
                expect(squash).not_to_be_checked()
                widget.get_by_text("Squash commits", exact=True).click()
                expect(squash).to_be_checked()
                widget.get_by_text("Edit commit message", exact=True).click()
                widget.get_by_label("Squash commit message", exact=True).fill("Inner in browser")
                widget.get_by_label("Merge commit message", exact=True).fill("Outer in browser")
                action = urlsplit(web.web_url).path + "/merge"
                with page.expect_response(lambda response: response.request.method == "POST"
                                          and urlsplit(response.url).path == action) as submitted:
                    button.click()
                response = submitted.value
                assert response.status == 200 and response.json()["status"] == "success"
                payload = response.request.post_data_json
                assert payload["sha"] == head and payload["squash"] is True
                assert payload["should_remove_source_branch"] is False
                assert payload["squash_commit_message"] == "Inner in browser"
                assert payload["commit_message"] == "Outer in browser"
                assert page.reload().status == 200
                expect(page.get_by_test_id("merged-status-content")).to_be_visible(timeout=20000)
                browser.close()
            published=project.mergerequests.get(web.iid)
            assert published.state == "merged" and project.branches.get("topic").commit["id"] == head
            assert project.branches.get("via-browser").commit["id"] == published.merge_commit_sha
            git("fetch","origin","via-browser")
            assert parents(published.merge_commit_sha) == [initial, published.squash_commit_sha]
            assert parents(published.squash_commit_sha) == [initial]
            assert project.commits.get(published.merge_commit_sha).title=="Outer in browser"
            assert project.commits.get(published.squash_commit_sha).title=="Inner in browser"
            plain=review("implicit",initial)
            assert accept(plain)[0]==200
            policy("ff")
            assert accept(plain)[0]==200 and accept(plain,{"squash":False})[0]==200
            assert accept(plain,{"strategy":"fast_forward"})[0]==409
            policy("merge")
            fork=writer.projects.get(author.forks.create({"path":"copy"}).id)
            project.branches.create({"branch":"gate","ref":side})
            project.protectedbranches.create({"name":"gate","push_access_level":0,"merge_access_level":40})
            cross=fork.mergerequests.create({"target_project_id":project.id,"title":"Protected fork proposal",
                                              "source_branch":"topic","target_branch":"gate"})
            endpoint=purl+f"/merge_requests/{cross.iid}/merge"
            args={"squash":True,"sha":head,"merge_commit_message":"From fork"}
            assert smoke.api(base,endpoint,auth["author"],"PUT",args)[0]==403
            assert project.branches.get("gate").commit["id"]==side
            assert accept(cross,args)[0]==200
            shipped=project.mergerequests.get(cross.iid)
            git("fetch","origin","gate")
            assert parents(shipped.merge_commit_sha)==[side,shipped.squash_commit_sha]
            assert fork.branches.get("topic").commit["id"]==head
    print("PASS: 3 GitLab methods across linear/divergent graphs with/without squash, independent SHA, authors and messages, fork-safe rules, retry across policy changes, publication race and Chromium")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-methods-") as directory:
        exercise(Path(directory))
