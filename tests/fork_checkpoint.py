"""Stop the server on both sides of the durable fork reservation and restore the pending copy."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import http.client
import os
from pathlib import Path
import subprocess
import tempfile
import urllib.error

import gitlab
import smoke
from fork_recovery import until


@contextmanager
def session(db,env):
    with subprocess.Popen(["psql","-XAtq",db],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as proc:
        try:
            yield proc
        finally:
            proc.stdin.close()


def hold(proc,lock):
    proc.stdin.write(f"SELECT pg_advisory_lock({lock});\n\\echo READY\n")
    proc.stdin.flush()


def held(proc):
    while proc.stdout.readline().strip()!="READY":
        assert proc.poll() is None


def exercise(root):
    env=os.environ.copy()
    live=root/"live"
    live.mkdir()
    restored=root/"restored"
    restored.mkdir()
    with smoke.cluster(live,env) as db:
        env["DATABASE_URL"]=db
        def sql(stmt):
            return smoke.run("psql","-XAtq",db,"-v","ON_ERROR_STOP=1","-c",stmt,env=env).stdout.strip()
        token=smoke.run(smoke.BINARY,"create-user","owner",env=env).stdout.decode().strip()
        auth=smoke.auth("owner",token)
        with smoke.application(live,env) as base:
            owner=gitlab.Gitlab(base,private_token=token)
            project=owner.projects.create({"name":"origin","initialize_with_readme":True})
            project.branches.create({"branch":"selected","ref":"main"})
            sha=smoke.git(env,"ls-remote",project.http_url_to_repo,"HEAD",credentials=auth).stdout
        sql("""CREATE FUNCTION hold_receipt_commit() RETURNS trigger LANGUAGE plpgsql AS $$
               BEGIN PERFORM pg_advisory_xact_lock(25486318); RETURN NEW; END $$;
               CREATE CONSTRAINT TRIGGER fork_receipt_commit AFTER INSERT ON project_forks
               DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION hold_receipt_commit()""")
        stage=live/"repos/.forge-fork-staging"
        endpoint=f"/api/v4/projects/{project.id}/fork"
        for committed in (False, True):
            with smoke.application(live,env,with_process=True) as (base,service):
                assert not list(stage.glob("prepared-*"))
                with ThreadPoolExecutor(1) as pool, ExitStack() as stack:
                    with session(db,env) as checkpoint:
                        hold(checkpoint,"25486318")
                        held(checkpoint)
                        result=pool.submit(smoke.api,base,endpoint,auth,"POST",{"path":"copy","branches":"selected"})
                        until(lambda:sql("SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND objid=25486318 AND NOT granted)")==b"t",
                              "copy did not reach durable receipt commit")
                        parked,=stage.glob("prepared-*")
                        assert (parked/"HEAD").read_text().strip()=="ref: refs/heads/selected"
                        assert sql("SELECT count(*) FROM projects WHERE path='copy'")==b"0"
                        if committed:
                            publish=stack.enter_context(session(db,env))
                            hold(publish,"734902,1")
                            until(lambda:sql("SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND classid=734902 AND objid=1 AND NOT granted)")==b"t",
                                  "next publisher gate did not queue")
                        else:
                            service.kill()
                            service.wait(timeout=5)
                            # PostgreSQL may finish an in-flight COMMIT after a client disconnects.
                            # Stop the waiting backend as well to exercise the rollback outcome.
                            assert sql("SELECT pg_terminate_backend(pid,5000) FROM pg_locks WHERE locktype='advisory' AND objid=25486318 AND NOT granted")==b"t"
                    if committed:
                        held(publish)
                        row=sql("SELECT storage_id,id,ready FROM projects WHERE path='copy'").decode().split("|")
                        assert row[2]=="f" and parked.name=="prepared-"+row[0]
                        assert not (live/"repos"/(row[0]+".git")).exists()
                        assert smoke.api(base,"/api/v4/projects/"+row[1],auth)[0]==404
                        service.kill()
                        service.wait(timeout=5)
                    try:
                        result.result()
                    except (http.client.RemoteDisconnected, ConnectionError, urllib.error.URLError):
                        pass
                    else:
                        raise AssertionError("terminated publisher returned an HTTP response")
                assert parked.is_dir()
                if not committed:assert sql("SELECT count(*) FROM project_forks")==b"0"
        sql("DROP TRIGGER fork_receipt_commit ON project_forks; DROP FUNCTION hold_receipt_commit()")
        smoke.run(smoke.BINARY,"backup","--repos",live/"repos","--destination",root/"backup",env=env)
        assert (root/"backup/repositories"/(row[0]+".git")/"HEAD").is_file()
        def resume(base):
            client=gitlab.Gitlab(base,private_token=token)
            parent=client.projects.get(project.id)
            parent.branches.delete("selected")
            assert smoke.git(env,"ls-remote",parent.http_url_to_repo,"selected",credentials=auth).stdout==b""
            assert smoke.api(base,"/api/v4/projects/"+row[1],auth)[0]==404
            fork=parent.forks.create({"path":"copy","branches":"selected"})
            assert fork.id==int(row[1]) and fork.default_branch=="selected"
            assert smoke.git(env,"ls-remote",fork.http_url_to_repo,"HEAD",credentials=auth).stdout==sha
        with smoke.application(live,env) as base:
            assert parked.is_dir()
            resume(base)
            assert not parked.exists()
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(smoke.BINARY,"restore","--source",root/"backup","--repos",restored/"repos",env=env)
        with smoke.application(restored,env) as base:
            resume(base)
    print("PASS: kill before receipt commit clears orphan, kill after receipt commit retains exact parked fork; pending backup restores and resumes even after source branch deletion")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-fork-checkpoint-") as directory:
        exercise(Path(directory))
