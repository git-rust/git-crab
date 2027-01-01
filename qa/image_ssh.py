"""Git-over-SSH contract for an isolated local image with disposable credentials."""
import base64
from contextlib import ExitStack
import http.client
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import subprocess
import tempfile
from urllib.parse import urlencode


def run(*args, **kwargs):
    return subprocess.run(args, capture_output=True, timeout=240, check=True, **kwargs).stdout


def ports():
    with socket.socket() as http_socket, socket.socket() as ssh_socket:
        http_socket.bind(("127.0.0.1", 0))
        ssh_socket.bind(("127.0.0.1", 0))
        return http_socket.getsockname()[1], ssh_socket.getsockname()[1]


class Probe:
    def __init__(self, root, http_port, ssh_port, token, password):
        self.root, self.http_port, self.ssh_port = root, http_port, ssh_port
        self.auth = "Basic " + base64.b64encode(b"imagecheck:" + token).decode()
        self.password = password
        self.pin = root / "known_hosts"

    def request(self, method, path, headers, body=None, status=200):
        connection = http.client.HTTPConnection("127.0.0.1", self.http_port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            assert response.status == status, (method, path, response.status)
            return response.read(), response.headers
        finally:
            connection.close()

    def api(self, path, method="GET", payload=None, status=200):
        body = json.dumps(payload) if payload else None
        headers = {"Authorization": self.auth, "Content-Type": "application/json"}
        data, _ = self.request(method, path, headers, body, status)
        return json.loads(data) if data else None

    def sign_in(self):
        cookies = SimpleCookie()

        def page(method, path, body=None, status=200):
            headers = {"Cookie": "; ".join(f"{k}={v.value}" for k, v in cookies.items())}
            if body:
                headers.update({"Origin": f"http://127.0.0.1:{self.http_port}",
                                "Content-Type": "application/x-www-form-urlencoded"})
            data, response = self.request(method, path, headers, body, status)
            for value in response.get_all("Set-Cookie", []):
                cookies.load(value)
            return data.decode()

        login = "/users/sign_in"
        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page("GET", login))
        assert token
        page("POST", login, urlencode({"authenticity_token": token[1], "user[login]": "imagecheck",
                                       "user[password]": self.password}), 303)
        return page

    def advertised(self, path):
        project = self.api(self.project)
        url = project["ssh_url_to_repo"]
        assert url == f"ssh://git@127.0.0.1:{self.ssh_port}/{path}.git"
        assert f'data-ssh-url="{url}"' in self.sign_in()("GET", "/" + path)
        return url

    def identity(self):
        info = self.api("/api/account")["ssh"]
        assert info["port"] == self.ssh_port
        candidate = self.root / "candidate"
        scan = run("ssh-keyscan", "-T", "5", "-t", "ed25519", "-p", str(self.ssh_port), "127.0.0.1")
        keys = [line for line in scan.splitlines() if line and not line.startswith(b"#")]
        assert len(keys) == 1
        candidate.write_bytes(keys[0] + b"\n")
        fingerprint = run("ssh-keygen", "-lf", candidate, "-E", "sha256").decode().split()[1]
        assert info["fingerprint"] == fingerprint
        if not self.pin.exists():
            candidate.rename(self.pin)
        else:
            assert candidate.read_bytes() == self.pin.read_bytes()
        return fingerprint

    def new_key(self, name, deploy=False):
        file = self.root / name
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", file)
        payload = {"title": name, "key": file.with_suffix(".pub").read_text()}
        if deploy:
            payload["can_push"] = False
        path = self.project + "/deploy_keys" if deploy else "/api/v4/user/keys"
        return self.api(path, "POST", payload, 201)["id"]

    def git(self, key, *args, pin=None, denial=None):
        ssh = ["ssh", "-F", "/dev/null", "-i", str(self.root / key), "-o", "BatchMode=yes",
               "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UserKnownHostsFile=" + str(pin or self.pin),
               "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "ConnectTimeout=5"]
        env = dict(PATH=os.environ["PATH"], HOME=str(self.root), LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
                   GIT_SSH_VARIANT="ssh", GIT_SSH_COMMAND=shlex.join(ssh), GIT_TERMINAL_PROMPT="0")
        result = subprocess.run(["git", *args], env=env, cwd=self.root, capture_output=True, timeout=60)
        action = args[2] if args[0] == "-C" else args[0]
        if denial:
            assert result.returncode and denial in result.stderr, (key, action, "expected denial", result.returncode)
        else:
            assert result.returncode == 0, (key, action, result.returncode)
        return result.stdout

    def exercise(self, sql):
        self.fingerprint = self.identity()
        groups = "/api/v4/groups"
        parent = self.api(groups, "POST", {"name": "lab", "path": "lab"}, 201)["id"]
        child = self.api(groups, "POST", {"name": "child", "path": "child", "parent_id": parent}, 201)
        project = self.api("/api/v4/projects", "POST", {
            "namespace_id": child["id"], "name": "demo", "visibility": "private",
            "initialize_with_readme": True,
        }, 201)
        self.project = f"/api/v4/projects/{project['id']}"
        self.original = self.advertised("lab/child/demo")
        self.new_key("owner")
        self.new_key("reader", deploy=True)
        deploy = self.new_key("revoked-deploy", deploy=True)
        expired_deploy = self.new_key("expired-deploy", deploy=True)
        revoked = self.new_key("revoked")
        expired = self.new_key("expired")
        wrong = self.root / "wrong"
        wrong.write_bytes(f"[127.0.0.1]:{self.ssh_port} ".encode() + (self.root / "reader.pub").read_bytes())
        self.git("owner", "ls-remote", self.original, pin=wrong, denial=b"Host key verification failed")
        for key in ["owner", "reader", "revoked", "expired", "revoked-deploy", "expired-deploy"]:
            assert b"refs/heads/main" in self.git(key, "ls-remote", self.original)
        self.git("owner", "clone", self.original, "work")
        self.git("owner", "-C", "work", "-c", "user.name=Test", "-c", "user.email=ci@example.test",
                 "commit", "--allow-empty", "-m", "SSH persistence")
        self.commit = self.git("owner", "-C", "work", "rev-parse", "HEAD").strip()
        self.git("owner", "-C", "work", "push", "origin", "HEAD:refs/heads/permitted")
        self.api(self.project + "/protected_branches", "POST",
                 {"name": "blocked", "push_access_level": 0}, 201)
        self.git("owner", "-C", "work", "push", "origin", "HEAD:refs/heads/blocked",
                 denial=b"protected branch")
        self.git("reader", "-C", "work", "push", "origin", "HEAD:refs/heads/readonly",
                 denial=b"Could not read from remote repository")
        assert not self.git("owner", "ls-remote", self.original, "refs/heads/blocked", "refs/heads/readonly")
        self.api(f"{groups}/{parent}", "PUT", {"path": "renamed"})
        self.url = self.advertised("renamed/child/demo")
        assert self.url != self.original
        assert self.git("reader", "ls-remote", self.original) == self.git("owner", "ls-remote", self.url)
        self.api(f"{self.project}/deploy_keys/{deploy}", "DELETE", status=204)
        self.api(f"/api/v4/user/keys/{revoked}", "DELETE", status=204)
        # Age previously working keys in the disposable database, without a clock race.
        for key_id in (expired, expired_deploy):
            assert sql(f"UPDATE ssh_keys SET expires_at=now()-interval '1 day' "
                       f"WHERE api_id={int(key_id)} RETURNING 1").strip() == b"1"
        self.check("renamed")

    def check(self, phase):
        assert self.identity() == self.fingerprint
        assert self.advertised("renamed/child/demo") == self.url
        self.request("GET", "/api/v4/projects/lab%2Fchild%2Fdemo", {"Authorization": self.auth}, status=301)
        self.git("owner", "ls-remote", self.url, pin=self.root / "wrong", denial=b"Host key verification failed")
        for url in (self.original, self.url):
            for key in ["revoked", "expired", "revoked-deploy", "expired-deploy"]:
                self.git(key, "ls-remote", url, denial=b"Permission denied")
            for key in ("owner", "reader"):
                self.git(key, "-C", "work", "fetch", url, "refs/heads/permitted")
                assert self.git(key, "-C", "work", "rev-parse", "FETCH_HEAD").strip() == self.commit
            assert not self.git("owner", "ls-remote", url, "refs/heads/blocked", "refs/heads/readonly")
        if phase == "restored":
            # An existing clone already has the object. Retrieve it into a fresh client as well.
            self.git("reader", "clone", "--single-branch", "--branch", "permitted", self.url, "recovered")
            assert self.git("reader", "-C", "recovered", "rev-parse", "HEAD").strip() == self.commit
            self.git("reader", "-C", "recovered", "fsck", "--full")
        print(phase, self.url, self.fingerprint, self.commit.decode("ascii"), flush=True)


def image_test(root):
    http_port, ssh_port = ports()
    image = os.environ["GITCRAB_IMAGE"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "GITCRAB_"))}
    env.update(GITCRAB_IMAGE=image, GITCRAB_DB_PASSWORD=secrets.token_hex(32),
               GITCRAB_HTTP_PORT=str(http_port), GITCRAB_SSH_PORT=str(ssh_port))
    name = "gitcrab-ssh-" + secrets.token_hex(10)
    snapshot = name + "-backup"
    restored = "/var/lib/forge/repositories/restored"
    override = root / "restore.json"
    override.write_text(json.dumps({"services": {"app": {"environment": {"FORGE_REPOS": restored}}}}))

    def compose(project, *options):
        def command(*args, **kwargs):
            return run("docker", "compose", "--project-directory", ".", "--env-file", "/dev/null", "-p", project,
                       "-f", "deploy/compose/hub.yaml", "-f", "deploy/compose/hub-ssh.yaml",
                       *options, *args, env=env, **kwargs)
        return command

    def bindings(project):
        def published(service):
            container = project("ps", "-q", service).decode().strip()
            ports = run("docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}", container)
            return {name: rules for name, rules in json.loads(ports).items() if rules}

        assert not published("db")
        assert published("app") == {
            "3030/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(http_port)}],
            "2222/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(ssh_port)}],
        }

    source = compose(name)
    target = compose(name + "-restore", "-f", override)
    up = ("up", "-d", "--no-build", "--wait", "--wait-timeout", "180")
    once = ("run", "--rm", "-T", "--no-deps", "-v")
    down = ("down", "--volumes", "--timeout", "10")
    with ExitStack() as cleanup:
        run("docker", "volume", "create", snapshot)
        cleanup.callback(run, "docker", "volume", "rm", snapshot)
        cleanup.callback(source, *down)
        source(*up)
        bindings(source)
        token = source("exec", "-T", "app", "gitcrab", "create-user", "imagecheck").strip()
        password = secrets.token_hex(24)
        source("exec", "-T", "app", "gitcrab", "set-password", "imagecheck",
               input=(password + "\n").encode())
        probe = Probe(root, http_port, ssh_port, token, password)
        probe.exercise(lambda sql: source("exec", "-T", "db", "psql", "-XqAt", "-U", "gitcrab",
                                          "-v", "ON_ERROR_STOP=1", "-c", sql))
        previous = source("ps", "-q", "app").strip()
        source(*up, "--no-deps", "--force-recreate", "app")
        assert previous and previous != source("ps", "-q", "app").strip()
        bindings(source)
        probe.check("replaced")

        # Stop writers. Only the read-only backup crosses to the new project.
        source("stop", "app")
        run("docker", "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "chown",
            "-v", snapshot + ":/backup", image, "10001", "/backup")
        source(*once, snapshot + ":/backup", "app", "backup", "--destination", "/backup/snapshot")
        source("down")
        cleanup.callback(target, *down)
        target(*up, "db")
        target(*once, snapshot + ":/backup:ro", "app", "restore", "--source", "/backup/snapshot",
               "--repos", restored)
        target(*up)
        bindings(target)
        probe.check("restored")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run image checks with assertions enabled")
    with tempfile.TemporaryDirectory(prefix="gitcrab-ssh-") as directory:
        image_test(Path(directory))
