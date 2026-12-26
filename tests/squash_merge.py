"""Use real Git and the GitLab SDK to squash a divergent proposal into one target commit."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile

import gitlab
import smoke


def exercise(root,browser=False):
    live,restored=root/"live",root/"restored"
    live.mkdir()
    restored.mkdir()
    env=os.environ|{"GIT_AUTHOR_NAME":"Author","GIT_AUTHOR_EMAIL":"author@test.invalid",
                    "GIT_COMMITTER_NAME":"Author","GIT_COMMITTER_EMAIL":"author@test.invalid"}
    with smoke.cluster(live,env) as db:
        env["DATABASE_URL"]=db
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("owner","author")}
        auth={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(live,env) as base:
            gl={u:gitlab.Gitlab(base,private_token=t) for u,t in tokens.items()}
            gl["author"].auth()
            project=gl["owner"].projects.create({"name":"squash","initialize_with_readme":True,"merge_method":None})
            project.members.create({"user_id":gl["author"].user.id,"access_level":30})
            writer=gl["author"].projects.get(project.id)
            issue=project.issues.create({"title":"Finish this"})
            work=root/"checkout"
            remote=project.http_url_to_repo
            smoke.git(env,"clone",remote,work,credentials=auth["owner"])
            def git(*args,check=True):
                return smoke.git(env,*args,cwd=work,credentials=auth["owner"],check=check)
            def oid(ref):
                return git("rev-parse",ref).stdout.decode().strip()
            def commit(path,title):
                (work/path).write_text(title+"\n")
                git("add",path)
                git("commit","-m",title)
                return oid("HEAD")
            git("checkout","-b","topic")
            commit("first","Fixes #"+str(issue.iid))
            head=commit("second","Second change")
            git("push","origin","topic")
            git("checkout","main")
            target=commit("upstream","Independent change")
            git("push","origin","main")
            project.protectedbranches.get("main").delete()
            project.protectedbranches.create({"name":"main","merge_access_level":40,"push_access_level":0})
            title="Combine proposed changes"
            review=writer.mergerequests.create({"title":title,"source_branch":"topic","target_branch":"main"})
            path=f"/api/v4/projects/{project.id}/merge_requests/{review.iid}/merge"
            message="Prepare release\n\nKeep the two changes together."
            params={"squash_commit_message":message,"sha":head,"base_sha":target,"squash":True,"should_remove_source_branch":True}
            assert smoke.api(base,path,auth["author"],"PUT",params)[0]==403
            assert smoke.api(base,path,auth["owner"],"PUT",params|{"sha":target})[0]==409
            assert smoke.api(base,path+"?squash=false",auth["owner"],"PUT",params)[0]==400
            for invalid in ["   ","a"*4097,"broken\0message"]:
                assert smoke.api(base,path,auth["owner"],"PUT",params|{"squash_commit_message":invalid})[0]==400
            def accept(_):
                return smoke.api(base,path,auth["owner"],"PUT",params)
            with ThreadPoolExecutor(2) as pool:
                attempts=list(pool.map(accept,range(2)))
            assert all(code==200 for code,_ in attempts),attempts
            shas={json.loads(body)["squash_commit_sha"] for _,body in attempts}
            assert len(shas)==1
            merged_sha=shas.pop()
            mr=project.mergerequests.get(review.iid)
            assert mr.state=="merged" and mr.sha==head and mr.squash and mr.squash_on_merge
            assert mr.squash_commit_sha==mr.merge_commit_sha==merged_sha
            assert project.issues.get(issue.iid).state=="closed"
            git("fetch","--prune","origin")
            assert oid("origin/main")==merged_sha and merged_sha not in (head,target)
            assert git("show","-s","--format=%P%n%an%n%cn%n%s",merged_sha).stdout.decode().splitlines()==[target,"author","owner","Prepare release"]
            assert git("show","-s","--format=format:%B",merged_sha).stdout.decode().rstrip("\n")==message
            assert git("ls-tree","--name-only",merged_sha).stdout.decode().splitlines()==["README.md","first","second","upstream"]
            assert git("merge-base","--is-ancestor",head,merged_sha,check=False).returncode==1
            assert not git("ls-remote","origin","topic").stdout
            native="/api/projects/owner/squash/reviews"
            items=json.loads(smoke.api(base,native,auth["owner"])[1])["items"]
            request=native+"/"+items[0]["id"]
            assert json.loads(smoke.api(base,request,auth["owner"])[1])["strategy"]=="squash"
            assert json.loads(accept(0)[1])["merge_commit_sha"]==merged_sha
            assert smoke.api(base,path,auth["owner"],"PUT",{k:v for k,v in (params|{"squash":False}).items() if k!="squash_commit_message"})[0]==409
            assert smoke.api(base,path,auth["owner"],"PUT",params|{"squash_commit_message":"Different result"})[0]==409
            # A fork keeps its branch while the parent publishes one commit.
            fork=gl["author"].projects.get(writer.forks.create({"path":"fork"}).id)
            git("checkout","-b","forked","origin/main")
            fork_head=commit("fork-file","Fork change")
            smoke.git(env,"push",fork.http_url_to_repo,"HEAD:refs/heads/forked",cwd=work,credentials=auth["author"])
            cross=fork.mergerequests.create({"title":"External contribution","source_branch":"forked","target_branch":"main","target_project_id":project.id})
            project.mergerequests.get(cross.iid).merge(sha=fork_head,squash=True)
            done=project.mergerequests.get(cross.iid)
            assert done.sha==fork_head and done.squash_commit_sha==done.merge_commit_sha
            assert project.commits.get(done.squash_commit_sha).parent_ids==[merged_sha]
            assert fork.branches.get("forked").commit["id"]==fork_head
            for side in ("left","right"):
                git("checkout","-b",side,merged_sha)
                commit("collision",side)
                git("push","origin",side)
            conflict=writer.mergerequests.create({"title":"Conflict","source_branch":"left","target_branch":"right"})
            before=oid("right")
            conflict_url=f"/api/v4/projects/{project.id}/merge_requests/{conflict.iid}/merge"
            status, body = smoke.api(base, conflict_url, auth["owner"], "PUT", {
                "squash": True, "sha": oid("left"), "base_sha": before,
            })
            assert status == 405 and json.loads(body) == {"message": "405 Method Not Allowed"}, (status, body)
            assert project.branches.get("right").commit["id"]==before and project.mergerequests.get(conflict.iid).state=="opened"
            if browser:
                from playwright.sync_api import sync_playwright
                from merge_support import submit_merge
                from work_item_session import password, sign_in

                git("checkout","-b","gui","right")
                gui_head=commit("gui-change","One more change")
                git("push","origin","gui")
                gui=writer.mergerequests.create({"title":"Browser squash","source_branch":"gui","target_branch":"right"})
                with sync_playwright() as playwright:
                    chromium=playwright.chromium.launch(executable_path=os.environ["CHROMIUM"])
                    page=chromium.new_page(locale="en-US")
                    sign_in(page,base,"owner",password(env,"owner"))
                    submit_merge(page, gui.web_url, gui_head, squash=True)
                    chromium.close()
                published=project.mergerequests.get(gui.iid)
                assert published.state=="merged" and published.squash_on_merge
                assert project.branches.get("gui").commit["id"]==gui_head
                assert project.branches.get("right").commit["id"]==published.squash_commit_sha==published.merge_commit_sha
                squashed=project.commits.get(published.squash_commit_sha)
                assert squashed.title=="Browser squash" and squashed.parent_ids==[before]
        smoke.run(smoke.BINARY,"backup","--repos",live/"repos","--destination",root/"snapshot",env=env)
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(smoke.BINARY,"restore","--repos",restored/"repos","--source",root/"snapshot",env=env)
        with smoke.application(restored,env) as base:
            obj=gitlab.Gitlab(base,private_token=tokens["owner"]).projects.get(project.id)
            obj.mergerequests.get(review.iid).merge(**params)
            result=obj.mergerequests.get(review.iid)
            assert result.sha==head and result.squash_commit_sha==merged_sha and result.state=="merged"
            assert obj.commits.get(merged_sha).parent_ids==[target]
            if browser:
                replay=obj.mergerequests.get(gui.iid)
                assert replay.state=="merged" and replay.squash_commit_sha==published.squash_commit_sha
                assert obj.branches.get("right").commit["id"]==replay.merge_commit_sha==replay.squash_commit_sha
    print("PASS: two concurrent squash requests, divergent branches, guarded target, single parent, original author, source removal, resolved issue, fork squash, exact retry after restore")


if __name__=="__main__":
    args=argparse.ArgumentParser()
    args.add_argument("--browser",action="store_true")
    options=args.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-squash-merge-") as tmp:
        exercise(Path(tmp),options.browser)
