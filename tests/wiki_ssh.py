"""Use OpenSSH for a wiki's first push, then check HTTP interoperability and key revocation."""
import json
import os
from pathlib import Path
import tempfile

import smoke


def exercise(root):
    env=os.environ.copy()
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        def user(name):
            token=smoke.run(smoke.BINARY,"create-user",name,env=env).stdout.decode().strip()
            return smoke.auth(name,token)
        auth=user("owner")
        outsider=user("outsider")
        with smoke.application(root,env) as base:
            def api(path,method="GET",body=None,status=200):
                code,data=smoke.api(base,"/api/v4"+path,auth,method,body)
                assert code==status,(path,code)
                return json.loads(data) if data else None
            project=api("/projects","POST",{"name":"project","visibility":"private","initialize_with_readme":True},201)
            prefix="/projects/"+str(project["id"])
            public=smoke.run("ssh-keygen","-y","-f",root/"repos"/".forge-ssh-host-key",env=env).stdout
            (root/"known-hosts").write_bytes(b"forge-test "+public)
            key,metadata=smoke.register_key(root,env,base,"owner",auth)
            other,_=smoke.register_key(root,env,base,"outsider",outsider)
            address=smoke.ssh_url(root).replace("/alice/demo.git","/owner/project.wiki.git")
            http=base+"/owner/project.wiki.git"
            client=root/"client"
            def ssh(*args,check=True,cwd=None,identity=key):
                return smoke.git(smoke.ssh_context(root,env,identity),*args,check=check,cwd=cwd)
            def git(*args):
                return smoke.git(env,*args,cwd=client)
            assert ssh("ls-remote",address,identity=other,check=False).returncode
            ssh("clone",address,client)
            git("symbolic-ref","HEAD","refs/heads/main")
            git("config","user.name","Wiki Editor")
            git("config","user.email","editor@example.invalid")
            (client/"New Page.md").write_text("from OpenSSH\n")
            git("add",".")
            git("commit","-m","First page over SSH")
            ssh("push","origin","HEAD:main",cwd=client)
            first=git("rev-parse","HEAD").stdout.decode().strip()
            api(prefix+"/wikis/New-Page",status=404)
            assert api(prefix+"/wikis/New%20Page")["content"]=="from OpenSSH\n"
            assert smoke.git(env,"ls-remote",http,"HEAD",credentials=auth).stdout.decode().split()[0]==first
            saved=api(prefix+"/wikis/New%20Page","PUT",{"content":"updated from REST\n"})
            assert saved["slug"]=="New-Page"
            ssh("pull","--ff-only",cwd=client)
            assert not (client/"New Page.md").exists()
            assert (client/"New-Page.md").read_text()=="updated from REST\n"
            stable=git("rev-parse","HEAD").stdout.decode().strip()
            api(prefix,"PUT",{"wiki_access_level":"disabled"})
            assert ssh("ls-remote",address,check=False).returncode
            api(prefix,"PUT",{"wiki_access_level":"enabled"})
            api(prefix+"/archive","POST",status=201)
            assert stable in ssh("ls-remote",address,"HEAD").stdout.decode()
            (client/"New-Page.md").write_text("after archive\n")
            git("commit","-am","Edit archived wiki")
            assert ssh("push","origin","HEAD:main",cwd=client,check=False).returncode
            assert api(prefix+"/wikis/New-Page")["content"]=="updated from REST\n"
            api(prefix+"/unarchive","POST",status=201)
            ssh("push","origin","HEAD:main",cwd=client)
            assert smoke.api(base,"/api/ssh-keys/"+str(metadata["id"]),auth,"DELETE")[0]==204
            assert ssh("ls-remote",address,check=False).returncode
            assert api(prefix+"/wikis/New-Page")["content"]=="after archive\n"
    print("PASS: SSH clone and first push, filename with spaces, Git/REST interoperability, private access, disabled wiki, archive and key revocation")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-wiki-ssh-") as tmp:
        exercise(Path(tmp))
