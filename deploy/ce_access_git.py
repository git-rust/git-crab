"""Git and LFS controls for the fixed, loopback-only CE access rehearsal."""
from base64 import b64decode
from hashlib import sha256
from http.client import HTTPConnection
import json
import re
from urllib.parse import urlsplit

from ce_lab import require

ROUTE = "migration/nested/archive"
PATTERN = "locked-*"
ASSET = b"Synthetic private LFS bytes\x00\n" * 128
OID = sha256(ASSET).hexdigest()
POINTER = f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize {len(ASSET)}\n"
MEDIA = "application/vnd.git-lfs+json"


def seed_lfs(directory, env, base, owner):
    """Upload with git-lfs. Only the pointer goes into the tag pipeline's commit."""
    from lfs import fixture_credentials
    from run import smoke

    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base))
    work = directory / "lfs-client"
    work.mkdir()
    client = fixture_credentials(work, env) | {"FORGE_FIXTURE_USER": "accessowner", "FORGE_FIXTURE_TOKEN": owner}

    def git(*args):
        return smoke.git(client, "-c", "http.followRedirects=false", *args, cwd=work).stdout

    git("init", "--template=", "-b", "main")
    git("remote", "add", "origin", base + "/" + ROUTE + ".git")
    git("lfs", "install", "--local")
    git("lfs", "track", "*.bin")
    (work / "asset.bin").write_bytes(ASSET)
    git("add", ".gitattributes", "asset.bin")
    require(git("show", ":asset.bin").decode() == POINTER)
    git("lfs", "push", "--object-id", "origin", OID)
    return [{"action": "create", "file_path": path, "content": git("show", ":" + path).decode()}
            for path in (".gitattributes", "asset.bin")]


def binary_form(status, data, expected):
    if status == 200:
        require(data == expected)
        return "bytes"
    require(status in (401, 403, 404) and expected not in data and expected[:32] not in data)
    return "denied"


def lfs_request(base, path, auth, batch=False):
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base))
    headers = {"Accept": MEDIA if batch else "application/octet-stream"}
    if auth:
        headers["Authorization"] = auth
    body = None
    if batch:
        headers["Content-Type"] = MEDIA
        body = json.dumps({"operation": "download", "transfers": ["basic"],
                           "objects": [{"oid": OID, "size": len(ASSET)}]}).encode()
    client = HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=30)
    try:
        client.request("POST" if batch else "GET", path, body, headers)
        reply = client.getresponse()
        data = reply.read(65537)
        require(len(data) <= 65536)
        return reply.status, data
    finally:
        client.close()


def ce_lfs_user(auth):
    require(isinstance(auth, str) and auth.startswith("Basic "))
    name, _, token = b64decode(auth[6:], validate=True).partition(b":")
    require(name in (b"accessowner", b"accessdeveloper") and token and all(32 < byte < 127 for byte in token))
    return name


def download_path(base, auth, *, ce=False):
    status, data = lfs_request(base, "/" + ROUTE + ".git/info/lfs/objects/batch", auth, batch=True)
    require(status == 200)
    entry, = json.loads(data)["objects"]
    require(entry["oid"] == OID and entry["size"] == len(ASSET) and "error" not in entry)
    action = entry["actions"]["download"]
    url = urlsplit(action["href"])
    require(url.scheme + "://" + url.netloc == base and not url.query and not url.fragment)
    require(url.path in (f"/{ROUTE}.git/{segment}/objects/{OID}" for segment in ("gitlab-lfs", "info/lfs")))
    # CE issues a temporary Basic credential for the caller. Discard it.
    # Every reader uses its own credentials against this same unsigned path.
    headers = action.get("header", {})
    if headers not in ({}, {"Authorization": auth}):
        require(ce and isinstance(headers, dict) and set(headers) == {"Authorization"}
                and ce_lfs_user(headers["Authorization"]) == ce_lfs_user(auth))
    return url.path


def save_asset(directory, data):
    require(sha256(data).hexdigest() == OID and data == ASSET)
    folder = directory / "lfs" / OID[:2] / OID[2:4]
    folder.mkdir(parents=True)
    (folder / OID).write_bytes(data)


def check_rule(rule, field):
    require(rule["name"] == PATTERN and not rule.get("inherited") and not rule.get("allow_force_push"))
    level, = rule[field]
    require(level["access_level"] == 40 and all(level.get(key) is None for key in
            ("user_id", "group_id", "deploy_key_id", "member_role_id")))


def push_form(reply):
    if reply.returncode == 0:
        return "refs"
    message = reply.stderr.lower()
    require(reply.returncode in (1, 128) and b"protected branch" in message)
    return "denied"


def tag_form(status, data, name, sha):
    if status == 201:
        tag = json.loads(data)
        require(tag["name"] == name and tag["commit"]["id"] == sha)
        return "object"
    require(status == 403 or (status == 400 and b"protected" in data.lower()))
    return "denied"


def key_material(public):
    fields = public.split()
    require(len(fields) >= 2 and fields[0] == "ssh-ed25519" and re.fullmatch(r"[a-zA-Z0-9+/]{68}", fields[1]))
    return " ".join(fields[:2])


def source_ssh(directory, env, private, cid):
    from ce_lab import run

    require(re.fullmatch("[a-f0-9]{64}", cid))
    # Pin a public host key from the verified CE container, never a network scan.
    for path in ("/etc/gitlab/ssh_host_ed25519_key.pub", "/etc/ssh/ssh_host_ed25519_key.pub"):
        try:
            public = run("docker", "exec", cid, "cat", path)
            break
        except ValueError:
            continue
    else:
        raise ValueError("isolated SSH host identity unavailable")
    return ssh_client(directory, env, int(private["FORGE_TEST_CE_SSH_PORT"]), public)


def target_ssh(directory, root, env, route=ROUTE):
    from ce_lab import run

    port, = re.findall(r"^SSH listening on 127\.0\.0\.1:(\d+) ", (root / "app.log").read_text(), re.M)
    public = run("ssh-keygen", "-y", "-f", root / "repos/.forge-ssh-host-key", env=env)
    return ssh_client(directory, env, int(port), public, route)


def ssh_client(directory, env, port, public, route=ROUTE):
    from run import smoke

    require(0 < port < 65536 and route in (ROUTE, "landing/archive"))
    (directory / "known-hosts").write_text("forge-test " + key_material(public) + "\n")
    clean = {key: env[key] for key in ("PATH", "HOME", "LANG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
    ssh = smoke.ssh_context(directory, clean, directory / "readonly")
    ssh["GIT_SSH_COMMAND"] += " -o HostKeyAlgorithms=ssh-ed25519 -o ConnectTimeout=10"
    url = f"ssh://git@127.0.0.1:{port}/{route}.git"

    def git(command, spec):
        return smoke.git(ssh, command, url, spec, cwd=directory / "mirror.git", check=False)

    return git


def key_receipt(report, source_id, action):
    row, = report["keys"]
    require(report[action] == 1 and row["action"] == action and row["source_id"] == source_id
            and sum(report[key] for key in ("imported", "matched", "removed", "locally_modified")) == 1)
    if action != "removed":
        require(type(row["target_id"]) is int and row["target_id"] > 0)
    return row["target_id"]


def ssh_form(reply, sha, writing=False):
    if reply.returncode == 0:
        require(writing or reply.stdout == f"{sha}\trefs/heads/main\n".encode())
        return "refs"
    message = reply.stderr.lower()
    require(reply.returncode in (1, 128) and not reply.stdout)
    require(not any(marker in message for marker in (b"host key verification failed", b"connection refused",
            b"no matching", b"timed out", b"could not resolve", b"reset by peer", b"connection closed")))
    # GitLab::GitAccess reports deploy_key_upload only for receive-pack.
    denied_push = writing and b"this deploy key does not have write access to this project." in message
    require(denied_push or any(marker in message for marker in (
        b"permission denied", b"not allowed", b"read-only", b"exec request failed", b"not found")))
    return "denied"
