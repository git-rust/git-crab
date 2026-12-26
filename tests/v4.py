"""Check the documented GitLab API subset against live HTTP and Git."""
import base64
import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request


def token(credentials):
    return base64.b64decode(credentials.split(" ",1)[1]).decode().split(":",1)[1]


def request(url, credentials, method="GET", bearer=False):
    headers = {"Authorization":"Bearer "+token(credentials)} if bearer else {"PRIVATE-TOKEN":token(credentials)}
    try:
        with urllib.request.urlopen(urllib.request.Request(url,headers=headers,method=method), timeout=15) as result:
            return result.status, result.headers, result.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def check(base, owner, reader, stranger, work, env, git, gitlab_client=False):
    projects = base+"/api/v4/projects"
    encoded = projects+"/alice%2Fdemo"
    assert request(encoded,stranger)[0] == 404
    # Each branch and tag from the seed push updates last_activity_at in its own transaction.
    head = git(env, "rev-parse", "HEAD", cwd=work).stdout.decode().strip()
    tag = git(env, "rev-parse", "refs/tags/v1", cwd=work).stdout.decode().strip()
    expected = {("branch", "main", head), ("branch", "topic", head), ("tag", "v1", tag)}
    end = time.monotonic() + 15
    while True:
        status, _, data = request(encoded + "/events?action=pushed", reader)
        assert status == 200, (status, data)
        pushes = [event["push_data"] for event in json.loads(data)]
        observed = {(push["ref_type"], push["ref"], push["commit_to"]) for push in pushes}
        missing = expected - observed
        if not missing:
            break
        if time.monotonic() >= end:
            raise AssertionError(("missing seed push events", sorted(missing)))
        time.sleep(.05)
    status,_,data=request(encoded,reader,bearer=True)
    assert status==200,(status,data)
    project=json.loads(data)
    numeric=projects+"/"+str(project["id"])
    assert int(project["id"]) > 0, project["id"]
    status, _, data = request(numeric, reader)
    assert status == 200, (status, data)
    by_id = json.loads(data)
    if by_id != project:
        differences = {
            key: (project.get(key, "<missing>"), by_id.get(key, "<missing>"))
            for key in sorted(project.keys() | by_id.keys())
            if key not in project or key not in by_id or project[key] != by_id[key]
        }
        raise AssertionError(("project fields by path and by ID differ", differences))
    assert project["http_url_to_repo"]==base+"/alice/demo.git"
    assert git(env,"ls-remote",project["http_url_to_repo"],credentials=owner).returncode==0
    assert project["ssh_url_to_repo"].startswith("ssh://git@127.0.0.1:")
    assert json.loads(request(projects,stranger)[2])==[]
    assert len(json.loads(request(projects+"?membership=true",reader)[2]))==1
    assert json.loads(request(projects+"?owned=true",reader)[2])==[]
    assert request(projects+"?per_page=0",reader)[0]==400
    status,headers,data=request(projects+"?per_page=1&sort=asc",owner)
    assert status==200 and headers["X-Total"]=="2" and headers["X-Next-Page"]=="2", (status,headers,data)
    next_url=re.search(r'<([^>]+)>; rel="next"',headers["Link"]).group(1)
    other=json.loads(request(next_url,owner)[2])
    assert len(other)==1 and other[0]["id"]!=json.loads(data)[0]["id"]
    assert "recovery"==json.loads(request(projects+"?search=COVER",owner)[2])[0]["path"]
    assert request(projects+"/alice%2Frecovery/repository/tree",owner)[0]==404
    assert json.loads(request(projects+"/alice%2Frecovery/repository/branches",owner)[2])==[]
    refprefix=encoded+"/repository/"
    git(env,"push","origin","HEAD:refs/heads/qa/topic","HEAD:refs/tags/light",cwd=work,credentials=owner)
    current=git(env,"rev-parse","HEAD",cwd=work).stdout.decode().strip()
    nested=refprefix+"branches/qa%2Ftopic"
    assert request(nested,owner,"HEAD")[0]==204 and request(nested+"-absent",owner,"HEAD")[0]==404
    info=json.loads(request(nested,reader)[2])
    assert info["name"]=="qa/topic" and info["commit"]["id"]==current and not info["can_push"] and not info["default"]
    assert json.loads(request(nested,owner)[2])["can_push"]
    status,headers,data=request(refprefix+"branches?per_page=1&search=%5Eq",reader)
    assert status==200 and headers["X-Total"]=="1" and json.loads(data)==[info]
    status,headers,data=request(refprefix+"branches?per_page=1&page=1",reader)
    next_url=re.search(r'<([^>]+)>; rel="next"',headers["Link"]).group(1)
    assert json.loads(request(next_url,reader)[2])[0]["name"]!=json.loads(data)[0]["name"]
    main=json.loads(request(refprefix+"branches/main",reader)[2])
    assert main["default"] and not main["merged"]
    for name,annotated in [("v1",True),("light",False)]:
        tag=json.loads(request(refprefix+"tags/"+name,reader)[2])
        assert tag["target"]==git(env,"rev-parse",name if annotated else current,cwd=work).stdout.decode().strip()
        assert tag["commit"]["id"]==current
        assert bool(tag["created_at"])==annotated and tag["message"]==("Release" if annotated else "")
    ordered=json.loads(request(refprefix+"tags?order_by=name&sort=asc",reader)[2])
    assert [tag["name"] for tag in ordered]==["light","v1"]
    for ref in ["main","v1","qa/topic",current]:
        q=urllib.parse.urlencode({"ref":ref,"path":"docs"})
        item=json.loads(request(refprefix+"tree?"+q,reader)[2])[0]
        assert item["name"]=="тест #1.txt" and item["mode"]=="100644"
        assert item["path"]=="docs/тест #1.txt" and item["type"]=="blob"
        assert item["id"]==git(env,"rev-parse",current+":"+item["path"],cwd=work).stdout.decode().strip()
    all_files=json.loads(request(refprefix+"tree?recursive=true",reader)[2])
    assert {item["path"] for item in all_files}=={"docs","docs/тест #1.txt","README.md","sample.bin"}
    for suffix in ["tree?path=missing","tree?ref=absent","tree?path=README.md"]:
        assert request(refprefix+suffix,reader)[0]==404
    hist=refprefix+"commits"
    head=json.loads(request(hist+"/main",reader)[2])
    assert head["id"]==current and head["parent_ids"]==[] and head["message"].strip()=="First commit"
    basic, = json.loads(request(hist+"?ref_name=v1&first_parent=True",owner)[2])
    assert basic == info["commit"] and all(head[key] == value for key, value in basic.items())
    assert head["web_url"] == info["commit"]["web_url"] == base + "/alice/demo/-/commit/" + current
    assert info["web_url"] == base + "/alice/demo/-/tree/qa/topic"
    assert not info["developers_can_push"] and not info["developers_can_merge"]
    assert head["project_id"] == project["id"] and head["status"] is None and head["last_pipeline"] is None
    assert head["stats"]["additions"] > 0 and head["stats"]["deletions"] == 0
    detailed_list=json.loads(request(hist+"?with_stats=true",reader)[2])
    assert detailed_list == [basic | {"stats":head["stats"]}]
    assert json.loads(request(hist+"?with_stats=true&page=9",reader)[2]) == []
    without_stats=json.loads(request(hist+"/main?stats=false",reader)[2])
    assert "stats" not in without_stats and without_stats["id"] == current
    assert json.loads(request(hist+"?path=absent",reader)[2])==[]
    assert request(hist,stranger)[0]==404 and request(hist+"/absent",reader)[0]==404
    for path in ["README.md","docs/тест #1.txt","sample.bin"]:
        encoded_path=urllib.parse.quote(path,safe="")
        file_url=refprefix+"files/"+encoded_path
        raw=(work/path).read_bytes()
        status,headers,payload=request(file_url+"?ref=HEAD",reader)
        assert status==200,(status,payload[:200])
        file=json.loads(payload)
        assert base64.b64decode(file["content"])==raw and file["content_sha256"]==hashlib.sha256(raw).hexdigest()
        assert file["commit_id"]==file["last_commit_id"]==current and file["size"]==len(raw)
        status,headers,body=request(file_url+"?ref=v1",reader,"HEAD")
        assert status==200 and body==b"" and headers["X-Gitlab-Blob-Id"]==file["blob_id"]
        assert headers["X-Gitlab-Execute-Filemode"]=="false"
        assert request(file_url+"/raw?ref="+current,reader)[2]==raw
    assert request(refprefix+"files/docs?ref=main",reader)[0]==404
    assert request(refprefix+"files/README.md?ref=main",stranger)[0]==404
    if gitlab_client:
        import gitlab
        client=gitlab.Gitlab(base,private_token=token(reader),per_page=1)
        model=client.projects.get("alice/demo")
        assert model.id==project["id"] and model.http_url_to_repo==project["http_url_to_repo"]
        assert [p.id for p in client.projects.list(iterator=True)]==[project["id"]]
        assert {b.name for b in model.branches.list(iterator=True)}=={"main","topic","qa/topic"}
        assert model.branches.get("qa/topic").commit["id"]==current
        assert model.files.get(file_path="docs/тест #1.txt",ref="main").decode()==(work/"docs/тест #1.txt").read_bytes()
        assert model.files.raw(file_path="sample.bin",ref="v1")== (work/"sample.bin").read_bytes()
        assert model.commits.get(current).parent_ids==[] and [c.id for c in model.commits.list(iterator=True)]==[current]
        assert model.tags.get("v1").target==ordered[1]["target"]
        assert model.repository_tree(path="docs",ref="v1")[0]["path"]=="docs/тест #1.txt"
    git(env,"push","origin","--delete","qa/topic","light",cwd=work,credentials=owner)
    return project["id"]
