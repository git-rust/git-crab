#!/usr/bin/env python3
"""Run a real ENOSPC test in a bounded 4 MiB tmpfs on a disposable Docker network."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from uuid import uuid4

import smoke


def docker(*args, env=None, check=True):
    result=subprocess.run(["docker",*args],capture_output=True,env=env,timeout=60)
    if check and result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace"))
    return result


@contextlib.contextmanager
def container(name, args, env=None):
    docker("run","--pull=never","-d","--name",name,*args,env=env)
    try:
        yield
    finally:
        docker("rm","-f",name)


def wait_for(test):
    last_error = None
    for _ in range(150):
        try:
            if test(): return
        except OSError as error:
            last_error = error
        time.sleep(.15)
    raise TimeoutError("Disposable service did not reach expected state") from last_error


def run(options,root):
    name="forge-space-"+uuid4().hex[:12]
    postgres=name+"-db"
    app=name+"-app"
    pgpw=secrets.token_hex(24)
    env=os.environ|{"POSTGRES_PASSWORD":pgpw,"PGPASSWORD":pgpw}
    docker("network","create",name)
    try:
        with container(postgres,["--network",name,"--network-alias","db","--tmpfs","/var/lib/postgresql/data:rw,size=192m",
                                 "-e","POSTGRES_PASSWORD","-e","POSTGRES_USER=forge","-e","POSTGRES_DB=forge",options.postgres_image],env):
            wait_for(lambda:docker("exec",postgres,"pg_isready","-h","127.0.0.1","-U","forge",check=False).returncode==0)
            with container(app,["--network",name,"-p","127.0.0.1::3030","--tmpfs","/probe:rw,size=4m,uid=10001,gid=10001,mode=0700",
                                "-e","PGPASSWORD","-e","DATABASE_URL=postgresql://forge@db/forge","-e","FORGE_REPOS=/probe",
                                options.image,"serve","--listen","0.0.0.0:3030"],env):
                wait_for(lambda: docker("port",app,"3030/tcp",check=False).returncode==0)
                address=docker("port",app,"3030/tcp").stdout.decode().splitlines()[0]
                base="http://"+address
                def ready(storage):
                    code,body=smoke.api(base,"/health/ready")
                    return code==(200 if storage else 503) and json.loads(body)=={"database":True,"storage":storage}
                wait_for(lambda: ready(True))
                user=smoke.auth("tester",docker("exec",app,"forge-server","create-user","tester").stdout.decode().strip())
                assert smoke.api(base,"/api/projects",user,"POST",{"name":"space"})[0]==201
                url=base+"/tester/space.git"
                client=os.environ|{"GIT_AUTHOR_NAME":"Test","GIT_AUTHOR_EMAIL":"test@example.invalid","GIT_COMMITTER_NAME":"Test",
                                   "GIT_COMMITTER_EMAIL":"test@example.invalid","GIT_TERMINAL_PROMPT":"0"}
                smoke.git(client,"clone",url,str(root/"clone"),credentials=user)
                local=root/"clone"
                (local/"file").write_text("before\n")
                smoke.git(client,"add","file",cwd=local)
                smoke.git(client,"commit","-m","Baseline",cwd=local)
                smoke.git(client,"push","origin","main",cwd=local,credentials=user)
                before=smoke.git(client,"rev-parse","HEAD",cwd=local).stdout.strip()
                (local/"file").write_bytes(secrets.token_bytes(128*1024))
                smoke.git(client,"commit","-am","After recovery",cwd=local)
                full=docker("exec",app,"dd","if=/dev/zero","of=/probe/fill","bs=65536","count=80","status=none",check=False)
                assert full.returncode and b"No space left on device" in full.stderr
                wait_for(lambda: ready(False))
                assert smoke.api(base,"/health")[0]==200
                assert smoke.git(client,"push","origin","main",cwd=local,credentials=user,check=False).returncode!=0
                assert smoke.git(client,"ls-remote",url,"main",credentials=user).stdout.split()[0]==before
                docker("exec",app,"rm","/probe/fill")
                wait_for(lambda: ready(True))
                smoke.git(client,"push","origin","main",cwd=local,credentials=user)
                assert smoke.git(client,"ls-remote",url,"main",credentials=user).stdout.split()[0]==smoke.git(client,"rev-parse","HEAD",cwd=local).stdout.strip()
                print("PASS: bounded tmpfs ENOSPC, 503 readiness, failed push preserves old tip, recovery and successful retry")
    finally:
        docker("network","rm",name)


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("--image",required=True,help="locally built Forge Server image")
    cli.add_argument("--postgres-image",default="postgres:17-trixie")
    with tempfile.TemporaryDirectory(prefix="forge-space-") as tmp:
        run(cli.parse_args(),Path(tmp))
