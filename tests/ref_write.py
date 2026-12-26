"""Drive the v4 ref mutations with ordinary Git, python-gitlab and two racing clients."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile
import time
from urllib.parse import quote

import gitlab
import smoke
import v4


def exercise(root,env):
    # Pause one v4 mutation before its child takes the policy lock.
    shim=root/"bin"
    shim.mkdir()
    tool=shim/"flock"
    marker=root/"armed"
    waiting=root/"waiting"
    release=root/"release"
    tool.write_text(f"""#!/bin/sh
case " $* " in
  *" receive-pack --stateless-rpc . "*)
    if mv {marker} {waiting} 2>/dev/null; then
      while test ! -e {release}; do sleep 0.02; done
    fi ;;
esac
exec {shlex.quote(shutil.which("flock"))} "$@"
""")
    tool.chmod(0o700)
    env=env|{"PATH":str(shim)+":"+env["PATH"],"GIT_AUTHOR_NAME":"Writer","GIT_AUTHOR_EMAIL":"w@example.invalid",
             "GIT_COMMITTER_NAME":"Writer","GIT_COMMITTER_EMAIL":"w@example.invalid","GIT_CONFIG_GLOBAL":"/dev/null"}
    with smoke.cluster(root,env) as dsn:
        env=env|{"DATABASE_URL":dsn}
        users={u:smoke.auth(u,smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip())
               for u in ["alice","writer","reader","outsider"]}
        with smoke.application(root,env) as base:
            native="/api/projects/alice/demo"
            def api(path,method="GET",body=None,user="alice"):
                return smoke.api(base,path,users[user],method,body)
            assert api("/api/projects","POST",{"name":"demo"})[0]==201
            for user in ["writer","reader"]:
                assert api(native+"/members/"+user,"PUT",{"role":user})[0]==204
            local=root/"copy"
            remote=base+"/alice/demo.git"
            smoke.git(env,"init","-b","main",str(local))
            def git(*args):
                return smoke.git(env,*args,cwd=local,credentials=users["alice"]).stdout.decode().strip()
            for title in ["base","tip"]:
                git("commit","--allow-empty","-m",title)
            old,tip=git("rev-parse","HEAD^","HEAD").splitlines()
            git("push",remote,"main")
            model=gitlab.Gitlab(base,private_token=v4.token(users["writer"])).projects.get("alice/demo")
            prefix="/api/v4/projects/"+str(model.id)+"/repository/"
            def create(kind,name,source="main",user="writer",**options):
                field="branch" if kind=="branches" else "tag_name"
                return api(prefix+kind,"POST",{field:name,"ref":source}|options,user)
            def delete(kind,name,user="writer"):
                return api(prefix+kind+"/"+quote(name,safe=""),"DELETE",user=user)[0]
            def delayed(action,middle):
                marker.touch()
                with ThreadPoolExecutor(1) as pool:
                    job=pool.submit(action)
                    try:
                        for _ in range(250):
                            if waiting.exists(): break
                            time.sleep(.02)
                        assert waiting.exists(), "mutation did not reach the intended Git subprocess"
                        middle()
                    finally:
                        release.touch()
                    result=job.result()
                release.unlink()
                waiting.unlink()
                return result

            for kind in ["branches","tags"]:
                for invalid in ["HEAD","-leading","refs/heads/expanded","bad..ref","multi\nline","feature.lock"]:
                    assert create(kind,invalid)[0]==400
                assert create(kind,"invisible","refs/forge/internal")[0]==400
                assert create(kind,"absent-source","missing")[0]==400
                for user,code in [("reader",403),("outsider",404)]:
                    assert create(kind,"forbidden",user=user)[0]==code
                    delete_status = delete(kind,"main",user)
                    assert delete_status == code, delete_status
                delete_status = delete(kind,"missing")
                assert delete_status == 404, delete_status
            branch=model.branches.create({"branch":"api/ветка","ref":old})
            assert branch.commit["id"]==old and branch.merged
            tag=model.tags.create({"tag_name":"релиз/v1","ref":branch.name,"message":"  build one\nline two  "})
            assert tag.message=="build one\nline two" and tag.commit["id"]==old
            light=model.tags.create({"tag_name":"plain","ref":tag.name})
            assert light.target==old and light.message is None
            assert git("ls-remote",remote,"refs/tags/"+tag.name).split()[0]==tag.target
            git("fetch",remote,"tag",tag.name)
            assert git("cat-file","-t",tag.target)=="tag"
            assert git("cat-file","tag",tag.target).endswith("build one\nline two")
            branch.delete()
            light.delete()
            tag.delete()
            assert not git("ls-remote",remote,"refs/heads/api/*","refs/tags/*")
            for kind in ["branches","tags"]:
                with ThreadPoolExecutor(2) as pool:
                    results=list(pool.map(lambda sha:create(kind,"contended",sha)[0],[tip,old]))
                assert sorted(results)==[201,400], (kind,results)
                assert create(kind,"contended",json.loads(api(prefix+kind+"/contended")[1])["commit"]["id"])[0]==400
                delete_status = delete(kind,"contended")
                assert delete_status == 204, delete_status
            delete_status = delete("branches","main","alice")
            assert delete_status == 400, delete_status
            assert git("ls-remote",remote,"main").split()[0]==tip
            assert create("branches","moved",old)[0]==201
            delete_status = delayed(lambda:delete("branches","moved"),lambda:git("push",remote,tip+":refs/heads/moved"))
            assert delete_status == 400, delete_status
            assert git("ls-remote",remote,"refs/heads/moved").split()[0]==tip
            def protect():
                assert api(native+"/protected-branches","PUT",{"pattern":"locked/*"})[0]==204
            assert delayed(lambda:create("branches","locked/later")[0],protect)==400
            assert not git("ls-remote",remote,"refs/heads/locked/*")
            assert create("tags","locked/later")[0]==201
            delete_status = delete("tags","locked/later")
            assert delete_status == 204, delete_status
            manager=gitlab.Gitlab(base,private_token=v4.token(users["alice"])).projects.get(model.id).protectedtags
            assert not manager.list()
            protected=manager.create({"name":"distribution/*"})
            assert protected.create_access_levels[0]["access_level"]==40
            permissive=manager.create({"name":"distribution/dev-*","create_access_level":30})
            manager.create({"name":"forbidden/*","create_access_level":0})
            assert sorted(rule.name for rule in manager.list(get_all=True,per_page=1))==["distribution/*","distribution/dev-*","forbidden/*"]
            assert manager.get(protected.name).name==protected.name
            protect_api=prefix.removesuffix("repository/")+"protected_tags"
            assert api(protect_api,"POST",{"name":"rule"},"reader")[0]==403
            assert api(protect_api,"POST",{"name":"rule"},"writer")[0]==403
            assert api(protect_api,user="outsider")[0]==404
            assert api(protect_api,"POST",{"name":"distribution/*"})[0]==422
            assert api(protect_api,"POST",{"name":"bad","create_access_level":55})[0]==400
            assert create("tags","distribution/stable")[0]==400
            assert create("tags","distribution/stable",user="alice")[0]==201
            assert model.tags.get("distribution/stable").protected
            assert create("tags","distribution/dev-one")[0]==201
            assert create("tags","forbidden/stable",user="alice")[0]==400
            delete_status = delete("tags","distribution/stable")
            assert delete_status == 400, delete_status
            delete_status = delete("tags","distribution/stable","alice")
            assert delete_status == 204, delete_status
            for invalid in ["main","refs/tags/nested",tip+"-release"]:
                assert create("tags",invalid,user="alice")[0]==400
            assert create("branches","distribution/untouched")[0]==201
            public_host=smoke.run("ssh-keygen","-y","-f",root/"repos"/".forge-ssh-host-key",env=env).stdout
            (root/"known-hosts").write_bytes(b"forge-test "+public_host)
            key,_=smoke.register_key(root,env,base,"alice",users["alice"])
            ssh_env=smoke.ssh_context(root,env,key)
            ssh_remote=smoke.ssh_url(root)
            def push(*specs,allowed):
                result=smoke.git(ssh_env,"push",ssh_remote,*specs,cwd=local,check=False)
                assert (result.returncode==0)==allowed,(specs,result.stderr)
            push(tip+":refs/tags/distribution/pinned",allowed=True)
            push("+"+old+":refs/tags/distribution/pinned",allowed=False)
            push("--delete","refs/tags/distribution/pinned",allowed=False)
            push(tip+":refs/heads/must-not-land",tip+":refs/tags/forbidden/atomic",allowed=False)
            assert not git("ls-remote",remote,"refs/heads/must-not-land")
            denied=smoke.git(env,"push",remote,"--delete","refs/tags/distribution/pinned",credentials=users["alice"],cwd=local,check=False)
            assert denied.returncode and b"protected tag" in denied.stderr
            assert git("ls-remote",remote,"refs/tags/distribution/pinned").split()[0]==tip
            permissive.delete()
            assert create("tags","distribution/dev-two")[0]==400
            protected.delete()
            assert not model.tags.get("distribution/pinned").protected
            push("--delete","refs/tags/distribution/pinned",allowed=True)
            assert api(native+"/members/writer","DELETE")[0]==204
            assert create("branches","after-revoke")[0]==404
            clone=root/"clone"
            smoke.git(env,"clone",remote,str(clone),credentials=users["alice"])
            smoke.git(env,"fsck","--full",cwd=clone)
    print("PASS: v4 and SDK branch/tag create/delete, annotated tag and Git parity, ACL, closed race with policy and moving tip, protected tag rules and overlaps on SSH/HTTP/API, independent clean clone")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-ref-write-") as tmp:
        exercise(Path(tmp),os.environ.copy())
