"""Claim contention, trace resume and completion, Git checkout scope and expired runner recovery."""
import concurrent.futures
import json
import os
from pathlib import Path
import io
import zipfile
import tempfile
import time
from urllib import request, error
from uuid import uuid4

import smoke


def upload_archive(base, job, key, body, query="", *, junit=False):
    boundary="archive-fixture-boundary"
    filename, mime = ("junit.xml.gz", "application/gzip") if junit else ("artifacts.zip", "application/zip")
    form=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
          f'Content-Type: {mime}\r\n\r\n').encode()+body+f"\r\n--{boundary}--\r\n".encode()
    req=request.Request(base+"/api/v4/jobs/"+str(job)+"/artifacts"+query,method="POST",data=form,
                        headers={"JOB-TOKEN":key,"Content-Type":"multipart/form-data; boundary="+boundary})
    try:
        with request.urlopen(req,timeout=10) as res:return res.status
    except error.HTTPError as ex:return ex.code


def exercise(root, env):
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        alice = smoke.run(smoke.BINARY,"create-user","alice",env=env).stdout.decode().strip()
        bob = smoke.run(smoke.BINARY,"create-user","bob",env=env).stdout.decode().strip()
        with smoke.application(root, env) as base:
            def api(path, method="GET", data=None, user=alice, status=200):
                code, raw = smoke.api(base,"/api/v4"+path,"Bearer "+user if user else None,method,data)
                assert code == status,(path,code,status)
                return json.loads(raw) if raw and raw[:1] in (b"[",b"{") else raw
            def project(name):
                return api("/projects","POST",{"name":name,"initialize_with_readme":True},status=201)
            primary, neighbour = project("primary"), project("neighbour")
            scope = "/projects/"+str(primary["id"])
            def register(project, tags, paused=False):
                return api("/user/runners","POST",{"project_id":project["id"],"runner_type":"project_type",
                    "tag_list":tags,"paused":paused,"run_untagged":False},status=201)
            active = register(primary,["linux","local"])
            wrong, paused = register(primary,["local"]), register(primary,["linux","local"],True)
            foreign = register(neighbour,["linux","local"])
            work=root/"client"
            smoke.git(env,"clone",base+"/alice/primary.git",str(work),credentials=smoke.auth("alice",alice))
            def g(*args,**kwargs):
                return smoke.git(env,*args,cwd=work,**kwargs)
            g("config","user.name","CI QA");g("config","user.email","qa@example.invalid")
            yml=work/".gitlab-ci.yml"
            yml.write_text("stages: [build, verify]\ndefault: {tags: [linux, local]}\nfirst: {stage: build, script: echo first, artifacts: {paths: [results/]}}\nnext: {stage: verify, script: echo second}\n")
            g("add",yml.name);g("commit","-m","Two stages")
            g("push","origin","HEAD",credentials=smoke.auth("alice",alice))
            sha=g("rev-parse","HEAD").stdout.decode().strip()
            def wait(fn,secs=10):
                until=time.monotonic()+secs
                while time.monotonic()<until:
                    result=fn()
                    if result:return result
                    time.sleep(.15)
                raise AssertionError("state did not converge")
            pipeline=wait(lambda:api(scope+"/pipelines?sha="+sha))[0]["id"]
            def poll(r):
                return smoke.api(base,"/api/v4/jobs/request",None,"POST",{"token":r["token"],"system_id":"s_"+uuid4().hex[:12]})
            for r in (wrong,paused,foreign):
                assert poll(r)[0]==204
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                results=list(pool.map(poll,[active]*6))
            assert sorted(r[0] for r in results)==[201,204,204,204,204,204]
            first=json.loads(next(data for code,data in results if code==201))
            assert first["job_info"]["name"]=="first" and first["git_info"]["sha"]==sha
            assert first["features"]["trace_sections"] is True
            secret=first["token"];job=str(first["id"])
            def db(query):
                return smoke.run("psql", dsn, "-AtX", "-v", "ON_ERROR_STOP=1", "-c", query,
                                 env=env).stdout.decode().strip()

            runner = f"runner_id={int(active['id'])}"
            assigned = f"system_id=(SELECT manager_system_id FROM ci_jobs WHERE id={int(job)})"

            def age_managers():
                db(f"UPDATE ci_runner_managers SET contacted_at=now()-interval '3 hours' WHERE {runner}")

            def contacted():
                return db(f"SELECT contacted_at FROM ci_runner_managers WHERE {runner} AND {assigned}")

            def recently_contacted():
                return db(f"SELECT count(*) FROM ci_runner_managers WHERE {runner} AND contacted_at>now()-interval '1 minute'")

            def finish(token,target,expected=200,output=None,*,checksum=None):
                api("/jobs/"+job,"PUT",{"token":token,"state":target,"output":output,
                    "checksum":checksum},None,expected)

            cred=smoke.auth("gitlab-ci-token",secret)
            assert smoke.git(env,"ls-remote",base+"/alice/primary.git",credentials=cred).returncode==0
            assert smoke.git(env,"ls-remote",base+"/alice/neighbour.git",credentials=cred,check=False).returncode!=0
            assert g("push","origin","HEAD:refs/heads/ci-token-write",credentials=cred,check=False).returncode!=0
            def chunk(token,start,data):
                req=request.Request(base+"/api/v4/jobs/"+job+"/trace",method="PATCH",data=data,
                    headers={"JOB-TOKEN":token,"Content-Range":f"{start}-{start+len(data)-1}","Content-Type":"text/plain"})
                try:
                    with request.urlopen(req,timeout=10) as res:return res.status,res.headers.get("Range")
                except error.HTTPError as ex:
                    return ex.code,ex.headers.get("Range")
            age_managers()
            assert api("/runners/" + str(active["id"]))["status"] == "offline"
            finish("invalid", "running", 403)
            assert chunk("invalid",0,b"a")[0]==403
            assert recently_contacted() == "0"
            finish(secret, "running")
            assert recently_contacted() == "1"
            assert api(scope+"/jobs/"+job)["runner_manager"]["status"] == "online"
            assert api("/runners/" + str(active["id"]))["status"] == "online"

            age_managers()
            gap=chunk(secret,5,b"later")
            assert gap==(416,"0-0"),gap
            assert recently_contacted() == "1"
            fresh = contacted()
            assert chunk(secret,0,b"abc")== (202,"0-3")
            assert chunk(secret,0,b"abc")== (202,"0-3")
            assert contacted() == fresh
            assert chunk(secret,2,b"cde")== (416,"0-3")
            assert chunk(secret,3,b"de")== (202,"0-5")
            assert chunk(secret,1,b"wrong")== (416,"0-5")
            path=scope+"/jobs/"+job+"/trace"
            assert api(path)==b"abcde"
            api(path,user=bob,status=404)
            memory=io.BytesIO()
            with zipfile.ZipFile(memory,"w") as archive:archive.writestr("results/one.txt","verified")
            archive_body=memory.getvalue()
            def upload(key,body):
                return upload_archive(base,job,key,body)
            age_managers()
            assert upload("invalid",archive_body)==403
            assert upload(secret,b"invalid")==400
            assert upload(secret,archive_body)==201 and upload(secret,archive_body)==201
            assert upload(secret,archive_body+b"extra")==409
            archive_path=scope+"/jobs/"+job+"/artifacts"
            assert api(archive_path)==archive_body
            api(archive_path,user=bob,status=404)
            api("/projects/"+str(neighbour["id"])+"/jobs/"+job+"/artifacts",status=404)
            assert recently_contacted() == "0"
            finish("invalid","success",403)
            finish(secret,"success",409,{"bytesize":5,"checksum":"crc32:00000000"})
            finish(secret,"success",409,checksum="crc32:00000000")
            assert poll(active)[0]==204
            finish(secret,"success",output={"bytesize":5,"checksum":"crc32:8587d865"})
            age_managers()
            finish(secret,"success");finish(secret,"failed",403)
            assert chunk(secret,5,b"x")[0]==403
            assert recently_contacted() == "0"
            assert smoke.git(env,"ls-remote",base+"/alice/primary.git",credentials=cred,check=False).returncode!=0
            code,raw=poll(active);assert code==201
            second=json.loads(raw)
            assert second["job_info"]["name"]=="next" and second["token"]!=secret
            assert second["dependencies"][0]["id"]==first["id"] and second["dependencies"][0]["token"]==second["token"]
            artifact_job = job
            def read_dependency(key):
                req=request.Request(base+"/api/v4/jobs/"+artifact_job+"/artifacts",headers={"JOB-TOKEN":key})
                try:
                    with request.urlopen(req,timeout=10) as res:return res.status,res.read()
                except error.HTTPError as ex:return ex.code,b""
            assert read_dependency(second["token"])==(200,archive_body)
            assert read_dependency(secret)[0]==403
            assert upload(secret,archive_body)==403
            second_cred = smoke.auth("gitlab-ci-token", second["token"])
            assert smoke.git(env, "ls-remote", base + "/alice/primary.git", credentials=second_cred).returncode == 0
            age_managers()
            job = str(second["id"])
            db(f"UPDATE ci_jobs SET deadline_at=now()-interval '1 second' WHERE id={int(job)}")
            finish(second["token"], "running")
            assert chunk(second["token"], 0, b"a") == (202, "0-1")
            assert recently_contacted() == "1"
            assert smoke.git(env, "ls-remote", base + "/alice/primary.git", credentials=second_cred, check=False).returncode != 0
            assert read_dependency(second["token"])[0] == 403
            age_managers()
            db(f"UPDATE ci_jobs SET deadline_at=now()-interval '301 seconds' WHERE id={int(job)}")
            finish(second["token"], "running", 403)
            assert chunk(second["token"],0,b"a")[0]==403
            assert recently_contacted() == "0"
            state_url=scope+"/pipelines/"+str(pipeline)
            wait(lambda:api(state_url)["status"]=="failed",50)
            assert poll(active)[0]==204
            assert api(path)==b"abcde" and read_dependency(second["token"])[0]==403


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-ci-protocol-") as d:exercise(Path(d),os.environ.copy())
    print("PASS: scoped Git checkout, competing managers, job heartbeats, tag and pause filtering, trace replay, checksum, stage order and final update grace")
