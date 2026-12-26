"""Exercise the operator role, admin user API, scoped tokens, expiry and revocation on real Git/PostgreSQL."""
import concurrent.futures
import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

import smoke


def request(base, url, token=None, method="GET", body=None, form=False):
    headers={}
    if token: headers["PRIVATE-TOKEN"]=token
    data=None
    if body is not None:
        if form:
            data=urllib.parse.urlencode(body,doseq=True).encode()
            headers["Content-Type"]="application/x-www-form-urlencoded"
        else:
            data=json.dumps(body).encode()
            headers["Content-Type"]="application/json"
    req=urllib.request.Request(base+url,data=data,headers=headers,method=method)
    try:
        response=urllib.request.urlopen(req,timeout=30)
    except urllib.error.HTTPError as exc:
        response=exc
    with response:
        payload=response.read()
        return response.status,json.loads(payload) if payload else None,response.headers


def exercise(root,env):
    with smoke.cluster(root,env) as dsn:
        env=env|{"DATABASE_URL":dsn}
        def cli(*args):
            return smoke.run(smoke.BINARY,*args,env=env).stdout.decode().strip()
        operator,other=[cli("create-user",name) for name in ("fixtureadmin","observer")]
        with smoke.application(root,env) as base:
            def api(*args,**kwargs):
                return request(base,*args,**kwargs)
            profile="/api/v4/user"
            users="/api/v4/users"
            tokens="/api/v4/personal_access_tokens"
            def identity(token):
                status,data,_=api(profile,token)
                assert status==200,status
                return data
            new={"username":"qa-dev","password":"Temporary-Test-Password","name":"QA Developer","email":"qa-dev@example.test","skip_confirmation":True}
            assert "is_admin" not in identity(operator)
            assert api(users,operator,"POST",new)[0]==403
            assert api(users,None,"POST",new)[0]==401
            cli("grant-instance-admin","fixtureadmin")
            assert identity(operator)["is_admin"] is True
            assert api(users,operator,"POST",new|{"admin":True})[0]==403
            assert api(users,operator,"POST",new|{"skip_confirmation":False})[0]==400
            # Native QA fabricates users as standard URL-encoded forms.
            status,user,_=api(users,operator,"POST",new|{"skip_confirmation":"true","admin":"false"},form=True)
            assert status==201,(status,user)
            assert user["name"] == new["name"] and user["is_admin"] is False
            uid=user["id"]
            assert api(users,operator,"POST",new)[0]==409
            status, managed, _ = api(f"{users}/{uid}", operator)
            assert status == 200 and managed["email"] == new["email"] and managed["is_admin"] is False
            status, public, _ = api(f"{users}/{uid}", other)
            assert status == 200 and public["id"] == uid
            assert {"email", "commit_email", "is_admin"}.isdisjoint(public)
            create=users+"/"+str(uid)+"/personal_access_tokens"
            expires=(datetime.datetime.now(datetime.timezone.utc).date()+datetime.timedelta(days=2)).isoformat()
            def mint(scopes):
                status,body,_=api(create,operator,"POST",{"name":"scopes "+",".join(scopes),"scopes[]":scopes,"expires_at":expires},form=True)
                assert status==201,(status,body)
                assert body["active"] and not body["revoked"] and body["user_id"]==uid
                return body
            assert api(create,other,"POST",{"name":"bad","scopes":["api"]})[0]==403
            assert api(create,operator,"POST",{"name":"bad","scopes":["invented"]})[0]==400
            assert api(create,operator,"POST",{"name":"old","scopes":["api"],"expires_at":"2000-01-01"})[0]==400
            full=mint(["api","write_repository"]); read_api=mint(["read_api"]); read=mint(["read_repository"]); write=mint(["write_repository"])
            account = identity(full["token"])
            assert account["name"] == new["name"]
            assert user["commit_email"] == account["commit_email"] == "qa-dev@forge.invalid"
            for current in (account, identity(read_api["token"])):
                assert current["id"] == uid and "is_admin" not in current
            assert api(profile,read["token"])[0]==403
            assert api(profile,write["token"])[0]==403
            projects="/api/v4/projects"
            body={"name":"scoped","initialize_with_readme":True,"visibility":"private"}
            assert api(projects,read_api["token"],"POST",body)[0] in (401,403)
            assert api(projects,write["token"],"POST",body)[0] in (401,403)
            status,project,_=api(projects,full["token"],"POST",body)
            assert status==201,(status,project)
            project_path = projects + "/" + str(project["id"])
            assert api(project_path,read_api["token"])[0]==200
            status, _, _ = api(project_path + "/repository/files/identity.txt", full["token"], "POST", {
                "branch": project["default_branch"], "commit_message": "Check commit identity", "content": "Identity\n",
            })
            assert status == 201, status
            url=base+"/qa-dev/scoped.git"
            def auth(token):
                return smoke.auth("qa-dev",token["token"])
            clone=root/"client"
            smoke.git(env,"clone",url,str(clone),credentials=auth(read))
            sha, author = smoke.git(env, "show", "-s", "--format=%H%n%an <%ae>", cwd=clone).stdout.decode().splitlines()
            assert author == f'{user["name"]} <{user["commit_email"]}>'
            status, patch = smoke.api(base, f"/qa-dev/scoped/-/commit/{sha}.patch", auth(full))
            assert status == 200 and ("From: " + author).encode() in patch.splitlines()
            assert smoke.git(env,"push",url,"HEAD:refs/heads/reader",cwd=clone,credentials=auth(read),check=False).returncode
            smoke.git(env,"push",url,"HEAD:refs/heads/writer",cwd=clone,credentials=auth(write))
            assert smoke.git(env,"ls-remote",url,"refs/heads/writer",credentials=auth(read)).stdout
            refs = smoke.git(env, "ls-remote", url, "refs/heads/writer", credentials=auth(read_api)).stdout
            assert refs == f"{sha}\trefs/heads/writer\n".encode()
            assert smoke.git(env, "push", url, "HEAD:refs/heads/api-reader", cwd=clone,
                             credentials=auth(read_api), check=False).returncode
            full_key = tokens + "/" + str(full["id"])
            write_key = tokens + "/" + str(write["id"])
            missing_key = tokens + "/9999999"
            for item in (full, read_api, read, write):
                status, metadata, _ = api(tokens + "/self", item["token"])
                assert status == 200 and metadata["id"] == item["id"] and metadata["scopes"] == item["scopes"]
                assert metadata["user_id"] == uid and metadata["last_used_at"] and not metadata["granular"]
                assert metadata["last_used_ips"] == ["127.0.0.1"]
                assert "token" not in metadata and "digest" not in metadata
            assert api(tokens + "/self", other)[0] == 400
            assert api(tokens + "/self")[0] == 401
            assert api(tokens, read["token"])[0] == api(full_key, read["token"])[0] == 403
            assert api(full_key, read_api["token"])[0] == 200
            assert api(full_key, read_api["token"], "DELETE")[0] == 403
            assert api(full_key, other)[0] == api(missing_key, full["token"])[0] == 401
            assert api(full_key, other, "DELETE")[0] == api(missing_key, full["token"], "DELETE")[0] == 404
            assert api(tokens + "/unexpected", full["token"])[0] == 400
            assert api(missing_key, operator)[0] == 404
            assert api(tokens + "?user_id=" + str(identity(other)["id"]), full["token"])[0] == 401

            def search(**filters):
                return api(tokens + "?" + urllib.parse.urlencode(filters), full["token"])

            names = sorted(item["name"] for item in (full, read_api, read, write))
            for page in (1, 2):
                status, rows, headers = search(user_id=uid, state="all", search="ScOpEs", sort="name_asc",
                                               page=page, per_page=2)
                assert status == 200 and [item["name"] for item in rows] == names[(page-1)*2:page*2]
                assert all(item["user_id"] == uid and "token" not in item for item in rows)
                assert headers["X-Total"] == "4" and headers["X-Total-Pages"] == "2"
                assert headers["X-Page"] == str(page) and headers["X-Next-Page"] == ("2" if page == 1 else "")
            status, empty, headers = search(expires_before=expires)
            assert status == 200 and empty == [] and headers["X-Total"] == "0" and headers["X-Total-Pages"] == "1"
            assert len(search(expires_after=expires)[1]) == 4
            assert len(search(created_before=full["created_at"])[1]) == 1
            assert len(search(created_after=full["created_at"], last_used_after="2000-01-01")[1]) == 4
            assert search(last_used_before="2000-01-01")[1] == []

            assert api(write_key, full["token"], "DELETE")[0] == 204
            assert api(write_key, full["token"], "DELETE")[0] == 204
            assert [item["id"] for item in search(state="inactive", revoked=True)[1]] == [write["id"]]
            assert smoke.git(env,"ls-remote",url,credentials=auth(write),check=False).returncode
            disposable = mint(["write_repository"])
            assert api(tokens + "/self", disposable["token"], "DELETE")[0] == 204
            assert api(tokens + "/self", disposable["token"])[0] == 401
            rotation = tokens + "/self/rotate"
            assert api(rotation, read_api["token"], "POST")[0] == 403
            assert api(rotation, other, "POST")[0] == 400
            rotate_only = mint(["self_rotate"])
            assert api(project_path, rotate_only["token"])[0] == 403
            status, new_only, _ = api(rotation, rotate_only["token"], "POST")
            assert status == 200 and new_only["scopes"] == ["self_rotate"]
            expected_default = (datetime.datetime.now(datetime.timezone.utc).date()
                                + datetime.timedelta(days=7)).isoformat()
            assert new_only["expires_at"] == expected_default
            assert api(rotation, rotate_only["token"], "POST")[0] == 401
            assert api(project_path, new_only["token"])[0] == 403
            rotatable = mint(["api"])
            distant = (datetime.datetime.now(datetime.timezone.utc).date()
                       + datetime.timedelta(days=366)).isoformat()
            assert api(rotation, rotatable["token"], "POST", {"expires_at": distant})[0] == 400
            assert api(project_path, rotatable["token"])[0] == 200
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                outcomes = list(pool.map(
                    lambda _: api(rotation, rotatable["token"], "POST", {"expires_at": expires}),
                    range(2),
                ))
            assert sorted(status for status, _, _ in outcomes) == [200, 401]
            [replacement] = [body for status, body, _ in outcomes if status == 200]
            assert replacement["id"] != rotatable["id"] and replacement["expires_at"] == expires
            assert replacement["scopes"] == rotatable["scopes"]
            assert api(project_path, rotatable["token"])[0] == 401
            assert api(project_path, replacement["token"])[0] == 200
            assert api(project_path, read_api["token"])[0] == 200
            # Owner access to a project has no effect on instance administration.
            assert api(users,full["token"],"POST",new)[0]==403
            cli("revoke-instance-admin","fixtureadmin")
            assert "is_admin" not in identity(operator)
            assert api(create,operator,"POST",{"name":"after-revoke","scopes":["api"]})[0]==403
            # Expire against the same UTC date the API uses.
            expire = "UPDATE personal_access_tokens SET expires_at=(CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date WHERE id="
            subprocess.run(["psql",dsn,"-v","ON_ERROR_STOP=1","-c",expire+str(read["id"])],env=env,check=True,capture_output=True)
            assert smoke.git(env,"ls-remote",url,credentials=auth(read),check=False).returncode
            # Repeated self-revocations stop authenticating cleanly and never deadlock.
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                statuses=list(pool.map(lambda _:api(tokens+"/self",full["token"],"DELETE")[0],range(2)))
            assert 204 in statuses and set(statuses)<= {204,401},statuses
            assert api(profile,full["token"])[0]==401
    print("PASS operator grants, administrative API, scoped Git/API access, expiry and revocation")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-instance-accounts-") as temp:
        exercise(Path(temp),os.environ.copy())
