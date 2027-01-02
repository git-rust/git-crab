"""Interrupt publication of a private fork and change permissions during an ordinary copy."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.error

import gitlab
import smoke


def until(predicate, message):
    for _ in range(200):
        if predicate():
            return
        time.sleep(.025)
    raise AssertionError(message)


def exercise(root):
    gate = root/"pause-copy"
    reached = root/"copy-started"
    commands = root/"bin"
    commands.mkdir()
    wrapper = commands/"git"
    wrapper.write_text(
        '#!/bin/sh\ncase "$*" in *".forge-fork-staging/"*" fetch "*)\n'
        f'  if [ -e {shlex.quote(str(gate))} ]; then touch {shlex.quote(str(reached))}; '
        f'while [ -e {shlex.quote(str(gate))} ]; do sleep .02; done; fi;;\nesac\n'
        f'exec {shlex.quote(shutil.which("git"))} "$@"\n')
    wrapper.chmod(0o700)
    env = os.environ | {"PATH":str(commands)+":"+os.environ["PATH"]}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        def sql(query):
            return smoke.run("psql","-XAtq",db,"-v","ON_ERROR_STOP=1","-c",query,env=env).stdout.strip()
        tokens = {u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip()
                  for u in ("owner","reader")}
        auth = {u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(root,env,with_process=True) as (base,service):
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            reader=gitlab.Gitlab(base,private_token=tokens["reader"])
            reader.auth()
            p=owner.projects.create({"name":"origin","initialize_with_readme":True})
            p.members.create({"user_id":reader.user.id,"access_level":20})
            group=owner.groups.create({"name":"Team","path":"team","project_creation_level":"developer"})
            group.members.create({"user_id":reader.user.id,"access_level":30})
            parent=f"/api/v4/projects/{p.id}/fork"
            def create(data):
                return smoke.api(base,parent,auth["reader"],"POST",data)
            original=smoke.git(env,"ls-remote",p.http_url_to_repo,"HEAD",credentials=auth["owner"]).stdout
            for mode, expected in [("source",404),("namespace",403),("token",401)]:
                reached.unlink(missing_ok=True)
                gate.touch()
                with ThreadPoolExecutor(1) as pool:
                    copying=pool.submit(create,{"path":"during-"+mode,"namespace_path":"team"})
                    try:
                        until(reached.exists,"fork did not reach isolated Git copy")
                        if mode=="source":
                            p.members.delete(reader.user.id)
                        elif mode=="namespace":
                            group.project_creation_level="maintainer"
                            group.save()
                        else:
                            tokens["reader"]=smoke.run(smoke.BINARY,"rotate-token","reader",env=env).stdout.decode().strip()
                    finally:
                        gate.unlink()
                    status,_=copying.result()
                    assert status==expected,(mode,status)
                assert sql("SELECT count(*) FROM projects WHERE path LIKE 'during-%'")==b"0"
                if mode=="source":
                    p.members.create({"user_id":reader.user.id,"access_level":20})
                elif mode=="namespace":
                    group.project_creation_level="developer"
                    group.save()
                else:
                    auth["reader"]=smoke.auth("reader",tokens["reader"])
            sql("""CREATE FUNCTION hold_fork_publication() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN IF NEW.ready AND NEW.path='recovered' THEN PERFORM pg_advisory_xact_lock(25486218);
                  END IF; RETURN NEW; END $$;
                  CREATE TRIGGER hold_fork BEFORE UPDATE OF ready ON projects FOR EACH ROW EXECUTE FUNCTION hold_fork_publication()""")
            with subprocess.Popen(["psql","-XAtq",db],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as blocker:
                blocker.stdin.write("SELECT pg_advisory_lock(25486218);\n\\echo READY\n")
                blocker.stdin.flush()
                while blocker.stdout.readline().strip()!="READY":
                    assert blocker.poll() is None
                with ThreadPoolExecutor(1) as pool:
                    publishing=pool.submit(create,{"path":"recovered"})
                    try:
                        until(lambda: sql("SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND objid=25486218 AND NOT granted)")==b"t",
                              "fork did not reach the final PostgreSQL update")
                        project_id, public_id=sql("SELECT storage_id,id FROM projects WHERE path='recovered' AND NOT ready").decode().split("|")
                        disk=root/"repos"/(project_id+".git")
                        assert disk.joinpath("HEAD").is_file()
                        assert smoke.api(base,"/api/v4/projects/"+public_id,auth["reader"])[0]==404
                        service.kill()
                        service.wait(timeout=5)
                    finally:
                        blocker.stdin.close()
                    try:
                        publishing.result()
                    except (http.client.RemoteDisconnected, ConnectionError, urllib.error.URLError):
                        pass
                    else:
                        raise AssertionError("a killed process returned an HTTP reply")
        sql("DROP TRIGGER hold_fork ON projects; DROP FUNCTION hold_fork_publication()")
        # A crash during copying may also leave an isolated pre-reservation directory.
        leftover=root/"repos/.forge-fork-staging/copy-interrupted"
        leftover.mkdir()
        with smoke.application(root,env) as base:
            assert not leftover.exists()
            assert smoke.api(base,"/api/projects",auth["reader"],"POST",{"name":"recovered"})[0]==409
            assert create({"path":"recovered","branches":"main"})[0]==409
            assert smoke.api(base,"/api/v4/projects/"+public_id,auth["reader"])[0]==404
            # Now the upstream advances. Retrying a published-on-disk fork must keep its original copy.
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            current=owner.projects.get(p.id)
            work=root/"advance"
            smoke.git(env,"clone",current.http_url_to_repo,work,credentials=auth["owner"])
            smoke.git(env,"-c","user.name=Owner","-c","user.email=owner@local.invalid","commit","--allow-empty","-m","Advance upstream",cwd=work)
            smoke.git(env,"push","origin","HEAD",cwd=work,credentials=auth["owner"])
            gate.touch()
            reached.unlink(missing_ok=True)
            try:
                assert create({"path":"recovered"})[0]==201
                assert not reached.exists()
            finally:
                gate.unlink()
            fork=gitlab.Gitlab(base,private_token=tokens["reader"]).projects.get(int(public_id))
            assert fork.forked_from_project["id"]==p.id
            assert smoke.git(env,"ls-remote",fork.http_url_to_repo,"HEAD",credentials=auth["reader"]).stdout==original
            assert smoke.git(env,"ls-remote",current.http_url_to_repo,"HEAD",credentials=auth["owner"]).stdout!=original
            assert sql("SELECT count(*) FROM projects WHERE path='recovered' AND ready")==b"1"
    print("PASS: source member, destination policy and token rechecked after Git copy; process killed after rename; fork stays private until same-recipe replay with original SHA and ID")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-fork-resume-") as temporary:
        exercise(Path(temporary))
