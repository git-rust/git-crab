"""Use ordinary HTTP and SSH pushes to open and edit reviews and retain their identity after recovery."""
import json
import os
from pathlib import Path
import tempfile

import smoke


def exercise(root):
    env=os.environ.copy()
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ("owner","writer")}
        def sql(query):
            return smoke.run("psql","-XAt",db,"-v","ON_ERROR_STOP=1","-c",query,env=env).stdout.decode().strip()
        def api(base,path,method="GET",body=None,status=200):
            code,data=smoke.api(base,"/api/v4"+path,"Bearer "+tokens["owner"],method,body)
            assert code==status,(path,code,status)
            return json.loads(data) if data else None
        with smoke.application(root,env) as base:
            project=api(base,"/projects","POST",{"name":"options","initialize_with_readme":True},201)
            scope="/projects/"+str(project["id"])
            cred=smoke.auth("owner",tokens["owner"])
            assert smoke.api(base,"/api/projects/owner/options/members/writer",cred,"PUT",{"role":"writer"})[0]==204
            key,_=smoke.register_key(root,env,base,"writer",smoke.auth("writer",tokens["writer"]))
            hostkey=smoke.run("ssh-keygen","-y","-f",root/"repos/.forge-ssh-host-key",env=env).stdout
            (root/"known-hosts").write_bytes(b"forge-test "+hostkey)
            work=root/"checkout"
            url=project["http_url_to_repo"]
            smoke.git(env,"clone",url,work,credentials=cred)
            def commit(text):
                (work/"change").write_text(text)
                smoke.git(env,"add","change",cwd=work)
                smoke.git(env,"-c","user.name=Tester","-c","user.email=t@example.invalid","commit","-m",text,cwd=work)
                return smoke.git(env,"rev-parse","HEAD",cwd=work).stdout.decode().strip()
            def push(ref,*opts,user="writer",ssh=False):
                args=[s for opt in opts for s in ("-o",opt)]
                if ssh:
                    smoke.git(smoke.ssh_context(root,env,key),"push",*args,project["ssh_url_to_repo"],ref,cwd=work)
                else:
                    smoke.git(env,"push",*args,url,ref,cwd=work,credentials=smoke.auth(user,tokens[user]))
            tip=commit("Add option coverage")
            push("HEAD:topic","merge_request.create","merge_request.title=Reviewed over HTTP","merge_request.label=Backend","merge_request.label=Issue triage","merge_request.description=First\\nSecond","merge_request.remove_source_branch")
            url_mrs=scope+"/merge_requests"
            initial=api(base,url_mrs)
            assert len(initial)==1 and initial[0]["author"]["username"]=="writer"
            mr=initial[0]
            assert mr["description"]=="First\nSecond" and mr["title"]=="Reviewed over HTTP"
            assert mr["target_branch"]=="main" and sorted(mr["labels"])==["Backend","Issue triage"]
            assert mr["assignee"]["username"]=="writer"
            details=url_mrs+"/"+str(mr["iid"])
            assert api(base,details)["detailed_merge_status"]=="mergeable"
            api(base,details,"PUT",{"title":"Draft: Check state"})
            assert api(base,details)["detailed_merge_status"]=="draft_status"
            api(base,details,"PUT",{"title":"Reviewed over HTTP"})
            second=commit("Update review from SSH")
            push("HEAD:topic","mr.title=Updated over SSH","mr.unlabel=Backend","mr.label=Ready",ssh=True)
            row=api(base,url_mrs)[0]
            assert row["iid"]==mr["iid"] and row["title"]=="Updated over SSH" and sorted(row["labels"])==["Issue triage","Ready"]
            # Invalid target leaves the underlying Git push and the previous MR intact.
            third=commit("Request a missing target")
            push("HEAD:topic","merge_request.target=absent","merge_request.title=Invalid edit")
            assert api(base,url_mrs)[0]["title"]==row["title"]
            assert api(base,scope+"/repository/branches/topic")["commit"]["id"]==third
            # A second developer may push to an open source but may not edit another author's MR.
            api(base,scope+"/repository/branches","POST",{"branch":"owner-topic","ref":"main"},201)
            commit("Owned review")
            push("HEAD:owner-topic","mr.create","mr.title=Owner review",user="owner")
            owner_review=next(r for r in api(base,url_mrs) if r["title"]=="Owner review")
            commit("Developer push")
            push("HEAD:owner-topic","mr.title=Unauthorized edit",ssh=True)
            assert api(base,url_mrs+"/"+str(owner_review["iid"]))["title"]=="Owner review"
            project_uuid=sql("SELECT storage_id FROM projects WHERE path='options'")
            # Use a real recorded event, and replay a copy after shutdown to model loss of the filesystem acknowledgment.
            raw=sql("SELECT json_build_object('id',receipt,'actor',actor,'at',created_at,'branch',branch,'default',false,'before',old_oid,'after',new_oid,'base',old_oid) FROM push_events WHERE branch='topic' AND new_oid='"+second+"'")
            replay=json.loads(raw)
            replay["merge_request"]={"create":True,"title":"Replayed stale title","description":None,"target":None,"target_project":None,"draft":None,"remove_source_branch":None,"squash":None,"labels":[],"unlabel":[]}
            directory=root/"repos"/(project_uuid+".git")/"forge-pending-pushes"
            assert not (directory/replay["id"]).exists()
        (directory/replay["id"]).write_text(json.dumps(replay))
        with smoke.application(root,env) as base:
            assert not (directory/replay["id"]).exists()
            rows=api(base,url_mrs)
            assert len(rows)==2
            assert next(r for r in rows if r["iid"]==mr["iid"])["title"]=="Updated over SSH"
            assert tip!=second!=third
    print("PASS: actual HTTP and SSH push options, labels and author, invalid target leaves push intact, edit rights and durable duplicate delivery")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="mr-push-") as tmp:
        exercise(Path(tmp))
