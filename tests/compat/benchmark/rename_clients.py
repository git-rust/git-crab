"""One owned process, no redirects, no hooks, no checkout or LFS filter execution."""

import http.client
from pathlib import Path
import socket
import tempfile

import ledger
import rename_data as d
import rest_client as client
import rest_local as local


def attachment(image=d.IMAGE):
    return (
        b'--R00BOUND\r\nContent-Disposition: form-data; name="file"; filename="image.png"\r\n'
        b"Content-Type: image/png\r\n\r\n"
        + image
        + b'\r\n--R00BOUND\r\nContent-Disposition: form-data; name="branch"\r\n\r\nmain\r\n--R00BOUND--\r\n'
    )


class Client:
    def __init__(self, origin, tokens, root):
        self.origin = origin
        self.base = origin.base
        self.tokens = tokens
        self.root = root

    def request(self, method, path, actor="owner", data=None, media=None, git=False):
        ledger.require(
            path.startswith("/")
            and not path.startswith("//")
            and ".." not in path
            and "#" not in path,
            "local path required",
        )
        token = self.tokens[actor]
        headers = (
            {"Authorization": local.smoke.auth(local.NAMES[actor], token)}
            if git
            else {"PRIVATE-TOKEN": token}
        )
        if isinstance(data, dict):
            data = ledger.encode(data)
        if data is not None:
            headers["Content-Type"] = media or "application/json"
        connection = http.client.HTTPConnection(
            "127.0.0.1", client.endpoint(self.origin), timeout=15
        )
        try:
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            raw = response.read(client.BOUND + 1)
            ledger.require(len(raw) <= client.BOUND, "large response")
            try:
                body = ledger.decode(raw)
            except ValueError:
                body = None
            return dict(
                status=response.status,
                body=body,
                raw=raw,
                type=response.getheader("content-type"),
                location=response.getheader("location"),
            )
        finally:
            connection.close()

    def disconnect_transfer(self, pid, namespace):
        ledger.require(d.positive(pid) and d.positive(namespace), "numeric transfer IDs required")
        port = client.endpoint(self.origin)
        headers = {"PRIVATE-TOKEN": self.tokens["owner"], "Content-Type": "application/json"}
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request("PUT", f"/api/v4/projects/{pid}/transfer", ledger.encode({"namespace": namespace}), headers)
            # Wait until the server starts responding, then abandon the unread HTTP response.
            ledger.require(conn.sock.recv(1, socket.MSG_PEEK) == b"H", "missing response start")
        finally:
            conn.close()

    def push(self):
        path = self.root / "repo"
        path.mkdir()
        git = local.git_ops
        env = git._environment(path)
        git._local(path, env, "init", "--template=", "-b", "main")
        git._local(path, env, "commit", "--allow-empty", "-m", "Initial [skip ci]")
        local.remote(
            self.origin,
            self.tokens["owner"],
            path,
            "push",
            self.base + "/" + d.OLD + ".git",
            "main",
        )
        start = git._local(path, env, "rev-parse", "HEAD").decode("ascii").strip()
        ledger.hexadecimal(start, 40)
        for key, value in d.FILES.items():
            (path / key).write_bytes(value)
        git._local(path, env, "add", ".")
        git._local(path, env, "commit", "-m", "Inert tasks")
        local.remote(
            self.origin,
            self.tokens["owner"],
            path,
            "push",
            self.base + "/" + d.OLD + ".git",
            "main",
        )
        commit = git._local(path, env, "rev-parse", "HEAD").decode("ascii").strip()
        ledger.hexadecimal(commit, 40)
        return start, commit

    def fetch_lfs(self, repo, env, path, wrong_lfs, *, blob=d.BLOB):
        git = local.git_ops
        ledger.require(
            path in (*d.PATHS, d.FORK) and (not wrong_lfs or path == d.FORK),
            "unknown LFS repository",
        )
        remote = git._local(repo, env, "remote", "get-url", "origin").decode().strip()
        ledger.require(remote == git._remote(self.base, path), "unexpected clone origin")
        target = git._remote(self.base, d.FINAL if wrong_lfs else path) + "/info/lfs"
        # The negative control changes one fetch without rewriting the clone's origin.
        config = ("-c", "lfs.url=" + target) if wrong_lfs else ()
        settings = git._local(repo, env, *config, "lfs", "env").decode().splitlines()
        endpoints = [
            line.split()[0].removeprefix("Endpoint=")
            for line in settings
            if line.startswith("Endpoint=")
        ]
        ledger.require(endpoints == [target], "unexpected LFS endpoint")
        selected = endpoints[0].removeprefix(self.base + "/").removesuffix(".git/info/lfs")

        oid = ledger.digest(blob)
        obj = repo / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
        ledger.require(not obj.exists() and not obj.is_symlink(), "warm LFS object")
        helper = (
            '!f() { if [ "$1" = get ]; then printf "username=%s\\npassword=%s\\n" '
            '"$LFS_USER" "$LFS_TOKEN"; fi; }; f'
        )
        credentials = dict(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"credential.{self.base}.helper",
            GIT_CONFIG_VALUE_0=helper,
            LFS_USER=local.OWNER,
            LFS_TOKEN=self.tokens["owner"],
            GIT_ALLOW_PROTOCOL="http",
        )
        client.endpoint(self.origin)
        fetch = git._git(repo, env | credentials, *config, "lfs", "fetch", "origin", "HEAD")
        result = dict(
            repository=selected, fetch=fetch.returncode, fsck=None, size=None, sha256=None
        )
        if fetch.returncode == 0 and not obj.is_symlink() and obj.is_file():
            result["size"] = obj.stat().st_size
            if result["size"] == len(blob):
                result["sha256"] = ledger.digest(obj.read_bytes())
            result["fsck"] = git._git(repo, env, "lfs", "fsck", "--objects", "HEAD").returncode
        return result

    def clone(self, path, image=None, *, lfs_head=None, wrong_lfs=False, lfs_blob=d.BLOB):
        ledger.require(
            path in (*d.PATHS, d.FORK) and (image is None or d.upload_path(image)),
            "unknown repository",
        )
        client.endpoint(self.origin)
        git = local.git_ops
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            root = Path(tmp)
            env = git._environment(root)
            url = self.base + "/" + path + (".wiki.git" if image else ".git")
            result = git._git(
                root,
                env | git._auth(local.OWNER, self.tokens["owner"]),
                "clone",
                "--template=",
                "--no-checkout",
                url,
                "copy",
            )
            if result.returncode:
                return {}

            def read(*args):
                value = git._git(root / "copy", env, *args)
                return value.stdout if value.returncode == 0 else b""

            if image:
                return dict(sha256=ledger.digest(read("show", "HEAD:" + image)), path=image)
            snapshot = dict(
                head=read("rev-parse", "HEAD").decode("ascii").strip(),
                content_sha256=ledger.digest(read("show", "HEAD:proof.txt")),
                pointer=read("show", "HEAD:proof.bin") == d.pointer(lfs_blob),
            )
            if lfs_head is not None and snapshot["head"] == lfs_head and snapshot["pointer"]:
                snapshot["lfs"] = self.fetch_lfs(root / "copy", env, path, wrong_lfs, blob=lfs_blob)
            return snapshot
