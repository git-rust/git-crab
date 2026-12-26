"""Measure packed Git objects, LFS and packages across competing maintenance requests and offline restore."""
import concurrent.futures
import fcntl
import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

import lfs
import smoke


@contextlib.contextmanager
def shared_lock(directory):
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_SH)
        yield
    finally:
        os.close(lock)


def wait_for(check):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.12)
    raise AssertionError("repository usage did not settle")


def exercise(root):
    before, after = root/"before", root/"after"
    before.mkdir()
    after.mkdir()
    env = os.environ.copy()
    def cli(*args):
        return smoke.run(smoke.BINARY,*args,env=env)
    def api(base, path, user="owner", method="GET", data=None, expected=200):
        auth = credentials[user] if user else None
        code,raw = smoke.api(base, "/api/v4"+path, auth, method, data)
        assert code == expected,(method,path,code,raw[:140])
        return json.loads(raw) if raw and code<400 else None

    with smoke.cluster(before,env) as db:
        env["DATABASE_URL"]=db
        credentials={name:smoke.auth(name,cli("create-user",name).stdout.decode().strip()) for name in ("owner","reporter","developer","outsider")}
        with contextlib.ExitStack() as stack:
            # A simulated writer holds its shared lock until after the app exits.
            locks=stack.enter_context(contextlib.ExitStack())
            base=stack.enter_context(smoke.application(before,env))
            project=api(base,"/projects",method="POST",data={"name":"quota","visibility":"public","initialize_with_readme":True},expected=201)
            scope="/projects/"+str(project["id"])
            assert "statistics" not in api(base,scope)
            for name,role in [("reporter","reader"),("developer","writer")]:
                assert smoke.api(base,"/api/projects/owner/quota/members/"+name,credentials["owner"],"PUT",{"role":role})[0]==204
            for name in (None,"outsider"):
                assert "statistics" not in api(base,scope+"?statistics=true",name)
            for name in ("reporter","developer","outsider"):
                api(base,scope+"/housekeeping",name,"POST",expected=403)
            api(base,scope+"/housekeeping?task=invalid",method="POST",expected=400)
            checkout=root/"clone"
            remote=project["http_url_to_repo"]
            smoke.git(env,"clone",remote,checkout,credentials=credentials["owner"])
            def git(*args):
                return smoke.git(env,*args,cwd=checkout,credentials=credentials["owner"]).stdout.decode().strip()
            data = secrets.token_bytes(110381)
            (checkout/"random.bin").write_bytes(data)
            git("add","random.bin")
            git("-c","user.name=Test","-c","user.email=test@example.invalid","commit","-m","Store a measured blob")
            sha=git("rev-parse","HEAD")
            git("push","origin","main")
            api(base,scope+"/repository/branches",method="POST",data={"branch":"side","ref":"main"},expected=201)
            api(base,scope+"/repository/commits",method="POST",data={"branch":"side","commit_message":"Side only","actions":[{"action":"create","file_path":"side","content":"branch"}]},expected=201)
            bare, = (before/"repos").glob("*.git")
            lfs_bytes=secrets.token_bytes(7333)
            oid=hashlib.sha256(lfs_bytes).hexdigest()
            lfs_url=remote+"/info/lfs/objects/"+oid+"/"+str(len(lfs_bytes))
            assert lfs.request(lfs_url,credentials["owner"],"PUT",lfs_bytes)[0] in (200,201)
            package=b"registry-size"*69
            assert lfs.request(base+"/api/v4"+scope+"/packages/generic/probe/1/file",credentials["owner"],"PUT",package)[0]==201
            # Keep the shared writer lock across simultaneous requests and a server restart.
            locks.enter_context(shared_lock(bare))
            def schedule(_):
                return smoke.api(base,"/api/v4"+scope+"/housekeeping",credentials["owner"],"POST")[0]
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                statuses=list(pool.map(schedule,range(6)))
            assert sorted(statuses)==[201,409,409,409,409,409],statuses
            assert api(base,scope+"/repository_size",method="POST",expected=201) is True
        cli("backup","--repos",before/"repos","--destination",root/"backup")
        cli("verify-backup","--source",root/"backup","--git-fsck")
    with smoke.cluster(after,env) as db:
        env["DATABASE_URL"]=db
        cli("restore","--repos",after/"repos","--source",root/"backup")
        with smoke.application(after,env) as base:
            bare,=(after/"repos").glob("*.git")
            def stats():
                return api(base,scope+"?statistics=true","reporter")["statistics"]
            def complete():
                value=stats()
                remaining=smoke.run("psql","-XAt",db,"-c","SELECT count(*) FROM project_repository_tasks",env=env).stdout.strip()
                return remaining==b"0" and value["repository_size"]>0 and value
            result=wait_for(complete)
            expected=int(smoke.git(env,"--git-dir",bare,"rev-list","--disk-usage","--objects","--all").stdout)
            assert result["repository_size"]==expected and result["commit_count"]==2,result
            assert result["lfs_objects_size"]==len(lfs_bytes) and result["packages_size"]==len(package),result
            assert result["storage_size"]==expected+len(lfs_bytes)+len(package),result
            assert smoke.git(env,"--git-dir",bare,"rev-parse","main").stdout.decode().strip()==sha
            assert api(base,scope+"/repository_size",method="POST",expected=201)
            assert wait_for(complete)==result
    print("PASS: exact packed repository and default branch counts, LFS and package bytes, reporter access, competing housekeeping, queued backup and restore")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-usage-") as tmp:
        exercise(Path(tmp))
