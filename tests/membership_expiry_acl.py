"""Check date-based authorization and fallback through overlapping group and project roles."""
import json
import os
import shlex
from pathlib import Path
import tempfile

import gitlab
import smoke
import lfs


def exercise(root):
    env=os.environ|{"GIT_AUTHOR_NAME":"Member","GIT_COMMITTER_NAME":"Member","GIT_AUTHOR_EMAIL":"member@test.invalid","GIT_COMMITTER_EMAIL":"member@test.invalid"}
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("owner","member")}
        auth=smoke.auth("member",tokens["member"])
        def sql(stmt):
            return smoke.run("psql","-XAtq","-v","ON_ERROR_STOP=1",db,"-c",stmt,env=env).stdout.decode().strip()
        today="(statement_timestamp() AT TIME ZONE 'UTC')::date"
        assert sql(f"SELECT forge_membership_active(NULL),forge_membership_active({today}-1),forge_membership_active({today}),forge_membership_active({today}+1)")=="t|f|f|t"
        with smoke.application(root,env) as base:
            owner,member=(gitlab.Gitlab(base,private_token=tokens[u]) for u in ("owner","member"))
            member.auth()
            owner.auth()
            top=owner.groups.create({"name":"engineering","path":"engineering"})
            sub=owner.groups.create({"name":"platform","path":"platform","parent_id":top.id})
            project=owner.projects.create({"name":"git","namespace_id":sub.id,"initialize_with_readme":True})
            access=smoke.auth("owner",tokens["owner"])
            future=sql("SELECT "+today+"+3")
            present=sql("SELECT "+today)
            past=sql("SELECT "+today+"-1")
            top.members.create({"user_id":member.user.id,"access_level":20})
            group_path=f"/api/v4/groups/{sub.id}/members/{member.user.id}"
            direct_path=f"/api/v4/projects/{project.id}/members/{member.user.id}"
            # The lower direct role predates the higher inherited role, as required by CE.
            for path,level in [(direct_path,30),(group_path,40)]:
                collection=path.rsplit("/",1)[0]
                code,reply=smoke.api(base,collection,access,"POST",{
                    "user_id":member.user.id,"access_level":level,"expires_at":future,
                })
                assert code==201 and json.loads(reply)["expires_at"]==future
                def edit(payload):
                    return smoke.api(base,path,access,"PUT",{"access_level":level}|payload)
                assert edit({"expires_at":past})[0]==400
                code,reply=edit({})
                assert code==200 and json.loads(reply)["expires_at"]==future
                code,reply=edit({"expires_at":None})
                assert code==200 and json.loads(reply)["expires_at"] is None
                code,reply=edit({"expires_at":present})
                assert code==200 and json.loads(reply)["expires_at"]==present
                assert smoke.api(base,path,access)[0]==404
                code,reply=smoke.api(base,collection,access,"POST",{"user_id":member.user.id,"access_level":level})
                assert code==201 and json.loads(reply)["expires_at"] is None
            assert smoke.api(base,f"/api/v4/groups/{top.id}/members/{owner.user.id}",access,"PUT",{"access_level":50,"expires_at":future})[0]==400
            project_id=sql(f"SELECT storage_id FROM projects WHERE id={project.id}")
            group=lambda n:f"UPDATE group_members SET expires_at={{}} WHERE namespace_id={n.id} AND username='member'"
            key,_=smoke.register_key(root,env,base,"member",auth)
            pub=smoke.run("ssh-keygen","-y","-f",root/"repos/.forge-ssh-host-key",env=env).stdout
            (root/"known-hosts").write_bytes(b"forge-test "+pub)
            ssh_env=smoke.ssh_context(root,env,key)
            port=smoke.ssh_url(root).split(":")[2].split("/")[0]
            ssh_url=f"ssh://git@127.0.0.1:{port}/{project.path_with_namespace}.git"
            def ticket(operation):
                call=smoke.run(*shlex.split(ssh_env["GIT_SSH_COMMAND"]),"-p",port,"git@127.0.0.1","git-lfs-authenticate",
                               project.path_with_namespace+".git",operation,env=ssh_env)
                return json.loads(call.stdout)["header"]["Authorization"]
            def batch(operation,grant):
                return lfs.request(project.http_url_to_repo+"/info/lfs/objects/batch",grant,"POST",{
                    "operation":operation,"objects":[{"oid":"f"*64,"size":32}],
                })[0]
            upload=ticket("upload")
            download=ticket("download")
            assert batch("upload",upload)==200 and batch("download",download)==200
            assert smoke.git(ssh_env,"ls-remote",ssh_url,"main").stdout
            direct=f"UPDATE members SET expires_at={{}} WHERE project_id='{project_id}' AND username='member'"
            role=lambda:sql(f"SELECT role FROM project_access WHERE id='{project_id}' AND actor='member'")
            assert role()=="maintainer"
            def projected():
                return owner.projects.get(project.id).members_all.get(member.user.id)
            sql(group(sub).format(today+"+3"))
            future=sql("SELECT "+today+"+3")
            assert projected().expires_at==future and sub.members.get(member.user.id).expires_at==future
            # With equal levels the longest grant wins, including a permanent direct role.
            sql(f"UPDATE group_members SET access_level=30 WHERE namespace_id={sub.id} AND username='member'")
            assert projected().access_level==30 and projected().expires_at is None
            sql(direct.format(today+"+1"))
            assert projected().expires_at==future and project.members.get(member.user.id).expires_at==sql("SELECT "+today+"+1")
            sql(f"UPDATE group_members SET access_level=40 WHERE namespace_id={sub.id} AND username='member'")
            sql(group(sub).format(today))
            assert role()=="writer" and projected().expires_at==sql("SELECT "+today+"+1")
            assert member.user.id not in [row.id for row in sub.members.list(get_all=True)]
            work=root/"checkout"
            smoke.git(env,"clone",project.http_url_to_repo,work,credentials=auth)
            (work/"member-change").write_text("member's change\n")
            smoke.git(env,"add",".",cwd=work)
            smoke.git(env,"commit","-m","Still a direct developer",cwd=work)
            smoke.git(env,"push","origin","HEAD:topic",cwd=work,credentials=auth)
            sql(direct.format(today+"-1"))
            assert role()=="reader"
            assert batch("upload",upload)>=400 and batch("download",download)==200
            assert smoke.git(ssh_env,"push",ssh_url,"HEAD:denied",cwd=work,check=False).returncode
            assert smoke.git(env,"ls-remote",project.http_url_to_repo,"topic",credentials=auth).stdout
            assert smoke.git(env,"push","origin","HEAD:another",cwd=work,credentials=auth,check=False).returncode
            sql(group(top).format(today))
            assert role()==""
            assert batch("download",download)>=400
            assert smoke.git(ssh_env,"ls-remote",ssh_url,"main",check=False).returncode
            assert smoke.api(base,f"/api/v4/projects/{project.id}",auth)[0]==404
            assert smoke.git(env,"ls-remote",project.http_url_to_repo,"main",credentials=auth,check=False).returncode
            sql(group(sub).format(today+"+1"))
            assert role()=="maintainer" and smoke.api(base,f"/api/v4/projects/{project.id}",auth)[0]==200
            sql(group(sub).format("NULL"))
            assert role()=="maintainer"
    print("PASS: UTC expiry boundaries, inherited/direct role fallback, Git HTTP/SSH read and push, live Git LFS credentials, private project visibility and renewed access")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-expiry-acl-") as tmp:
        exercise(Path(tmp))
