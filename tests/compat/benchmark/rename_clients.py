"""One owned process, no redirects, no hooks, no checkout or LFS filter execution."""

import http.client
from pathlib import Path
import tempfile

import ledger
import rename_data as d
import rest_client as client
import rest_local as local


def attachment():
    return (
        b'--R00BOUND\r\nContent-Disposition: form-data; name="file"; filename="image.png"\r\n'
        b"Content-Type: image/png\r\n\r\n"
        + d.IMAGE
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

    def clone(self, path, image=None):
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
            return dict(
                head=read("rev-parse", "HEAD").decode("ascii").strip(),
                content_sha256=ledger.digest(read("show", "HEAD:proof.txt")),
                pointer=read("show", "HEAD:proof.bin") == d.POINTER,
            )
