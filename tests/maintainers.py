"""Verify project administration, namespace inheritance and protected Git refs at access level 40."""
import os
from pathlib import Path
import tempfile
import gitlab
import smoke


def exercise(root, env):
    env=env|{"GIT_AUTHOR_NAME":"Test","GIT_AUTHOR_EMAIL":"test@example.invalid","GIT_COMMITTER_NAME":"Test","GIT_COMMITTER_EMAIL":"test@example.invalid"}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        names=["owner","maint","writer","reader"]
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in names}
        creds={u:smoke.auth(u,t) for u,t in tokens.items()}
        with smoke.application(root,env) as base:
            gl={u:gitlab.Gitlab(base,private_token=t) for u,t in tokens.items()}
            for c in gl.values():c.auth()
            ids={u:c.user.id for u,c in gl.items()}
            group=gl["owner"].groups.create({"name":"Group","path":"group","project_creation_level":"maintainer","subgroup_creation_level":"owner"})
            def api(path,user,method="GET",data=None):return smoke.api(base,"/api/v4"+path,creds[user],method,data)
            group.members.create({"user_id":ids["maint"],"access_level":40})
            project=gl["maint"].projects.create({"name":"shared","namespace_id":group.id,"initialize_with_readme":True})
            prefix=f"/projects/{project.id}"
            assert "permissions" not in project.attributes
            assert gl["maint"].projects.get(project.id).permissions["group_access"]["access_level"]==40
            assert api(f"/groups/{group.id}/members","maint","POST",{"user_id":ids["reader"],"access_level":50})[0]==403
            assert api("/groups","maint","POST",{"name":"Sub","path":"sub","parent_id":group.id})[0]==403
            assert api(prefix+"/members","maint","POST",{"username":"reader","access_level":50})[0]==400
            assert api(prefix+"/members","maint","POST",{"username":"owner","access_level":20})[0]==403
            writer=project.members.create({"user_id":ids["writer"],"access_level":30})
            assert writer.access_level==30
            assert api(prefix+"/members","maint","POST",{"user_id":ids["writer"],"access_level":30})[0]==409
            assert api(prefix+"/members","writer","POST",{"user_id":ids["reader"],"access_level":30})[0]==403
            direct=project.members.create({"user_id":ids["reader"],"access_level":40})
            assert direct.access_level==40
            assert {m.id for m in project.members.list()}=={ids["reader"],ids["writer"]}
            assert len(project.members_all.list())==4
            direct.access_level=20;direct.save()
            assert project.members.get(direct.id).access_level==20
            assert api(prefix+"/members/"+str(ids["maint"]),"owner","DELETE")[0]==404
            direct.delete()
            assert api(prefix,"reader")[0]==404
            project.only_allow_merge_if_all_discussions_are_resolved=True;project.save()
            rules=project.protectedbranches
            rules.create({"name":"release/*","push_access_level":40,"merge_access_level":40})
            assert api(prefix+"/protected_branches","writer","POST",{"name":"denied"})[0]==403
            project.protectedtags.create({"name":"v*","create_access_level":40})
            local=root/"clone";smoke.git(env,"clone",project.http_url_to_repo,local,credentials=creds["maint"])
            def git(*args,user="maint",check=True):return smoke.git(env,*args,cwd=local,credentials=creds[user],check=check)
            git("switch","-c","feature");git("commit","--allow-empty","-m","Release")
            git("push","origin","feature",user="writer")
            assert git("push","origin","HEAD:refs/heads/release/one",user="writer",check=False).returncode
            git("push","origin","HEAD:refs/heads/release/one")
            git("tag","v1")
            assert git("push","origin","v1",user="writer",check=False).returncode
            git("push","origin","v1")
            mr=gl["writer"].projects.get(project.id).mergerequests.create({"title":"Feature","source_branch":"feature","target_branch":"main"})
            managed=project.mergerequests.get(mr.iid)
            managed.title="Maintainer edit";managed.save()
            source=git("rev-parse","HEAD").stdout.decode().strip()
            target=git("rev-parse","refs/heads/main").stdout.decode().strip()
            assert project.merge_method=="merge" and managed.sha==source
            managed.merge(sha=source)
            saved=project.mergerequests.get(mr.iid)
            assert saved.state=="merged" and saved.sha==source
            assert git("ls-remote","origin","refs/heads/main").stdout.split()[0].decode()==saved.merge_commit_sha
            git("fetch","origin","main")
            assert git("show","-s","--format=%P",saved.merge_commit_sha).stdout.decode().split()==[target,source]
            assert api(f"/groups/{group.id}","maint","PUT",{"project_creation_level":"developer"})[0]==403
            owner_group=gl["owner"].groups.get(group.id)
            assert owner_group.project_creation_level=="maintainer" and owner_group.subgroup_creation_level=="owner"
            owner_group.project_creation_level="noone";owner_group.save()
            assert api("/projects","owner","POST",{"name":"disabled","namespace_id":group.id})[0]==403
            owner_group.project_creation_level="developer";owner_group.subgroup_creation_level="maintainer";owner_group.save()
            owner_group.members.create({"user_id":ids["writer"],"access_level":30})
            assert gl["writer"].projects.create({"name":"allowed","namespace_id":group.id}).namespace["id"]==group.id
            child=gl["maint"].groups.create({"path":"owned","name":"Owned","parent_id":group.id})
            assert child.members.get(ids["maint"]).access_level==50
            assert api(f"/groups/{group.id}","owner","PUT",{"subgroup_creation_level":"developer"})[0]==400
            group.members.get(ids["maint"]).delete(query_parameters={"skip_subresources":"true"})
            assert gl["maint"].groups.get(child.id).access_level==50
            assert gl["maint"].projects.create({"name":"still-owned","namespace_id":child.id}).namespace["id"]==child.id
            assert api(prefix,"maint")[0]==404 and git("ls-remote","origin",check=False).returncode
    print("PASS: inherited Maintainer and direct members API, protected branch/tag push, project creation and settings, MR text and merge, owner protection and revocation")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-maintainer-") as d:exercise(Path(d),os.environ.copy())
