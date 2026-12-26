"""Exercise public and private project visibility through real Git and REST on disposable Forge/CE."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import quote
import uuid

from run import api, server, smoke


def exercise(root, env, base, user, token, is_forge):
    prefix = "qa-vis-" + uuid.uuid4().hex[:10]
    env = env | {"GIT_TERMINAL_PROMPT":"0", "HOME":str(root), "GIT_CONFIG_NOSYSTEM":"1",
                 "GIT_CONFIG_GLOBAL":os.devnull}
    def create(endpoint, **options):
        code, obj = api(base, token, endpoint, "POST", options)
        assert code == 201, (endpoint, code)
        return obj

    public = create("/groups", name=prefix, path=prefix, visibility="public")
    private = create("/groups", name=prefix+"-private", path=prefix+"-private", visibility="private")
    def new_project(path, visibility, group):
        return dict(name=path, path=path, namespace_id=group["id"], visibility=visibility, initialize_with_readme=True)

    project = create("/projects", **new_project(prefix+"-open", "public", public))
    hidden = create("/projects", **new_project(prefix+"-closed", "private", public))
    constrained = create("/projects", **new_project("restricted", "public", private))
    assert all("permissions" not in created for created in (project, hidden, constrained))
    assert constrained["visibility"] == "private"
    repo = "/api/v4/projects/" + str(project["id"])
    old = project["path_with_namespace"]
    remote = base + "/" + old + ".git"
    def get(path, credentials=None):
        code, raw = smoke.api(base, path, credentials)
        assert code == 200, (path, code, raw[:80])
        return json.loads(raw)
    assert get(repo)["visibility"] == "public"
    assert get("/api/v4/projects/"+quote(old, safe=""))["id"] == project["id"]
    assert get(repo + "/repository/files/README.md?ref=main")["file_path"] == "README.md"
    branch = get(repo + "/repository/branches/main")
    assert branch["can_push"] is False
    head = branch["commit"]["id"]
    assert get(repo + "/repository/commits/"+head)["id"] == head
    assert any(f["name"]=="README.md" for f in get(repo+"/repository/tree"))
    assert {p["id"] for p in get("/api/v4/projects?search=" + prefix)} == {project["id"]}
    assert {p["id"] for p in get("/api/v4/groups/" + str(public["id"]) + "/projects")} == {project["id"]}
    assert smoke.api(base, "/api/v4/projects/" + str(hidden["id"]))[0] == 404
    local = root / "public-clone"
    smoke.git(env, "clone", remote, str(local))
    assert smoke.git(env, "rev-parse", "HEAD", cwd=local).stdout.decode().strip() == head
    assert smoke.git(env, "push", remote, "HEAD:refs/heads/no-rights", cwd=local, check=False).returncode
    closed_url = base + "/" + hidden["path_with_namespace"] + ".git"
    assert smoke.git(env, "ls-remote", closed_url, check=False).returncode
    if is_forge:
        outsider = smoke.run(smoke.BINARY, "create-user", "outsider", env=env).stdout.decode().strip()
        auth = smoke.auth("outsider", outsider)
        assert get(repo, auth)["permissions"] == {"group_access":None, "project_access":None}
        assert not smoke.git(env, "ls-remote", remote, credentials=auth).returncode
        assert smoke.git(env, "push", remote, "HEAD:refs/heads/no-rights", cwd=local, credentials=auth, check=False).returncode
        assert smoke.api(base, repo+"/repository/branches", auth, "POST", {"branch":"no-rights","ref":"main"})[0] in (403,404)
        assert smoke.api(base, repo, "Bearer invalid")[0] == 401
        host = smoke.run("ssh-keygen", "-y", "-f", root/"repos"/".forge-ssh-host-key", env=env).stdout
        (root/"known-hosts").write_bytes(b"forge-test "+host)
        key, _ = smoke.register_key(root, env, base, "outsider", auth)
        ssh = smoke.ssh_context(root, env, key)
        ssh_url = smoke.ssh_url(root).replace("alice/demo.git", old + ".git")
        assert smoke.git(ssh, "ls-remote", ssh_url, "HEAD").stdout.decode().split()[0] == head
        assert smoke.git(ssh, "push", ssh_url, "HEAD:refs/heads/no-rights", cwd=local, check=False).returncode
    status, transferred = api(base, token, "/projects/"+str(project["id"])+"/transfer", "PUT", {"namespace":private["id"]})
    assert status == 200, ("start transfer", status)
    deadline = time.monotonic() + 60
    while transferred["namespace"]["id"] != private["id"] and time.monotonic() < deadline:
        time.sleep(0.25)
        status, transferred = api(base, token, "/projects/" + str(project["id"]))
        assert status == 200, ("poll transfer", status)
    assert transferred["namespace"]["id"] == private["id"] and transferred["visibility"] == "private"
    assert smoke.api(base, repo)[0] == 404
    assert smoke.git(env, "ls-remote", remote, check=False).returncode
    new_remote = base + "/" + transferred["path_with_namespace"] + ".git"
    assert smoke.git(env, "ls-remote", new_remote, check=False).returncode
    assert smoke.git(env, "ls-remote", new_remote, "HEAD", credentials=smoke.auth(user, token)).stdout.decode().split()[0] == head


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Disposable CE instance with a group-creating QA_USERNAME and QA_TOKEN.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="public-projects-") as directory:
        root, env = Path(directory), os.environ.copy()
        with server(root, env, args.base) as target:
            exercise(root, env, *target, not args.base)
    print("PASS: public project and private neighbor, REST and Git reads, denied writes, private transfer and owner access")
