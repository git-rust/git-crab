"""Interrupt a whole fork MR import and recover its exact Git and LFS snapshots."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile

import gitlab
import smoke
from fork_recovery import until


def exercise(root):
    live,restored=root/"live",root/"restored"
    live.mkdir()
    restored.mkdir()
    repos=live/"repos"
    stage=repos/".forge-fork-staging"
    marker,release=root/"started",root/"release"
    mode=root/"mode"
    shim=root/"bin"
    shim.mkdir()
    quote=lambda path:shlex.quote(str(path))
    (shim/"git").write_text(f"""#!/bin/sh
case "$*" in
  *"/forge-preview-"*"/review-"*" fetch "*) kind=preview ;;
  *" fetch "*":refs/forge/proposals/"*) kind=publish ;;
  *) kind=other ;;
esac
if [ "$kind" = "$(cat {quote(mode)})" ]; then
  touch {quote(marker)}
  for n in $(seq 1 1200); do [ -f {quote(release)} ] && break; sleep .025; done
fi
exec {quote(shutil.which("git"))} "$@"
""")
    (shim/"git").chmod(0o700)
    env=os.environ|{"GIT_CONFIG_GLOBAL":str(root/"gitconfig"),"GIT_AUTHOR_NAME":"Test Author","GIT_COMMITTER_NAME":"Test Author",
                    "GIT_AUTHOR_EMAIL":"author@local.invalid","GIT_COMMITTER_EMAIL":"author@local.invalid"}
    smoke.git(env,"lfs","install","--skip-repo")
    users,mapping,records=(root/name for name in ("users.tsv","map.tsv","reviews.ndjson"))
    users.write_text("66\tauthor\n")
    mapping.write_text("91\tlead/target\n72\tauthor/source\n")
    def command(storage,*options):
        return [smoke.BINARY,"import-merge-requests","--owner","lead","--name","target","--source-project","91",
                "--projects",mapping,"--actor","lead","--users",users,"--repos",storage,"--source",records,*options]
    def start(gate,*options):
        mode.write_text(gate)
        marker.unlink(missing_ok=True)
        release.unlink(missing_ok=True)
        proc=subprocess.Popen(command(repos,*options),env=env|{"PATH":str(shim)+":"+env["PATH"]},
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            until(lambda:marker.exists() or proc.poll() is not None,"CLI reaching "+gate)
            assert marker.exists(),proc.communicate()
            return proc
        except BaseException:
            if proc.poll() is None:os.killpg(proc.pid,signal.SIGKILL)
            proc.wait()
            raise
    def root_owned():
        fd=os.open(repos,os.O_RDONLY)
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return True
            return False
        finally:
            os.close(fd)
    with smoke.cluster(live,env) as db:
        env["DATABASE_URL"]=db
        def sql(stmt):
            return smoke.run("psql","-XAtq",db,"-c",stmt,env=env).stdout.decode().strip()
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("lead","author")}
        auth=smoke.auth("author",tokens["author"])
        with smoke.application(live,env) as base:
            lead,author=(gitlab.Gitlab(base,private_token=tokens[u]) for u in ("lead","author"))
            lead.auth();author.auth()
            target=lead.projects.create({"name":"target","initialize_with_readme":True})
            target.members.create({"user_id":author.user.id,"access_level":20})
            target.branches.create({"branch":"stable","ref":"main"})
            fork=author.projects.get(author.projects.get(target.id).forks.create({"path":"source"}).id)
            fork.members.create({"user_id":lead.user.id,"access_level":20})
            checkout=root/"client"
            smoke.git(env,"clone",fork.http_url_to_repo,checkout,credentials=auth)
            def git(*args):
                return smoke.git(env,*args,cwd=checkout,credentials=auth).stdout.decode().strip()
            old=git("rev-parse","HEAD")
            git("switch","-c","topic");git("lfs","track","*.bin")
            content=b"exact fork bytes\0"*1700
            (checkout/"asset.bin").write_bytes(content)
            git("add",".");git("commit","-m","Keep proposed file");git("push","origin","topic")
            head=git("rev-parse","HEAD")
            data={"title":"Durable cross-project import","source_branch":"topic","author_id":66,"state":"opened","source_project_id":72,
                  "target_project_id":91,"source_branch_sha":head,"target_branch_sha":old,"created_at":"2024-01-02T00:00:00Z","updated_at":"2024-01-02T00:00:00Z"}
            records.write_text("".join(json.dumps(data|{"id":i+100,"iid":i,"target_branch":branch})+"\n" for i,branch in [(3,"main"),(5,"stable")]))
        dry=start("preview","--dry-run")
        log=live/"startup.log"
        try:
            with smoke.process([smoke.BINARY,"serve","--listen","127.0.0.1:0","--ssh-listen","127.0.0.1:0","--repos",repos],env,log) as server:
                until(lambda:root_owned() or server.poll() is not None,"server takes storage lock")
                assert server.poll() is None
                assert not list(stage.glob("review-*"))
                release.touch()
                out,err=dry.communicate(timeout=45)
                assert dry.returncode==0 and b"dry run: 2 merge requests" in out,(out,err)
                smoke.wait_for(lambda:"Listening on" in log.read_text(),server,log)
                base="http://127.0.0.1:"+re.search(r"^Listening on 127\.0\.0\.1:(\d+)",log.read_text(),re.M).group(1)
                # The live service is running, so normal authenticated Git can delete the branch after a crash.
                fork_url=gitlab.Gitlab(base,private_token=tokens["author"]).projects.get(fork.id).http_url_to_repo
                git("remote","set-url","origin",fork_url)
                assert sql("SELECT count(*) FROM reviews")=="0"
                cli=start("publish")
                try:
                    assert sql("SELECT count(*) FROM review_sources WHERE initial_sha IS NOT NULL")=="2"
                    assert len(list(stage.glob("pending-review-*")))==2
                finally:
                    os.killpg(cli.pid,signal.SIGKILL)
                    cli.wait()
                git("push","origin",":topic")
        finally:
            release.touch()
            if dry.poll() is None:os.killpg(dry.pid,signal.SIGKILL)
            dry.wait()
        smoke.run(smoke.BINARY,"backup","--repos",repos,"--destination",root/"backup",env=env)
        manifest=json.loads((root/"backup/manifest.json").read_text())
        assert manifest["version"]==2 and len(manifest["pending_reviews"])==2
        retry=smoke.run(*command(repos),env=env)
        assert b"2 previously imported" in retry.stdout and not list(stage.glob("pending-review-*"))
        def verify(base,storage):
            p=gitlab.Gitlab(base,private_token=tokens["lead"]).projects.get(target.id)
            assert {r.iid for r in p.mergerequests.list()}=={3,5}
            for iid in (3,5):
                mr=p.mergerequests.get(iid)
                assert mr.sha==head and mr.source_project_id==fork.id
                asset=next(f for f in mr.changes()["changes"] if f["new_path"]=="asset.bin")
                assert hashlib.sha256(content).hexdigest() in asset["diff"]
            oid=hashlib.sha256(content).hexdigest()
            bare=storage/sql(f"SELECT storage_id||'.git' FROM projects WHERE id={target.id}")
            assert (bare/"forge-lfs"/oid[:2]/oid[2:]).read_bytes()==content
        with smoke.application(live,env) as base:
            verify(base,repos)
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(smoke.BINARY,"restore","--source",root/"backup","--repos",restored/"repos",env=env)
        with smoke.application(restored,env) as base:
            verify(base,restored/"repos")
        assert not list((restored/"repos/.forge-fork-staging").glob("pending-review-*"))
    print("PASS: CLI staging and startup exclusion, dry run and two durable requests, SIGKILL after SQL commit, removed Git branch, exact LFS content, retry and pending backup recovery")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-fork-import-recovery-") as tmp:
        exercise(Path(tmp))
