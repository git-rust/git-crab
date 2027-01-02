"""Read historical GitLab reviews after branch deletion, collection and backup."""
import json
import os
from pathlib import Path
import tempfile
import uuid
import gitlab
import smoke

def exercise(root,env):
    env=env|{"GIT_AUTHOR_NAME":"History","GIT_AUTHOR_EMAIL":"history@example.invalid","GIT_COMMITTER_NAME":"History","GIT_COMMITTER_EMAIL":"history@example.invalid"}
    src=root/"source";src.mkdir()
    after=root/"restored";after.mkdir()
    users=root/"users.tsv";users.write_text("4\talice\n")
    relations=root/"reviews.ndjson"
    with smoke.cluster(src,env) as db:
        env=env|{"DATABASE_URL":db}
        token=smoke.run(smoke.BINARY,"create-user","alice",env=env).stdout.decode().strip()
        outsider=smoke.run(smoke.BINARY,"create-user","bob",env=env).stdout.decode().strip()
        cred=smoke.auth("alice",token)
        with smoke.application(src,env) as base:
            gl=gitlab.Gitlab(base,private_token=token)
            pr=gl.projects.create({"name":"archive","initialize_with_readme":True})
            work=root/"work";smoke.git(env,"clone",pr.http_url_to_repo,work,credentials=cred)
            def git(*args):return smoke.git(env,*args,cwd=work,credentials=cred).stdout.decode().strip()
            old=git("rev-parse","HEAD");git("checkout","-b","old-feature")
            (work/"file").write_text("historic content\n");git("add","file");git("commit","-m","Closes #1")
            head=git("rev-parse","HEAD");git("push","origin","old-feature")
            git("checkout","main");git("merge","--no-ff","old-feature","-m","Old merge");result=git("rev-parse","HEAD")
            git("push","origin","main");git("push","origin","--delete","old-feature")
            # The earlier default-branch push must not close an issue created afterward.
            assert pr.issues.create({"title":"Keep open"}).iid==1
            patch=smoke.git(env,"diff",old+"..."+head,cwd=work).stdout
            raw_patch=smoke.git(env,"diff","--full-index",old+"..."+head,cwd=work).stdout
            t="2023-01-02T01:02:03Z"
            standard={"id":50,"iid":6,"title":"Closes #1","author_id":4,"created_at":t,"updated_at":t,
                      "source_project_id":3,"target_project_id":3,"source_branch":"old-feature","target_branch":"main",
                      "merge_request_diff":{"base_commit_sha":old,"start_commit_sha":old,"head_commit_sha":head}}
            merged=standard|{"state":"merged","merge_commit_sha":result,"metrics":{"merged_at":t},"squash":True}
            closed=standard|{"id":51,"iid":8,"state":"closed","metrics":{"latest_closed_at":t}}
            missing=standard|{"id":52,"iid":12,"state":"closed","merge_request_diff":{"base_commit_sha":old,"start_commit_sha":old,"head_commit_sha":"1"*40}}
            relations.write_text("".join(json.dumps(r)+"\n" for r in [merged,closed,missing]))
            def load(repos,check=True):return smoke.run(smoke.BINARY,"import-merge-requests","--owner","alice","--name","archive","--source-project","3",
                       "--users",users,"--source",relations,"--repos",repos,env=env,check=check)
            before=git("ls-remote","--refs","origin")
            assert pr.issues.get(1).state=="opened"
            report=load(src/"repos").stdout;assert b"3 merge requests imported" in report and b"1 historical requests with unavailable" in report,report
            assert before==git("ls-remote","--refs","origin")
            def verify(base,pr):
                one=pr.mergerequests.get(6);two=pr.mergerequests.get(8)
                assert one.state=="merged" and one.merge_commit_sha==result and one.merged_at.startswith("2023-01-02") and one.sha==head
                assert two.state=="closed" and two.closed_at.startswith("2023-01-02") and two.merge_commit_sha is None
                assert one.imported_from=="gitlab" and one.diff_refs["base_sha"]==old
                assert {r.iid for r in pr.mergerequests.list(state="closed")}=={8,12}
                assert [r.iid for r in pr.mergerequests.list(state="merged")]==[6]
                for iid in [6,8]:
                    ref=f"/api/v4/projects/{pr.id}/merge_requests/{iid}"
                    assert smoke.api(base,ref+"/raw_diffs",cred)==(200,raw_patch)
                    diffs=json.loads(smoke.api(base,ref+"/diffs",cred)[1])
                    assert diffs[0]["new_path"]=="file"
                    changes=pr.mergerequests.get(iid).changes()
                    assert changes["changes"]==diffs and not changes["overflow"] and changes["sha"]==head
                    assert [c.id for c in pr.mergerequests.get(iid).commits()]==[head]
                basepath=f"/api/v4/projects/{pr.id}/merge_requests/"
                for suffix in ["raw_diffs","diffs","commits","changes"]:
                    assert smoke.api(base,basepath+"12/"+suffix,cred)[0]==409
                for iid in [6,8,12]:
                    assert smoke.api(base,basepath+str(iid),cred,"PUT",{"state_event":"reopen"})[0]==409
                    assert smoke.api(base,basepath+str(iid),cred,"PUT",{"title":"Rewrite history"})[0]==409
                    assert smoke.api(base,basepath+str(iid)+"/merge",cred,"PUT",{})[0]==409
                assert pr.issues.get(1).state=="opened"
                assert smoke.api(base,basepath+"6/raw_diffs",smoke.auth("bob",outsider))[0]==404
                native="/api/projects/alice/archive/reviews"
                entries=json.loads(smoke.api(base,native,cred)[1])["items"]
                uuid6=next(r["id"] for r in entries if r["iid"]==6)
                assert json.loads(smoke.api(base,native+"/"+uuid6,cred)[1])["patch"].encode()==patch
                assert json.loads(smoke.api(base,native+"/"+uuid6+"/mergeability",cred)[1])["status"]=="merged"
                assert smoke.api(base,native+"/"+uuid6+"/merge",cred,"POST",{"base":old,"head":head})[0]==409
            verify(base,pr)
            pr.protectedbranches.get("main").delete()
            git("push","origin","+"+old+":refs/heads/main",old+":refs/heads/old-feature")
            uuidval=smoke.run("psql","-XAtq",db,"-c","SELECT storage_id FROM projects WHERE owner='alice' AND path='archive'",env=env).stdout.decode().strip()
            uuid.UUID(uuidval)
            bare=src/"repos"/(uuidval+".git")
            smoke.git(env,"--git-dir",bare,"reflog","expire","--expire=now","--all")
            smoke.git(env,"--git-dir",bare,"gc","--prune=now")
            assert smoke.git(env,"--git-dir",bare,"cat-file","-e",head,check=False).returncode
            verify(base,pr)
            assert b"3 previously imported" in load(src/"repos").stdout
            relations.write_text(json.dumps(merged|{"merge_commit_sha":old}))
            assert b"changed since import" in load(src/"repos",False).stderr
            git("fsck","--full")
        smoke.run(smoke.BINARY,"backup","--repos",src/"repos","--destination",root/"backup",env=env)
    with smoke.cluster(after,env) as db:
        env=env|{"DATABASE_URL":db}
        smoke.run(smoke.BINARY,"restore","--source",root/"backup","--repos",after/"repos",env=env)
        with smoke.application(after,env) as base:
            pr=gitlab.Gitlab(base,private_token=token).projects.get("alice/archive")
            verify(base,pr)
    print("PASS: historical closed and merged records, native/v4 state and ACL, verified diff and commits after source deletion, Git GC, immutable results, missing history, no issue closure and recovery from backup")

if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-historical-") as d:exercise(Path(d),os.environ.copy())
