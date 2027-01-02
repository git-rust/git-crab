"""Hold the two real Git ref transactions on either side of a fork merge and kill the HTTP server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import http.client
import os
from pathlib import Path
import shlex
import shutil
import tempfile
import urllib.error

import gitlab
import smoke
from fork_recovery import until


def exercise(root):
    shim=root/"bin"
    shim.mkdir()
    arm=root/"source-path"
    waiting=root/"before-verify"
    resume=root/"continue"
    script=f"""#!/bin/sh
if [ "$3" = update-ref ] && [ -f {shlex.quote(str(arm))} ] && [ "$2" = "$(cat {shlex.quote(str(arm))})" ]; then
    touch {shlex.quote(str(waiting))}
    for n in $(seq 1 450); do [ -e {shlex.quote(str(resume))} ] && break; sleep .02; done
fi
exec {shlex.quote(shutil.which("git"))} "$@"
"""
    (shim/"git").write_text(script)
    (shim/"git").chmod(0o700)
    env=os.environ|{"PATH":str(shim)+":"+os.environ["PATH"],"GIT_AUTHOR_NAME":"Test","GIT_COMMITTER_NAME":"Test",
                    "GIT_AUTHOR_EMAIL":"test@local.invalid","GIT_COMMITTER_EMAIL":"test@local.invalid"}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("owner","author")}
        auth={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(root,env,with_process=True) as (base,service):
            gl={u:gitlab.Gitlab(base,private_token=t) for u,t in tokens.items()}
            for c in gl.values():c.auth()
            parent=gl["owner"].projects.create({"name":"source","initialize_with_readme":True,"merge_method":"ff"})
            parent.members.create({"user_id":gl["author"].user.id,"access_level":20})
            upstream=gl["author"].projects.get(parent.id)
            fork=gl["author"].projects.get(upstream.forks.create({"path":"fork"}).id)
            def repo(project):
                ident=smoke.run("psql","-XAtq",db,"-c",f"SELECT storage_id FROM projects WHERE id={project.id}",env=env).stdout.decode().strip()
                return root/"repos"/(ident+".git")
            source,target=repo(fork),repo(parent)
            clone=root/"checkout"
            smoke.git(env,"clone",fork.http_url_to_repo,clone,credentials=auth["author"])
            def git(*args,check=True):
                return smoke.git(env,*args,cwd=clone,credentials=auth["author"],check=check)
            def sha(project):
                return smoke.git(env,"--git-dir",project,"rev-parse","main").stdout.decode().strip()
            base_sha=sha(target)
            def commit(title):
                git("commit","--allow-empty","-m",title)
                return git("rev-parse","HEAD").stdout.decode().strip()
            first=commit("First candidate")
            git("push","origin","main")
            mr=fork.mergerequests.create({"title":"Merge under load","source_branch":"main","target_branch":"main","target_project_id":parent.id})
            endpoint=f"/api/v4/projects/{parent.id}/merge_requests/{mr.iid}/merge"
            def merge(sha):
                return smoke.api(base,endpoint,auth["owner"],"PUT",{"sha":sha,"base_sha":base_sha})
            second=commit("Newer candidate")
            arm.write_text(str(source))
            with ThreadPoolExecutor(1) as pool:
                request=pool.submit(merge,first)
                try:
                    until(waiting.exists,"merge did not reach source compare-and-swap")
                    git("push","origin","main")
                finally:
                    resume.touch()
                assert request.result()[0]==409 and sha(target)==base_sha
            arm.unlink()
            assert parent.mergerequests.get(mr.iid).sha==second
            third=commit("Commit after reviewed SHA")
            # A server-owned Git hook in this test pauses after the actual target ref locks are held.
            hooks=target/"hooks"
            hooks.mkdir(exist_ok=True)
            hook=hooks/"reference-transaction"
            prepared=root/"target-prepared"
            release=root/"commit-target"
            done=root/"target-committed"
            hook.write_text(f"""#!/bin/sh
if grep -q ' refs/forge/merged/' ; then
  if [ "$1" = prepared ]; then
    touch {shlex.quote(str(prepared))}
    for n in $(seq 1 600); do [ -e {shlex.quote(str(release))} ] && break; sleep .03; done
  elif [ "$1" = committed ]; then touch {shlex.quote(str(done))}; fi
fi
""")
            hook.chmod(0o700)
            with ThreadPoolExecutor(1) as pool:
                request=pool.submit(merge,second)
                try:
                    until(prepared.exists,"target Git transaction did not reach prepare")
                    assert sha(target)==base_sha and sha(source)==second
                    assert git("push","origin","main",check=False).returncode
                    service.kill()
                    service.wait(timeout=5)
                    # The HTTP server died. The target child still owns the source guard's pipe.
                    assert git("push",str(source),"main",check=False).returncode
                    assert sha(source)==second and sha(target)==base_sha
                finally:
                    release.touch()
                with suppress(http.client.RemoteDisconnected,ConnectionError,urllib.error.URLError):
                    request.result()
            until(done.exists,"target child did not commit after supervisor exit")
            assert sha(target)==second
            until(lambda:git("push",str(source),"main",check=False).returncode==0,"source ref remained locked after target commit")
            assert sha(source)==third
        with smoke.application(root,env) as base:
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            received=owner.projects.get(parent.id).mergerequests.get(mr.iid)
            assert received.state=="merged" and received.sha==second and received.merge_commit_sha==second
            assert smoke.api(base,endpoint,auth["owner"],"PUT",{"sha":second,"base_sha":base_sha})[0]==200
            assert smoke.api(base,endpoint,auth["owner"],"PUT",{"sha":third,"base_sha":base_sha})[0]==409
            assert sha(target)==second
    print("PASS: source advance before prepare rejects obsolete SHA; Git push cannot change a prepared source; target child retains source guard through SIGKILL and receipt replay")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-cross-merge-race-") as temporary:
        exercise(Path(temporary))
