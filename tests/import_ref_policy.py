"""Protect imported refs before the first request can observe the project."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

import gitlab
import smoke


def exercise(root,env,fixture):
    env=env|{"GIT_AUTHOR_NAME":"Test","GIT_AUTHOR_EMAIL":"test@example.invalid","GIT_COMMITTER_NAME":"Test","GIT_COMMITTER_EMAIL":"test@example.invalid"}
    with smoke.cluster(root,env) as db:
        env=env|{"DATABASE_URL":db}
        tokens={n:smoke.run(smoke.BINARY,"create-user",n,env=env).stdout.decode().strip() for n in ["alice","bob"]}
        creds={n:smoke.auth(n,t) for n,t in tokens.items()}
        def sql(query):
            return smoke.run("psql","-XAtq",db,"-c",query,env=env).stdout.decode().strip()
        work=root/"work";bundle=root/"project.bundle"
        smoke.git(env,"init","-b","master",work)
        def git(*args):return smoke.git(env,*args,cwd=work).stdout.decode().strip()
        git("commit","--allow-empty","-m","Imported history")
        original=git("rev-parse","HEAD")
        git("bundle","create",bundle,"--all")
        branchfile=root/"branches.ndjson";tagfile=root/"tags.ndjson"
        branch={"id":1,"name":"master","project_id":9,"merge_access_levels":[{"access_level":40}],"push_access_levels":[{"access_level":40}]}
        tag={"id":1,"name":"v*","project_id":9,"create_access_levels":[{"access_level":40}]}
        if fixture:
            branchfile.write_bytes((fixture/"protected_branches.ndjson").read_bytes())
            tagfile.write_bytes((fixture/"protected_tags.ndjson").read_bytes())
        else:
            branchfile.write_text(json.dumps({k:v for k,v in branch.items() if k!="id"}))
            tagfile.write_text(json.dumps({k:v for k,v in tag.items() if k!="id"}))
        original_branch=branchfile.read_bytes()
        def cmd(name):
            return [smoke.BINARY,"import-repository","--owner","alice","--name",name,"--repos",root/"repos","--source",bundle,
                    "--source-project","9","--protected-branches",branchfile,"--protected-tags",tagfile]
        def load(name,check=True):return smoke.run(*cmd(name),env=env,check=check)
        with smoke.application(root,env) as base:
            gl=gitlab.Gitlab(base,private_token=tokens["alice"])
            for bad in [branch|{"code_owner_approval_required":True},branch|{"name":"bad..branch"},
                        branch|{"push_access_levels":[{"access_level":30,"user_id":9}]},
                        branch|{"merge_access_levels":[{"access_level":30,"group_id":12}]},
                        branch|{"push_access_levels":[{"access_level":30,"deploy_key_id":77}]},
                        branch|{"merge_access_levels":[{"access_level":90}]},
                        branch|{"id":None,"push_access_levels":[{"access_level":40,"protected_branch_id":3}]},
                        branch|{"push_access_levels":[{"access_level":40,"protected_branch_id":3}]},
                        branch|{"id":None,"push_access_levels":[{"access_level":40,"protected_tag_id":1}]},
                        branch|{"unprotect_access_levels":[{"access_level":30}]},
                        branch|{"project_id":7}]:
                branchfile.write_text(json.dumps(bad))
                assert load("bad",False).returncode
                assert sql("SELECT count(*) FROM projects WHERE path='bad'")=="0"
            branchfile.write_bytes(original_branch)
            sql("""CREATE FUNCTION before_visible() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN IF NEW.path='policy' AND NEW.ready THEN PERFORM pg_advisory_xact_lock(817421);
                END IF; RETURN NEW; END; $$;
                CREATE TRIGGER wait_before_visible BEFORE UPDATE OF ready ON projects FOR EACH ROW EXECUTE FUNCTION before_visible();""")
            with subprocess.Popen(["psql","-XAtq",db],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as lock:
                lock.stdin.write("SELECT pg_advisory_lock(817421);\n\\echo READY\n");lock.stdin.flush()
                while lock.stdout.readline().strip()!="READY":assert lock.poll() is None
                child=subprocess.Popen(cmd("policy"),env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                try:
                    for _ in range(200):
                        if sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=817421 AND NOT granted")=="1":break
                        time.sleep(.03)
                    else:raise AssertionError("project never reached publication")
                    assert smoke.api(base,"/api/v4/projects/alice%2Fpolicy",creds["alice"])[0]==404
                    uuid=sql("SELECT storage_id FROM projects WHERE owner='alice' AND path='policy' AND NOT ready")
                    repo=root/"repos"/(uuid+".git")
                    config=repo/"forge-protected-branches.json"
                    saved=config.read_bytes()
                    assert json.loads(saved)["master"]["push_access_level"]==40
                    assert json.loads((repo/"forge-protected-tags.json").read_bytes())["v*"]==40
                    child.kill();child.wait(timeout=4)
                finally:
                    if child.poll() is None:child.kill();child.wait()
                    lock.stdin.close()
            config.write_bytes(b"{}")
            assert b"differs from the reserved import" in load("policy",False).stderr
            assert sql("SELECT ready FROM projects WHERE owner='alice' AND path='policy'")=="f"
            config.write_bytes(saved)
            with ThreadPoolExecutor(2) as pool:
                assert all(r.returncode==0 for r in pool.map(lambda _:load("policy"),range(2)))
            project=gl.projects.get("alice/policy")
            assert project.protectedbranches.get("master").merge_access_levels[0]["access_level"]==40
            assert project.protectedtags.get("v*").create_access_levels[0]["access_level"]==40
            assert smoke.api(base,"/api/projects/alice/policy/members/bob",creds["alice"],"PUT",{"role":"writer"})[0]==204
            git("commit","--allow-empty","-m","New work")
            def push(actor,spec):
                return smoke.git(env,"push",project.http_url_to_repo,spec,cwd=work,credentials=creds[actor],check=False)
            assert push("bob","HEAD:master").returncode and push("bob","HEAD:refs/tags/v1").returncode
            assert project.branches.get("master").commit["id"]==original
            assert push("bob","HEAD:refs/heads/topic").returncode==0
            assert push("alice","HEAD:master").returncode==0 and push("alice","HEAD:refs/tags/v1").returncode==0
            key,_=smoke.register_key(root,env,base,"bob",creds["bob"])
            host=smoke.run("ssh-keygen","-y","-f",root/"repos"/".forge-ssh-host-key",env=env).stdout
            (root/"known-hosts").write_bytes(b"forge-test "+host)
            ssh=smoke.ssh_context(root,env,key)
            url=smoke.ssh_url(root).replace("/alice/demo.git","/alice/policy.git")
            git("commit","--allow-empty","-m","SSH work")
            assert smoke.git(ssh,"push",url,"HEAD:master",cwd=work,check=False).returncode
            assert smoke.git(ssh,"push",url,"HEAD:refs/tags/v2",cwd=work,check=False).returncode
            assert smoke.git(ssh,"push",url,"HEAD:refs/heads/ssh-work",cwd=work).returncode==0
            project.protectedtags.get("v*").delete()
            assert b"Already imported" in load("policy").stdout and project.protectedtags.list()==[]
            branchfile.write_text(json.dumps(branch|{"allow_force_push":True}))
            assert load("policy",False).returncode
            assert not project.protectedbranches.get("master").allow_force_push
            assert smoke.git(env,"fsck","--full",cwd=work).returncode==0
    print("PASS: CE rule import before visibility, unsupported ACL rejected, SIGKILL and policy verification on resume, concurrent retry, real HTTP/SSH push enforcement and preserved local changes")


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--upstream-dir",type=Path)
    a=p.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-policy-export-") as tmp:
        exercise(Path(tmp),os.environ.copy(),a.upstream_dir)
