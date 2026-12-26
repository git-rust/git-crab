"""Change discussion and project policy while a real Git merge is being prepared."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile
import time
import gitlab
import smoke


def check(root, env):
    gate, paused, resume = (root/n for n in ["gate", "paused", "resume"])
    shim = root/"shim"
    shim.mkdir()
    wrapper = shim/"git"
    armed, stopped, released = (shlex.quote(str(path)) for path in (gate, paused, resume))
    wrapper.write_text(f'''#!/bin/sh
if [ "$3" = merge-base ] && [ "$4" = --is-ancestor ] &&
   [ -f {armed} ] && [ "$(cat {armed})" = "$5 $6" ] && mv {armed} {stopped} 2>/dev/null; then
  while test ! -e {released}; do sleep 0.02; done
fi
exec {shlex.quote(shutil.which("git"))} "$@"
''')
    wrapper.chmod(0o700)
    env = env | {"PATH":str(shim)+":"+env["PATH"],"GIT_AUTHOR_NAME":"Test","GIT_AUTHOR_EMAIL":"test@example.invalid",
                 "GIT_COMMITTER_NAME":"Test","GIT_COMMITTER_EMAIL":"test@example.invalid"}
    flag = "only_allow_merge_if_all_discussions_are_resolved"
    with smoke.cluster(root, env) as db:
        env["DATABASE_URL"] = db
        tokens = {u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ["owner","writer","reader"]}
        owner = smoke.auth("owner",tokens["owner"])
        with smoke.application(root,env) as base:
            gl = gitlab.Gitlab(base,private_token=tokens["owner"])
            # Only fast-forward publication checks this ancestor pair and publishes head itself.
            project = gl.projects.create({"name":"checks",flag:True,"initialize_with_readme":True,"merge_method":"ff"})
            assert project.merge_method == "ff"
            assert project.attributes[flag] and gl.projects.list()[0].attributes[flag]
            api = f"/api/v4/projects/{project.id}"
            native = "/api/projects/owner/checks"
            for role in ["writer","reader"]:
                assert smoke.api(base,native+"/members/"+role,owner,"PUT",{"role":role})[0]==204
                assert smoke.api(base,api,smoke.auth(role,tokens[role]),"PUT",{flag:False})[0]==403
            work = root/"clone"
            smoke.git(env,"clone",project.http_url_to_repo,work,credentials=owner)
            def git(*args):
                return smoke.git(env,*args,cwd=work,credentials=owner).stdout.decode().strip()
            old = git("rev-parse","HEAD")
            git("switch","-c","feature")
            git("commit","--allow-empty","-m","Review change")
            head = git("rev-parse","HEAD")
            git("push","origin","feature")
            mr = project.mergerequests.create({"title":"Merge check","source_branch":"feature","target_branch":"main"})
            path = api+f"/merge_requests/{mr.iid}"
            native_mr = native+"/reviews/"+json.loads(smoke.api(base,native+"/reviews",owner)[1])["items"][0]["id"]
            def check_blocked():
                assert not project.mergerequests.get(mr.iid).blocking_discussions_resolved
                assert json.loads(smoke.api(base,native_mr+"/mergeability",owner)[1])["status"]=="discussions_not_resolved"
                assert not json.loads(smoke.api(base,native_mr,owner)[1])["can_merge"]
                assert smoke.api(base,native_mr+"/merge",owner,"POST",{"base":old,"head":head})[0]==405
                assert git("ls-remote","origin","main").split()[0]==old
            mr.notes.create({"body":"An individual note does not block merging"})
            assert project.mergerequests.get(mr.iid).blocking_discussions_resolved
            for change_setting in [False, True]:
                if change_setting:
                    setattr(project,flag,False); project.save()
                gate.write_text(f"{old} {head}")
                with ThreadPoolExecutor(1) as pool:
                    result=pool.submit(smoke.api,base,path+"/merge",owner,"PUT",{"sha":head})
                    try:
                        deadline=time.monotonic()+8
                        while not paused.exists() and not result.done() and time.monotonic()<deadline:
                            time.sleep(0.02)
                        assert paused.exists() and not result.done(), "merge did not pause before publication"
                        assert git("ls-remote","origin","main").split()[0] == old
                        thread=mr.discussions.create({"body":"Please review"})
                        if change_setting:
                            assert project.mergerequests.get(mr.iid).blocking_discussions_resolved
                            setattr(project,flag,True); project.save()
                        assert not result.done(), "merge returned before the policy change took effect"
                    finally:
                        resume.touch()
                    assert result.result()[0]==405
                paused.unlink();resume.unlink()
                check_blocked()
                if change_setting:
                    for note in thread.notes.list():note.delete()
                else:
                    thread.resolved=True;thread.save()
                    thread.resolved=False;thread.save()
                    check_blocked()
                    thread.resolved=True;thread.save()
            assert project.mergerequests.get(mr.iid).blocking_discussions_resolved
            assert smoke.api(base,path+"/merge",owner,"PUT",{"sha":head})[0]==200
            mr.discussions.create({"body":"Post-merge conversation"})
            assert smoke.api(base,path+"/merge",owner,"PUT",{"sha":head})[0]==200
            assert git("ls-remote","origin","main").split()[0]==head
    print("PASS: owner setting and create-time policy, ordinary notes, concurrent thread creation and policy change before ref publication, native/SDK checks, deletion, resolution and merge retry")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-discussion-policy-") as name:
        check(Path(name),os.environ.copy())
