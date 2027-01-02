"""Check durable publication of the first proposed SHA and backup of the pending MR."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor

import gitlab
import smoke
from fork_recovery import until


def exercise(root):
    live,restore=root/"live",root/"restored"
    live.mkdir()
    restore.mkdir()
    shim=root/"bin";shim.mkdir()
    pause,started,go=(root/n for n in ("pause","copy-started","go"))
    fail=root/"fail-first-publication"
    q=lambda p:shlex.quote(str(p))
    (shim/"git").write_text(f"""#!/bin/sh
case "$*" in
  *".forge-fork-staging/review-"*" fetch "*)
    if [ -e {q(pause)} ]; then
      touch {q(started)}
      for n in $(seq 1 500); do [ -e {q(go)} ] && break; sleep .02; done
    fi ;;
  *" fetch "*":refs/forge/proposals/"*)
    if [ -e {q(fail)} ]; then exit 1; fi ;;
esac
exec {q(shutil.which("git"))} "$@"
""")
    (shim/"git").chmod(0o700)
    env=os.environ|{"PATH":str(shim)+":"+os.environ["PATH"],"GIT_CONFIG_GLOBAL":str(root/"gitconfig"),
                    "GIT_AUTHOR_NAME":"User","GIT_COMMITTER_NAME":"User","GIT_AUTHOR_EMAIL":"user@local.invalid","GIT_COMMITTER_EMAIL":"user@local.invalid"}
    smoke.git(env,"lfs","install","--skip-repo")
    with smoke.cluster(live,env) as db:
        env["DATABASE_URL"]=db
        def sql(stmt):
            return smoke.run("psql","-XAtq",db,"-c",stmt,env=env).stdout.decode().strip()
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("owner","author")}
        auth={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(live,env) as base:
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            author=gitlab.Gitlab(base,private_token=tokens["author"])
            author.auth()
            target=owner.projects.create({"name":"original","initialize_with_readme":True})
            target.members.create({"user_id":author.user.id,"access_level":20})
            fork=author.projects.get(author.projects.get(target.id).forks.create({}).id)
            route=f"/api/v4/projects/{fork.id}/merge_requests"
            data={"source_branch":"proposal","target_branch":"main","target_project_id":target.id,"title":"Keep this exact initial snapshot"}
            work=root/"client"
            smoke.git(env,"clone",fork.http_url_to_repo,work,credentials=auth["author"])
            def git(*args):
                return smoke.git(env,*args,cwd=work,credentials=auth["author"]).stdout.decode().strip()
            git("switch","-c","proposal")
            git("lfs","install","--local");git("lfs","track","*.bin")
            contents=b"Pending initial review content\0"*3200
            (work/"new.bin").write_bytes(contents)
            git("add",".");git("commit","-m","New proposal");git("push","origin","proposal")
            head=git("rev-parse","HEAD")
            def submit():
                return smoke.api(base,route,auth["author"],"POST",data)
            for action,expected in (("rotate",401),("revoke",409)):
                pause.touch()
                started.unlink(missing_ok=True);go.unlink(missing_ok=True)
                with ThreadPoolExecutor(1) as pool:
                    request=pool.submit(submit)
                    try:
                        until(started.exists,"did not start copying the source branch")
                        if action=="rotate":
                            tokens["author"]=smoke.run(smoke.BINARY,"rotate-token","author",env=env).stdout.decode().strip()
                        else:
                            target.members.delete(author.user.id)
                    finally:
                        go.touch()
                    status,body=request.result()
                    assert status==expected,(status,body)
                assert sql("SELECT count(*) FROM reviews")=="0"
                auth["author"]=smoke.auth("author",tokens["author"])
                if action=="revoke":target.members.create({"user_id":author.user.id,"access_level":20})
                pause.unlink()
            fail.touch()
            assert submit()[0]==500
            assert submit()[0]==409  # repeated POST cannot allocate a second IID
            pending,recorded,iid=sql("SELECT s.review_id,s.initial_sha,r.iid FROM review_sources s JOIN reviews r ON s.review_id=r.id").split("|")
            assert recorded==head and iid=="1"
            park=live/"repos/.forge-fork-staging"/("pending-review-"+pending)
            assert park.is_dir()
            target_id=sql(f"SELECT storage_id FROM projects WHERE id={target.id}")
            assert not smoke.git(env,"--git-dir",live/"repos"/(target_id+".git"),"for-each-ref","refs/forge/proposals").stdout
            git("push","origin",":proposal")
            # Finish the deletion while the proposal is still pending, before startup publishes it.
            fork_id=sql(f"SELECT storage_id FROM projects WHERE id={fork.id}")
            receipts=live/"repos"/(fork_id+".git")/"forge-pending-pushes"
            until(lambda: not any(p.is_file() for p in receipts.glob("*")), "deletion receipt not processed")
            assert park.is_dir() and sql("""SELECT s.initial_sha FROM review_sources s
                JOIN push_events p ON p.project_id=s.source_project_id
                WHERE p.branch='proposal' AND p.old_oid=s.initial_sha AND p.new_oid IS NULL AND NOT p.tag""")==head
        smoke.run(smoke.BINARY,"backup","--repos",live/"repos","--destination",root/"backup",env=env)
        report=json.loads(smoke.run(smoke.BINARY,"verify-backup","--source",root/"backup","--git-fsck",env=env).stdout)
        assert report["version"]==2 and report["pending_reviews"]==1 and report["git_fsck"]
        manifest=json.loads((root/"backup/manifest.json").read_text())
        assert manifest["version"]==2 and [e["id"] for e in manifest["pending_reviews"]]==[pending]
        fail.unlink()
        def check(base):
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            mr=owner.projects.get(target.id).mergerequests.get(1)
            assert mr.sha==head
            assert mr.source_project_id==fork.id
            assert mr.state=="opened"
            path=f"/api/v4/projects/{target.id}/merge_requests/1"
            diffs=json.loads(smoke.api(base,path+"/diffs?unidiff=true",auth["owner"])[1])
            assert any(hashlib.sha256(contents).hexdigest() in item["diff"] for item in diffs)
            assert smoke.api(base,path+"/merge",auth["owner"],"PUT",{"sha":head})[0]==409
        with smoke.application(live,env) as base:
            check(base)
            assert not park.exists() and sql("SELECT count(*) FROM review_sources WHERE initial_sha IS NOT NULL")=="0"
    with smoke.cluster(restore,env) as db:
        env["DATABASE_URL"]=db
        restore_args=[smoke.BINARY,"restore","--repos",restore/"repos","--source",root/"backup"]
        smoke.run("psql","-XAtq","-v","ON_ERROR_STOP=1",db,"-c","CREATE ROLE loader LOGIN; REVOKE CREATE ON SCHEMA public FROM PUBLIC",env=env)
        limited=env|{"DATABASE_URL":"postgresql://loader@"+db.partition("@")[2]}
        failed=smoke.run(*restore_args,env=limited,check=False)
        assert failed.returncode and b"permission denied" in failed.stderr
        published=restore/"repos/.forge-fork-staging"/("pending-review-"+pending)/"HEAD"
        original_head=published.read_bytes()
        published.write_bytes(original_head+b"changed")
        assert b"pending review" in smoke.run(*restore_args,"--resume",env=env,check=False).stderr
        published.write_bytes(original_head)
        smoke.run(*restore_args,"--resume",env=env)
        with smoke.application(restore,env) as base:
            check(base)
    print("PASS: token rotation and reader revocation before proposal publication; failed initial Git transfer retains one MR, pinned LFS snapshot survives branch deletion, restart and offline backup/restore")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-cross-recover-") as temp:
        exercise(Path(temp))
