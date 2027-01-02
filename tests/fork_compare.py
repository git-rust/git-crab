"""Compare divergent private fork histories without copying Git objects into either project."""
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlencode

import gitlab
from playwright.sync_api import expect, sync_playwright
import smoke
from work_item_session import password, sign_in


def exercise(root):
    env=os.environ | {"GIT_AUTHOR_NAME":"User","GIT_AUTHOR_EMAIL":"user@local.invalid",
                      "GIT_COMMITTER_NAME":"User","GIT_COMMITTER_EMAIL":"user@local.invalid"}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip()
                for u in ("owner","reader","guest")}
        auth={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(root,env) as base:
            gl={u:gitlab.Gitlab(base,private_token=t) for u,t in tokens.items()}
            for client in gl.values():client.auth()
            parent=gl["owner"].projects.create({"name":"code","initialize_with_readme":True})
            parent.members.create({"user_id":gl["reader"].user.id,"access_level":20})
            source=gl["reader"].projects.get(parent.id)
            child=gl["reader"].projects.get(source.forks.create({}).id)
            child.members.create({"user_id":gl["guest"].user.id,"access_level":20})
            sibling=gl["reader"].projects.get(source.forks.create({"path":"sibling"}).id)
            grandchild=gl["reader"].projects.get(child.forks.create({"path":"grandchild"}).id)
            isolated=gl["reader"].projects.create({"name":"unrelated","initialize_with_readme":True})
            def compare(to, from_project, start, end, user="reader", straight=False):
                query=urlencode({"from":start,"to":end,"from_project_id":from_project.id,
                                  "straight":str(straight),"unidiff":"true"})
                return smoke.api(base,f"/api/v4/projects/{to.id}/repository/compare?"+query,auth[user])
            def compare_body(*args,**kwargs):
                code,body=compare(*args,**kwargs)
                assert code==200,(code,body[:300])
                return json.loads(body)
            assert compare_body(child,parent,"main","main")["compare_same_ref"]
            def advance(project, actor, filename):
                work=root/filename
                smoke.git(env,"clone",project.http_url_to_repo,work,credentials=auth[actor])
                (work/filename).write_text(filename+"\n")
                smoke.git(env,"add",filename,cwd=work)
                smoke.git(env,"commit","-m",filename,cwd=work)
                smoke.git(env,"push","origin","HEAD",cwd=work,credentials=auth[actor])
                return smoke.git(env,"rev-parse","HEAD",cwd=work).stdout.decode().strip()
            upstream=advance(parent,"owner","upstream")
            downstream=advance(child,"reader","downstream")
            for direct in (True,False):
                result=compare_body(child,parent,upstream,downstream,straight=direct)
                assert [c["id"] for c in result["commits"]]==[downstream]
                assert {f["new_path"] for f in result["diffs"]}==({"upstream","downstream"} if direct else {"downstream"})
                assert "from_project_id="+str(parent.id) in result["web_url"]
            assert compare(child,parent,downstream,downstream)[0]==404
            assert compare(child,parent,upstream,upstream)[0]==404
            assert compare(child,isolated,"main","main")[0]==400
            assert compare(child,parent,"main","main","guest")[0]==400
            assert compare(child,parent,"main","main","owner")[0]==404
            # Same network via a common ancestor, including intermediate private projects.
            assert compare_body(sibling,child,"main","main",straight=True)["diffs"][0]["deleted_file"]
            assert compare_body(grandchild,parent,"main","main",straight=True)["diffs"][0]["deleted_file"]
            inspected=gl["reader"].projects.get(child.id).repository_compare("main","main",from_project_id=parent.id)
            assert inspected["commits"][0]["id"]==downstream
            with sync_playwright() as driver:
                browser=driver.chromium.launch(executable_path=env.get("CHROMIUM","chromium"))
                page=browser.new_page()
                sign_in(page,base,"reader",password(env,"reader"))
                page.goto(parent.web_url+"/-/forks")
                page.locator('a[href="/reader/code"] .project-name').click()
                page.wait_for_url(child.web_url)
                page.goto(child.web_url+"/-/compare?from=main&to=main")
                target=page.get_by_test_id("targetRevisionCard")
                target.get_by_role("button",name="reader / code").click()
                page.get_by_role("option",name="owner / code",exact=True).click()
                expect(target.locator("[name=from_project_id]")).to_have_value(str(parent.id))
                page.get_by_test_id("compare-button").click()
                expect(page.get_by_test_id("rd-diff-file")).to_have_count(1)
                expect(target.locator("[name=from_project_id]")).to_have_value(str(parent.id))
                page.goto(result["web_url"])
                expect(target.locator("[name=from_project_id]")).to_have_value(str(parent.id))
                expect(page.get_by_test_id("rd-diff-file")).to_have_count(1)
                page.goto(child.web_url+"/edit")
                page.get_by_role("button",name="Expand Advanced").click()
                page.get_by_role("button",name="Remove fork relationship",exact=True).click()
                expect(page.get_by_test_id("confirm-danger-modal-button")).to_be_disabled()
                page.get_by_test_id("confirm-danger-field").fill(child.path)
                with page.expect_navigation():
                    page.get_by_test_id("confirm-danger-modal-button").click()
                page.goto(child.web_url+"/-/forks")
                page.locator(".gl-empty-state").wait_for()
                browser.close()
            # Neither the other side's SHA nor cross-project alternates are installed in live storage.
            for owner,name,foreign in [("owner","code",downstream),("reader","code",upstream)]:
                repo=root/"repos"/(smoke.run("psql","-XAtq",db,"-c",f"SELECT storage_id FROM projects WHERE owner='{owner}' AND path='{name}'",env=env).stdout.decode().strip()+".git")
                assert not (repo/"objects/info/alternates").exists()
                assert smoke.git(env,"--git-dir",repo,"cat-file","-e",foreign,check=False).returncode
            assert compare(child,parent,"main","main")[0]==400
            assert compare(grandchild,sibling,"main","main")[0]==400
            assert compare_body(sibling,parent,"main","main",straight=True)["diffs"]
            old_head=smoke.git(env,"ls-remote",child.http_url_to_repo,"HEAD",credentials=auth["reader"]).stdout
            child.create_fork_relation(parent.id)
            assert gl["reader"].projects.get(child.id).forked_from_project["id"]==parent.id
            assert smoke.git(env,"ls-remote",child.http_url_to_repo,"HEAD",credentials=auth["reader"]).stdout==old_head
            def link(a,b,user):
                return smoke.api(base,f"/api/v4/projects/{a.id}/fork/{b.id}",auth[user],"POST",{})[0]
            assert link(child,parent,"reader")==409
            assert link(child,child,"reader")==400
            assert link(grandchild,child,"guest")==404
            assert link(child,grandchild,"guest")==404
            grandchild.create_fork_relation(child.id)
            unrelated=gl["reader"].projects.create({"name":"standalone"})
            unrelated.members.create({"user_id":gl["guest"].user.id,"access_level":20})
            assert link(unrelated,child,"guest")==403
            grandchild.delete_fork_relation()
            unrelated.create_fork_relation(grandchild.id)
            assert link(grandchild,unrelated,"reader")==400
            assert compare_body(child,parent,upstream,downstream)["commits"][0]["id"]==downstream
            child.branches.create({"branch":"for-review","ref":"main"})
            request={"source_branch":"for-review","target_branch":"main","title":"Explicit destination"}
            assert smoke.api(base,f"/api/v4/projects/{child.id}/merge_requests",auth["reader"],"POST",
                             dict(request,target_project_id=isolated.id))[0]==400
            assert not child.mergerequests.list() and not parent.mergerequests.list()
            local_mr=child.mergerequests.create(dict(request,target_project_id=child.id))
            assert local_mr.target_project_id==child.id
            parent.members.delete(gl["reader"].user.id)
            assert compare(sibling,parent,"main","main")[0]==400
    print("PASS: fork-network compare across parent, siblings and descendants; independent ref resolution, direct and merge-base diffs, browser links, unlink and membership visibility")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-fork-compare-") as temporary:
        exercise(Path(temporary))
