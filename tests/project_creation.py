"""Create private projects and read repository blobs with the GitLab SDK, including retries."""
from concurrent.futures import ThreadPoolExecutor
import base64
import json
import os
from pathlib import Path
import tempfile

import gitlab
import scale
import smoke
import v4


def exercise(root,env):
    env=env|{"GIT_AUTHOR_NAME":"User","GIT_AUTHOR_EMAIL":"user@example.invalid","GIT_COMMITTER_NAME":"User",
             "GIT_COMMITTER_EMAIL":"user@example.invalid","GIT_CONFIG_GLOBAL":"/dev/null"}
    with smoke.cluster(root,env) as db:
        env=env|{"DATABASE_URL":db}
        tokens={n:smoke.run(smoke.BINARY,"create-user",n,env=env).stdout.decode().strip() for n in ["alice","bob"]}
        cred=smoke.auth("alice",tokens["alice"])
        def sql(query):
            return smoke.run("psql","-XAtq",db,"-c",query,env=env).stdout.decode().strip()
        with smoke.application(root,env) as base:
            api="/api/v4/projects"
            def create(data):
                return smoke.api(base,api,cred,"POST",data)
            gl=gitlab.Gitlab(base,private_token=tokens["alice"])
            gl.auth()
            assert gl.user.username=="alice" and isinstance(gl.user.id,int)
            assert smoke.api(base,"/api/v4/user")[0]==401
            options={"name":"Example Project","description":"Initial content","initialize_with_readme":True,"default_branch":"stable/main"}
            with ThreadPoolExecutor(2) as pool:
                replies=list(pool.map(create,[options,options]))
            assert sorted(code for code,_ in replies)==[201,400],replies
            data=json.loads(next(body for code,body in replies if code==201))
            assert data["path"]=="example-project" and data["name"]==options["name"] and data["description"]==options["description"]
            proj=gl.projects.get(data["id"])
            assert proj.name_with_namespace=="alice / Example Project" and proj.default_branch=="stable/main"
            assert proj.id in {p.id for p in gl.projects.list(search="Example Project")}
            local=root/"clone"
            smoke.git(env,"clone",proj.http_url_to_repo,str(local),credentials=cred)
            def git(*cmd):
                return smoke.git(env,*cmd,cwd=local,credentials=cred).stdout.decode().strip()
            assert git("branch","--show-current")=="stable/main"
            assert (local/"README.md").read_text()=="# Example Project\n\nInitial content\n"
            assert git("show","-s","--format=%an")=="alice"
            assert git("rev-list","--count","HEAD")=="1"
            raw=bytes(range(256))*17
            (local/"binary").write_bytes(raw)
            git("add","binary")
            git("commit","-m","Binary blob")
            git("push","origin","HEAD")
            oid=git("rev-parse","HEAD:binary")
            assert proj.repository_raw_blob(oid)==raw
            blob=proj.repository_blob(oid)
            assert blob=={"sha":oid,"content":base64.b64encode(raw).decode(),"encoding":"base64","size":len(raw)}
            for wrong in [git("rev-parse","HEAD"),git("rev-parse","HEAD^{tree}"),"0"*40,oid[:8]]:
                assert v4.request(base+api+f"/{proj.id}/repository/blobs/{wrong}",cred)[0]==404
            outsider=smoke.auth("bob",tokens["bob"])
            assert v4.request(base+api+f"/{proj.id}/repository/blobs/{oid}/raw",outsider)[0]==404
            other=gl.projects.create({"name":"Новый проект","path":"other","visibility":"private"})
            assert other.name=="Новый проект" and other.default_branch=="main" and other.branches.list()==[]
            assert v4.request(base+api+f"/{other.id}/repository/blobs/{oid}/raw",cred)[0]==404
            assert other.repository_contributors()==[]
            git("tag","sample-before-merge")
            git("checkout","-b","feature-author")
            git("commit","--allow-empty","--author=Newest Alias <user@example.invalid>","-m","Second alias")
            git("checkout","stable/main")
            git("commit","--allow-empty","--author=zETA <z@example.invalid>","-m","Separate change")
            git("merge","--no-ff","feature-author","-m","Merge authors")
            git("push","origin","stable/main","sample-before-merge")
            owners=proj.repository_contributors(get_all=True,per_page=1,order_by="commits",sort="desc")
            assert len(owners)==3 and owners[0]["email"]=="user@example.invalid" and owners[0]["name"]=="Newest Alias"
            assert sum(row["commits"] for row in owners)==int(git("rev-list","--no-merges","--count","HEAD"))
            assert all(row["additions"]==row["deletions"]==0 for row in owners)
            authors=proj.repository_contributors(ref="sample-before-merge",order_by="name",sort="asc")
            assert [r["name"] for r in authors]==["alice","User"]
            assert v4.request(base+api+f"/{proj.id}/repository/contributors?ref=absent",cred)[0]==404
            history=scale.seed(root,env,2005,1,1)
            smoke.run(smoke.BINARY,"import-repository","--owner","alice","--name","long","--source",history,"--repos",root/"repos",env=env)
            assert gl.projects.get("alice/long").repository_contributors()[0]["commits"]==2000
            assert gl.projects.create({"path":"path-only"}).name=="path-only"
            assert create({"name":"bad","namespace_id":123})[0]==404
            for invalid in [{"name":"invalid-visibility","visibility":"external"},
                            {"name":"other","path":"../escape"},{"name":"bad","default_branch":"bad..ref"}]:
                assert create(invalid)[0] in (400,422)
            repos=root/"repos"
            parked=root/"reserved-repos"
            repos.rename(parked)
            retry=options|{"name":"Resume","path":"resume"}
            try:
                assert create(retry)[0]==500
                assert sql("SELECT ready FROM projects WHERE path='resume'")=="f"
            finally:
                parked.rename(repos)
            assert create(retry|{"initialize_with_readme":False})[0]==409
            assert create(retry)[0]==201
            resumed=gl.projects.get("alice/resume")
            assert resumed.repository_raw_blob(resumed.repository_tree()[0]["id"])==b"# Resume\n\nInitial content\n"
            # Already published on disk but not marked ready: retry preserves the existing commit history.
            saved=git("rev-parse","HEAD")
            sql("UPDATE projects SET ready=false WHERE path='example-project'")
            assert create(options)[0]==201 and proj.branches.get("stable/main").commit["id"]==saved
            git("fsck","--full")
    print("PASS: authenticated SDK, display name and slug, private project creation, seeded and empty clones, concurrent and failed initialization, publication retry, raw and Base64 binary blobs, author aliases, non-merge statistics, 2000-commit limit and ACL")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-create-") as tmp:
        exercise(Path(tmp),os.environ.copy())
