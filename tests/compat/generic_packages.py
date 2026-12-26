"""Compare the generic package registry using raw HTTP, immutable file IDs and two official Runner jobs."""
import argparse
import hashlib
import json
import secrets
import subprocess
import time
from urllib import error, request
from uuid import uuid4

from run import api, disposable_server


def registry_request(base, path, token=None, method="GET", data=None, *, content_type="application/octet-stream"):
    headers = {"PRIVATE-TOKEN": token} if token is not None else {}
    if data is not None:
        headers["Content-Type"] = content_type
    req = request.Request(base + "/api/v4" + path, method=method, headers=headers, data=data)
    try:
        with request.urlopen(req, timeout=20) as response:
            return response.status, response.headers, response.read()
    except error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def wait_for(check):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.25)
    raise TimeoutError("Expected registry or pipeline state was not reached")


def exercise(root, env, base, token):
    tag = "registry-" + uuid4().hex[:12]

    def call(path, method="GET", data=None, expected=200):
        status, value = api(base, token, path, method, data)
        assert status == expected, (method, path, status, expected)
        return value

    project = call("/projects", "POST", {"name": tag, "initialize_with_readme": True}, 201)
    scope = "/projects/" + str(project["id"])
    packages = scope + "/packages"

    def raw(path, method="GET", data=None, authenticated=True):
        return registry_request(base, path, token if authenticated else None, method, data)

    prefix = packages + "/generic/tools/1.2"
    payloads = [secrets.token_bytes(8193), secrets.token_bytes(2027)]
    for index, data in enumerate(payloads):
        path = prefix + "/file.bin" + ("?select=package_file" if index else "")
        status, _, body = raw(path, "PUT", data)
        assert status == (200 if index else 201), (path, status)
        if index:
            selected = json.loads(body)
            assert selected["file_sha256"] == hashlib.sha256(data).hexdigest()
            assert selected["size"] == len(data)
    status, headers, body = raw(prefix + "/file.bin")
    assert status == 200 and body == payloads[1]
    assert headers["X-Checksum-Sha256"] == hashlib.sha256(body).hexdigest()
    assert raw(prefix + "/file.bin", authenticated=False)[0] in (401, 403, 404)
    assert raw(prefix + "/sub/second.bin", "PUT", b"nested")[0] == 201
    assert raw(prefix + "/sub/second.bin")[2] == b"nested"
    assert raw(packages + "/generic/tools/2.0/file.txt", "PUT", b"new version")[0] == 201
    assert raw(packages + "/generic/secret/1/file?status=hidden", "PUT", b"hidden")[0] == 201
    assert len(call(packages + "?package_type=generic&package_name=tools")) == 2
    assert call(packages + "?status=hidden")[0]["name"] == "secret"
    assert raw(packages + "/generic/secret/1/file")[2] == b"hidden"
    result = call(packages + "?package_version=1.2")
    assert len(result) == 1 and result[0]["name"] == "tools"
    package = packages + "/" + str(result[0]["id"])
    assert [r["version"] for r in call(package)["versions"]] == ["2.0"]
    assert call(packages + "?package_type=npm") == []
    status, headers, body = raw(package + "/package_files?per_page=1&page=2")
    assert status == 200 and int(headers["X-Total"]) == 3
    assert json.loads(body)[0]["id"] == selected["id"]
    files = call(package + "/package_files")
    assert [r["file_name"] for r in files] == ["file.bin", "file.bin", "sub%2Fsecond.bin"]
    for row, data in zip(files, [*payloads, b"nested"], strict=True):
        by_id = package + "/package_files/" + str(row["id"])
        status, _, body = raw(by_id + "/download")
        assert status == 200 and body == data
        assert row["file_sha256"] == hashlib.sha256(body).hexdigest()

    url = '"$CI_API_V4_URL/projects/$CI_PROJECT_ID/packages/generic/job-result/3/file.bin"'
    config = "\n".join([
        "stages: [upload, download]", "default: {tags: [" + tag + "]}",
        "upload:", "  stage: upload", "  script:",
        "    - 'curl --fail --silent --show-error --header \"JOB-TOKEN: $CI_JOB_TOKEN\" --upload-file fixture.bin " + url + "'",
        "download:", "  stage: download", "  script:",
        "    - 'wget -q --header=\"JOB-TOKEN: $CI_JOB_TOKEN\" " + url + " -O fetched.bin'",
        "    - cmp fixture.bin fetched.bin",
    ])
    deterministic = secrets.token_hex(2048)
    commit = call(scope + "/repository/commits", "POST", {
        "branch":"pipeline", "start_branch":"main", "commit_message":"Publish and fetch a generic package",
        "actions":[{"action":"create","file_path":".gitlab-ci.yml","content":config},
                   {"action":"create","file_path":"fixture.bin","content":deterministic}]}, 201)
    pipe = wait_for(lambda: call(scope + "/pipelines?sha=" + commit["id"]))[0]
    registered = call("/user/runners", "POST", {"project_id":project["id"], "runner_type":"project_type",
                            "tag_list":[tag],"run_untagged":False}, 201)
    try:
        runner_env = {"PATH":env["PATH"], "HOME":str(root), "LANG":"C.UTF-8", "CI_SERVER_URL":base,
                      "CONFIG_FILE":str(root/"runner.toml"), "RUNNER_BUILDS_DIR":str(root/"builds"),
                      "RUNNER_CACHE_DIR":str(root/"cache")}
        for arguments, credentials in [
                (["register","--non-interactive","--executor","shell","--name","registry"], {"CI_SERVER_TOKEN": registered["token"]}),
                (["run-single","-r","registry","--max-builds","2","--wait-timeout","30"], {})]:
            proc = subprocess.run([env["GITLAB_RUNNER"],*arguments], cwd=root, env=runner_env|credentials,
                                  capture_output=True, timeout=100)
            assert proc.returncode == 0, (arguments[0], proc.returncode)
        path = scope + "/pipelines/" + str(pipe["id"])
        job_states = {j["name"]:j["status"] for j in call(path + "/jobs")}
        assert job_states == {"upload":"success","download":"success"}, job_states
        wait_for(lambda: call(path)["status"] == "success")
        assert raw(packages + "/generic/job-result/3/file.bin")[2] == deterministic.encode()
        published=call(packages+"?package_name=job-result")[0]
        assert published["pipeline"]["id"]==pipe["id"] and published["pipeline"]["sha"]==commit["id"]
        assert published["pipeline"]["user"]["username"] and published["pipelines"]==[]
        file=call(packages+"/"+str(published["id"])+"/package_files")[0]
        assert [p["id"] for p in file["pipelines"]]==[pipe["id"]]
    finally:
        call("/runners/" + str(registered["id"]), "DELETE", expected=204)
    assert raw(package+"/package_files/"+str(files[1]["id"]),"DELETE")[0] == 204
    wait_for(lambda: raw(prefix+"/file.bin")[2] == payloads[0])
    call(package, "DELETE", expected=204)
    wait_for(lambda: raw(prefix+"/file.bin")[0] == 404)
    assert raw(packages+"/generic/tools/2.0/file.txt")[2] == b"new version"
    print("PASS: binary uploads and SHA-256, duplicates, immutable IDs, nested files, versions, hidden and private access, pagination and deletes")
    print("PASS: stock shell Runner published with curl, fetched with wget using a new CI_JOB_TOKEN, and compared the real Git checkout")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    args = parser.parse_args()
    with disposable_server(args.base, prefix='generic-registry-') as (root, env, base, user, token):
        exercise(root, env, base, token)
