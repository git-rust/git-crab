"""Create private nested namespaces and exercise inherited access with unmodified clients."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shlex
import hashlib
from urllib.parse import urlsplit
import lfs
from pathlib import Path
import tempfile
import gitlab
import smoke


def exercise(root, env, previous=None):
    env=env|{"GIT_AUTHOR_NAME":"Test","GIT_AUTHOR_EMAIL":"test@example.invalid","GIT_COMMITTER_NAME":"Test","GIT_COMMITTER_EMAIL":"test@example.invalid"}
    env=env|{"GIT_CONFIG_GLOBAL":str(root/"gitconfig"),"GIT_CONFIG_NOSYSTEM":"1"}
    smoke.git(env,"lfs","install","--skip-repo")
    source=root/"source";source.mkdir()
    restored=root/"restored";restored.mkdir()
    current=smoke.BINARY
    with smoke.cluster(source,env) as db:
        env["DATABASE_URL"]=db
        smoke.BINARY=str(previous or current)
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ["alice","bob","reader","susan"]}
        creds={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(source,env) as base:
            alice=gitlab.Gitlab(base,private_token=tokens["alice"])
            legacy=alice.projects.create({"name":"legacy","initialize_with_readme":True})
            assert smoke.api(base,"/api/projects/alice/legacy/members/bob",creds["alice"],"PUT",{"role":"writer"})[0]==204
            old_id=legacy.id
            old_sha=smoke.git(env,"ls-remote",legacy.http_url_to_repo,"HEAD",credentials=creds["bob"]).stdout.split()[0]
            issue=legacy.issues.create({"title":"Keep the assignment"})
            bob_id=next(m.id for m in legacy.members.list() if m.username=="bob")
            issue.assignee_id=bob_id;issue.save()
        smoke.BINARY=current
        with smoke.application(source,env) as base:
            clients={u:gitlab.Gitlab(base,private_token=t) for u,t in tokens.items()}
            for client in clients.values():client.auth()
            alice,bob=clients["alice"],clients["bob"]
            ids={u:c.user.id for u,c in clients.items()}
            legacy=bob.projects.get("alice/legacy")
            assert legacy.id==old_id and legacy.issues.get(1).assignee["id"]==ids["bob"]
            assert smoke.git(env,"ls-remote",legacy.http_url_to_repo,"HEAD",credentials=creds["bob"]).stdout.split()[0]==old_sha
            assert alice.namespaces.get("alice").kind=="user"
            def api(path,method="GET",data=None,user="alice"):
                return smoke.api(base,"/api/v4"+path,creds[user],method,data)
            group=alice.groups.create({"name":"Engineering","path":"engineering","visibility":"private"})
            group.name="Engineering Dept";group.save()
            sub=alice.groups.create({"name":"Tools","path":"tools","parent_id":group.id})
            leaf=alice.groups.create({"name":"Build","path":"build","parent_id":sub.id})
            assert alice.groups.get(leaf.full_path).full_name=="Engineering Dept / Tools / Build"
            assert api("/groups/"+str(group.id),user="reader")[0]==404
            assert api("/groups","POST",{"name":"Alice","path":"alice"})[0]==409
            assert api("/groups","POST",{"name":"Bad","path":"bad","visibility":"unlisted"})[0]==400
            assert smoke.run(smoke.BINARY,"create-user","engineering",env=env,check=False).returncode
            group.members.create({"user_id":ids["bob"],"access_level":30})
            sub.members.create({"user_id":ids["reader"],"access_level":20})
            assert {g.id for g in group.subgroups.list()}=={sub.id}
            assert {g.id for g in group.descendant_groups.list(iterator=True,per_page=1)}=={sub.id,leaf.id}
            assert [g.id for g in bob.groups.list(top_level_only=True)]==[group.id]
            assert clients["reader"].groups.get(sub.id).id==sub.id
            assert api("/groups/"+str(group.id),user="reader")[0]==404
            assert api("/groups","POST",{"parent_id":sub.id,"path":"oops","name":"Denied"},"bob")[0]==403
            created={"name":"repository","namespace_id":leaf.id,"initialize_with_readme":True}
            assert api("/projects","POST",created,"reader")[0] in [403,404]
            project=alice.projects.create(created)
            assert project.path_with_namespace=="engineering/tools/build/repository" and project.namespace["id"]==leaf.id
            assert project.name_with_namespace == "Engineering Dept / Tools / Build / repository"
            assert project.namespace == {"id":leaf.id, "kind":"group", "path":"build", "full_path":leaf.full_path,
                                         "parent_id":sub.id, "name":"Build", "avatar_url":None, "web_url":leaf.web_url}
            assert {p.id for p in alice.projects.list(owned=True)} == {legacy.id, project.id}
            assert bob.projects.list(owned=True) == []
            assert group.projects.list(include_subgroups=True)[0].namespace == project.namespace
            sub.name="Tooling";sub.save()
            assert alice.projects.get(project.id).name_with_namespace == "Engineering Dept / Tooling / Build / repository"
            assert alice.projects.get(project.path_with_namespace).id==project.id
            assert {p.id for p in group.projects.list(include_subgroups=True)}=={project.id} and group.projects.list()==[]
            assert api("/groups","POST",{"name":"Collision","path":"repository","parent_id":leaf.id})[0]==409
            assert api("/projects","POST",{"name":"tools","namespace_id":group.id})[0]==409
            assert {u.id for u in sub.members_all.list()}=={ids["alice"],ids["bob"],ids["reader"]}
            assert {u.id for u in sub.members.list()}=={ids["alice"],ids["reader"]}
            assert api("/groups/"+str(group.id)+"/members/"+str(ids["alice"]),"DELETE")[0]==400
            native="/api/projects/engineering%2Ftools%2Fbuild/repository"
            bp=bob.projects.get(project.id)
            assert bp.members.list()==[] and {u.id for u in bp.members_all.list()}=={ids["alice"],ids["bob"],ids["reader"]}
            assert bp.permissions["group_access"]["access_level"]==30 and bp.permissions["project_access"] is None
            assert smoke.api(base,native+"/repository/refs",creds["reader"])[0]==200
            work=root/"clone";smoke.git(env,"clone",project.http_url_to_repo,work,credentials=creds["bob"])
            def git(*args,peer="bob",check=True,on=env):
                return smoke.git(on,*args,cwd=work,credentials=None if "GIT_SSH_COMMAND" in on else creds[peer],check=check)
            git("switch","-c","feature");(work/"group.txt").write_text("inherited\n")
            git("add",".");git("commit","-m","Group project")
            assert git("push","origin","feature",peer="reader",check=False).returncode
            git("push","origin","feature")
            sha=git("rev-parse","HEAD").stdout.decode().strip()
            assert smoke.git(env,"ls-remote",project.http_url_to_repo.removesuffix(".git"),"feature",credentials=creds["reader"]).stdout.split()[0].decode()==sha
            host=smoke.run("ssh-keygen","-y","-f",source/"repos"/".forge-ssh-host-key",env=env).stdout
            (source/"known-hosts").write_bytes(b"forge-test "+host)
            key,_=smoke.register_key(source,env,base,"bob",creds["bob"])
            ssh=smoke.ssh_context(source,env,key)
            remote=smoke.ssh_url(source).replace("alice/demo.git",project.path_with_namespace+".git")
            assert git("ls-remote",remote,"feature",on=ssh).stdout.split()[0].decode()==sha
            git("push",remote,"HEAD:refs/heads/from-ssh",on=ssh)
            # Exercise Git LFS over the SSH remote without an HTTP account credential.
            asset=b"nested namespace LFS\n"*1600
            clean=root/"ssh-lfs"
            smoke.git(ssh,"clone",remote,clean)
            smoke.git(ssh,"switch","-c","large",cwd=clean)
            smoke.git(ssh,"lfs","install","--local",cwd=clean)
            smoke.git(ssh,"lfs","track","*.bin",cwd=clean)
            (clean/"asset.bin").write_bytes(asset)
            smoke.git(ssh,"add",".",cwd=clean);smoke.git(ssh,"commit","-m","Binary in subgroup",cwd=clean)
            smoke.git(ssh,"push","origin","large",cwd=clean)
            fetched=root/"fetched-lfs";smoke.git(ssh,"clone","-b","large",remote,fetched)
            assert (fetched/"asset.bin").read_bytes()==asset
            ticket=json.loads(smoke.run(*shlex.split(ssh["GIT_SSH_COMMAND"]),"-p",str(urlsplit(remote).port),"git@127.0.0.1",
                             "git-lfs-authenticate",project.path_with_namespace+".git","download",env=ssh).stdout)
            oid=hashlib.sha256(asset).hexdigest()
            assert ticket["href"]==project.http_url_to_repo+"/info/lfs"
            batch=ticket["href"]+"/objects/batch";params={"operation":"download","objects":[{"oid":oid,"size":len(asset)}]}
            assert lfs.request(batch,ticket["header"]["Authorization"],"POST",params)[0]==200
            req=bp.mergerequests.create({"title":"Group MR","source_branch":"feature","target_branch":"main","assignee_id":ids["bob"]})
            issue=bp.issues.create({"title":"Inherited assignee","assignee_id":ids["bob"]})
            assert req.assignee["id"]==issue.assignee["id"]==ids["bob"]
            assert smoke.api(base,native+"/members/bob",creds["alice"],"PUT",{"role":"reader"})[0]==204
            group.members.delete(ids["bob"], query_parameters={"skip_subresources":"true"})
            assert bob.projects.get(project.id).permissions=={"group_access":None,"project_access":{"access_level":20,"notification_level":3}}
            assert bp.issues.get(issue.iid).assignee["id"]==ids["bob"]
            assert git("push",remote,"HEAD:refs/heads/no-write",on=ssh,check=False).returncode
            assert smoke.api(base,native+"/members/bob",creds["alice"],"DELETE")[0]==204
            assert api(f"/projects/{project.id}",user="bob")[0]==404
            assert lfs.request(batch,ticket["header"]["Authorization"],"POST",params)[0]==404
            assert git("ls-remote",remote,on=ssh,check=False).returncode
            assert git("ls-remote","origin",check=False).returncode
            assert project.issues.get(issue.iid).assignee is None and project.mergerequests.get(req.iid).assignee is None
            group.members.create({"user_id":ids["bob"],"access_level":30})
            assert project.issues.get(issue.iid).assignee is None
            with ThreadPoolExecutor(2) as pool:
                results=list(pool.map(lambda i:api("/groups","POST",{"name":"Race","path":"race","parent_id":leaf.id})[0],range(2)))
            assert sorted(results)==[201,409]
        smoke.run(current,"backup","--repos",source/"repos","--destination",root/"snapshot",env=env)
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(current,"restore","--repos",restored/"repos","--source",root/"snapshot",env=env)
        with smoke.application(restored,env) as base:
            bob=gitlab.Gitlab(base,private_token=tokens["bob"])
            project=bob.projects.get(project.path_with_namespace)
            assert project.namespace["id"]==leaf.id and bob.groups.get(leaf.id).full_path==leaf.full_path
            assert smoke.git(env,"ls-remote",project.http_url_to_repo,"feature",credentials=creds["bob"]).stdout.split()[0].decode()==sha
            assert smoke.api(base,f"/api/v4/projects/{project.id}",creds["susan"])[0]==404
    print("PASS: namespace upgrade, personal URLs and assignments, nested private group API, inheritance and direct grants, namespace/project collisions, real Git HTTP+SSH, revocation, clean assignments and backup/restore")


if __name__=="__main__":
    args=argparse.ArgumentParser()
    args.add_argument("--previous-bin",type=Path)
    with tempfile.TemporaryDirectory(prefix="forge-namespaces-") as tmp:exercise(Path(tmp),os.environ.copy(),args.parse_args().previous_bin)
