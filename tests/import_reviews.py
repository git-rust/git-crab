"""Import live reviews only for the exact branch history in the export."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import tempfile
import subprocess
import time
import gitlab
import smoke


def exercise(root,env):
    env=env|{"GIT_AUTHOR_NAME":"A","GIT_AUTHOR_EMAIL":"a@example.invalid","GIT_COMMITTER_NAME":"A","GIT_COMMITTER_EMAIL":"a@example.invalid"}
    with smoke.cluster(root,env) as db:
        env=env|{"DATABASE_URL":db}
        token=smoke.run(smoke.BINARY,"create-user","alice",env=env).stdout.decode().strip()
        cred=smoke.auth("alice",token)
        smoke.run(smoke.BINARY,"create-user","bob",env=env)
        with smoke.application(root,env) as base:
            gl=gitlab.Gitlab(base,private_token=token)
            project=gl.projects.create({"name":"reviews","initialize_with_readme":True})
            assert smoke.api(base,"/api/projects/alice/reviews/members/bob",cred,"PUT",{"role":"writer"})[0]==204
            work=root/"clone"
            smoke.git(env,"clone",project.http_url_to_repo,work,credentials=cred)
            def git(*args):return smoke.git(env,*args,cwd=work,credentials=cred).stdout.decode().strip()
            old=git("rev-parse","HEAD")
            git("checkout","-b","topic")
            (work/"notes").write_text("new work\n")
            git("add","notes");git("commit","-m","Changes");git("push","origin","topic")
            new=git("rev-parse","HEAD")
            users=root/"users.tsv";users.write_text("1\talice\n20\tbob\n")
            source=root/"reviews.ndjson"
            time0="2024-01-01T12:00:00Z"
            info={"source_project_id":8,"target_project_id":8,"state":"opened","source_branch":"topic","source_branch_sha":new,
                  "target_branch":"main","target_branch_sha":old,"author_id":20,"created_at":time0,"updated_at":time0}
            def write(*rows):source.write_text("".join(json.dumps(r)+"\n" for r in rows))
            import_cmd=[smoke.BINARY,"import-merge-requests","--owner","alice","--name","reviews",
                        "--source-project","8","--source",source,"--users",users,"--repos",root/"repos"]
            def load(check=True):return smoke.run(*import_cmd,env=env,check=check)
            for kind,data in [("labels",{"project_id":8,"id":44,"title":"fix","color":"#fedcba"}),
                              ("milestones",{"project_id":8,"id":33,"iid":3,"title":"Ship","state":"active","created_at":time0,"updated_at":time0})]:
                file=root/(kind+".ndjson");file.write_text(json.dumps(data))
                smoke.run(smoke.BINARY,"import-"+kind,"--owner","alice","--name","reviews","--source-project","8","--source",file,env=env)
            note={"id":200,"project_id":8,"noteable_type":"MergeRequest","noteable_id":87,"system":False,"author_id":1,
                  "note":"Check this change","created_at":time0,"updated_at":time0}
            record=info|{"id":87,"iid":15,"title":"Fix regression","squash":True,"draft":True,"assignee_id":20,"milestone_id":33,
                         "label_links":[{"label_id":44,"target_type":"MergeRequest","target_id":87}],
                         "notes":[note,note|{"id":201,"type":"DiffNote"},note|{"id":202,"internal":True}]}
            skipped=[info|{"iid":n}|fields for n,fields in enumerate([{"state":"closed","source_project_id":None},{"state":"merged","source_project_id":None},{"source_project_id":7},
                     {"confidential":True},{"discussion_locked":True},{"source_project_id":None},{"approvals_before_merge":1},{"merge_when_pipeline_succeeds":True}],25)]
            write(record,info|{"title":"Wrong SHA","id":90,"iid":17,"target_branch_sha":new})
            assert b"does not match the exported SHA" in load(False).stderr and project.mergerequests.list()==[]
            write(record,*skipped)
            uuid=smoke.run("psql","-XAtq",db,"-c","SELECT storage_id FROM projects WHERE owner='alice' AND path='reviews'",env=env).stdout.decode().strip()
            fd=os.open(root/"repos"/(uuid+".git"),os.O_RDONLY)
            try:
                fcntl.flock(fd,fcntl.LOCK_SH)
                assert b"repository is busy" in load(False).stderr
            finally:os.close(fd)
            # Stop the real importer after checking both Git branches and inserting its
            # uncommitted receipt. A real receive-pack must wait for the directory lock.
            paused=info|{"id":77,"iid":8,"title":"Interrupted import"}
            write(paused)
            def sql(query):
                return smoke.run("psql","-XAtq",db,"-c",query,env=env).stdout.decode().strip()
            sql("""CREATE FUNCTION wait_for_import() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN IF NEW.source_review=77 THEN PERFORM pg_advisory_xact_lock(7251309);
                END IF; RETURN NEW; END; $$;
                CREATE TRIGGER wait_for_import AFTER INSERT ON gitlab_review_imports
                FOR EACH ROW EXECUTE FUNCTION wait_for_import();""")
            incoming=git("commit-tree",git("rev-parse","HEAD^{tree}"),"-p",new,"-m","Concurrent client")
            inode=(root/"repos"/(uuid+".git")).stat().st_ino
            with subprocess.Popen(["psql","-XAtq",db],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as gate:
                gate.stdin.write("SELECT pg_advisory_lock(7251309);\n\\echo READY\n");gate.stdin.flush()
                while gate.stdout.readline().strip()!="READY":assert gate.poll() is None
                child=subprocess.Popen(import_cmd,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                try:
                    for _ in range(200):
                        if sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=7251309 AND NOT granted")=="1":break
                        time.sleep(.02)
                    else:raise AssertionError("import did not reach the receipt")
                    with ThreadPoolExecutor(1) as pool:
                        push=pool.submit(git,"push","origin",incoming+":refs/heads/topic")
                        try:
                            for _ in range(200):
                                locks=Path("/proc/locks").read_text().splitlines()
                                if any("->" in l and "FLOCK" in l and f":{inode} " in l for l in locks):break
                                time.sleep(.02)
                            else:raise AssertionError("client did not wait for the repository lock")
                            assert not push.done() and project.mergerequests.list()==[]
                            assert project.branches.get("topic").commit["id"]==new
                        finally:
                            child.kill();child.wait(timeout=5)
                        push.result(timeout=10)
                finally:
                    if child.poll() is None:child.kill();child.wait()
                    gate.stdin.close()
            assert project.mergerequests.list()==[] and project.branches.get("topic").commit["id"]==incoming
            assert b"does not match the exported SHA" in load(False).stderr
            git("push","origin","+"+new+":refs/heads/topic")
            write(record,*skipped)
            with ThreadPoolExecutor(2) as pool:
                logs=list(pool.map(lambda _:load().stdout,range(2)))
            assert any(b"1 merge requests imported" in r and b"8 unsupported requests, 2 notes" in r for r in logs)
            assert any(b"0 merge requests imported, 1 previously imported" in r for r in logs)
            mr=project.mergerequests.get(15)
            assert mr.squash and mr.squash_on_merge
            assert mr.draft and mr.title=="Draft: Fix regression" and mr.author["username"]=="bob"
            assert mr.assignee["username"]=="bob" and mr.labels==["fix"] and mr.milestone["iid"]==3
            assert [n.body for n in mr.notes.list()]==["Check this change"]
            assert smoke.api(base,f"/api/v4/projects/{project.id}/merge_requests/15/merge",cred,"PUT",{"sha":new})[0]==405
            mr.notes.list()[0].delete();mr.title="Ready";mr.save()
            new_request=project.mergerequests.create({"title":"Local","source_branch":"topic","target_branch":"main"})
            assert new_request.iid==33
            write(record|{"squash":False})
            assert b"changed since import" in load(False).stderr
            mr.squash=False;mr.save()
            write(record|{"title":"changed upstream"})
            assert b"changed since import" in load(False).stderr
            write(record,*skipped)
            git("commit","--allow-empty","-m","Subsequent work");git("push","origin","topic")
            assert b"0 merge requests imported" in load().stdout
            assert not project.mergerequests.get(15).squash and project.mergerequests.get(15).title=="Ready" and project.mergerequests.get(15).notes.list()==[]
            assert smoke.api(base,f"/api/v4/projects/{project.id}/merge_requests/15/merge",cred,"PUT",{"sha":new})[0]==409
            git("fsck","--full")
        smoke.run(smoke.BINARY,"backup","--repos",root/"repos","--destination",root/"backup",env=env)
    restored=root/"restore";restored.mkdir()
    with smoke.cluster(restored,env) as new_db:
        env=env|{"DATABASE_URL":new_db}
        smoke.run(smoke.BINARY,"restore","--source",root/"backup","--repos",restored/"repos",env=env)
        with smoke.application(restored,env) as base:
            project=gitlab.Gitlab(base,private_token=token).projects.get("alice/reviews")
            mr=project.mergerequests.get(15)
            assert mr.title=="Ready" and mr.labels==["fix"] and mr.milestone["iid"]==3 and mr.notes.list()==[]
            retry=smoke.run(smoke.BINARY,"import-merge-requests","--owner","alice","--name","reviews","--source-project","8",
                            "--source",source,"--users",users,"--repos",restored/"repos",env=env)
            assert b"0 merge requests imported, 1 previously imported" in retry.stdout
    print("PASS: verified branch tips, transaction rollback, receive-pack waits through SIGKILL, simultaneous retries, mapped authors and metadata, hidden notes, restricted requests, reserved IDs, draft and stale SHA enforcement")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-import-reviews-") as tmp:
        exercise(Path(tmp),os.environ.copy())
