"""Private loopback relay and one freshly provisioned, pinned CE per context."""

from contextlib import contextmanager, nullcontext
from http.client import HTTPConnection
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import secrets
from select import select
import socket
import socketserver
import subprocess
import tempfile
import threading

PIN = "gitlab/gitlab-ce:19.6.2-ce.0@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba"
IMAGE = "sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"
VERSION = ("19.6.2", "1d622aeef06")


def require(ok):
    if not ok:
        raise ValueError("isolated rehearsal check failed")


def qa_browser(bundle):
    name = os.environ.get("QA_BROWSER", "chrome")
    require(name in ("chrome", "firefox"))
    driver = "chromedriver" if name == "chrome" else "geckodriver"
    path = bundle / driver
    require(path.is_absolute() and path.is_file() and os.access(path, os.X_OK))
    if name == "chrome":
        return {"QA_BROWSER": name}  # Keep offline Selenium Manager discovery on PATH.
    return {"QA_BROWSER": name, "SE_GECKODRIVER": str(path)}


def run(*args, data=None, env=None, timeout=120):
    result = subprocess.run(args, input=data, capture_output=True, timeout=timeout, env=env)
    require(result.returncode == 0)
    return result.stdout.decode()


class Relay(socketserver.BaseRequestHandler):
    """Linux bridge access from the host only. The internal lab publishes no ports."""

    def handle(self):
        with socket.create_connection(self.server.target, timeout=15) as upstream:
            peers = {upstream: self.request, self.request: upstream}
            while peers:
                readable, _, _ = select(list(peers), [], [], 90)
                if not readable:
                    return
                for peer in readable:
                    data = peer.recv(65536)
                    if data:
                        peers[peer].sendall(data)
                    else:
                        peers.pop(peer).shutdown(socket.SHUT_WR)


class Lab(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # The client intentionally drops connections at the crash boundary.
        pass


def empty(project):
    label = "label=com.docker.compose.project=" + project
    return all(not run("docker", *cmd, "--filter", label).strip() for cmd in [
        ("ps", "-aq"), ("volume", "ls", "-q"), ("network", "ls", "-q")])


def setup(compose, relay, expanded, project_runner, *, named_project=None):
    cid = run(*compose, "ps", "-q", "gitlab").strip()
    require(re.fullmatch("[a-f0-9]{64}", cid))
    container, = json.loads(run("docker", "inspect", cid))
    if named_project is not None:
        require(container["Name"] == "/gitlab" and
                container["Config"]["Labels"]["com.docker.compose.project"] == named_project)
    require(container["Image"] == IMAGE and container["State"]["Health"]["Status"] == "healthy")
    require(not any((container["NetworkSettings"]["Ports"] or {}).values()))
    network, = container["NetworkSettings"]["Networks"].values()
    details, = json.loads(run("docker", "network", "inspect", network["NetworkID"]))
    require(details["Internal"] and ip_address(network["IPAddress"]).is_private)
    relay.target = (network["IPAddress"], 8080)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    scopes = b"[:api, :create_runner, :manage_runner]" if project_runner else b"[:api]"
    header = run(*compose, "exec", "-T", "gitlab", "gitlab-rails", "runner", "-",
                 timeout=240, data=b"""
abort if Project.exists?
user = User.find_by_username!('root')
token = user.personal_access_tokens.create!(name: 'Disposable rollback lab', scopes: %s, expires_at: Date.current + 2.days)
puts "LAB_TOKEN=#{token.token}"
""" % scopes)
    token, = re.findall(r"^LAB_TOKEN=(\S+)$", header, re.M)

    def api(path, body=None):
        client = HTTPConnection(*relay.server_address, timeout=60)
        try:
            client.request("GET" if body is None else "POST", "/api/v4/" + path,
                           None if body is None else json.dumps(body),
                           {"PRIVATE-TOKEN": token, "Content-Type": "application/json"})
            response = client.getresponse()
            require(response.status == (200 if body is None else 201))
            return json.loads(response.read())
        finally:
            client.close()

    version = api("version")
    require((version["version"], version["revision"]) == VERSION and version["enterprise"] is False)
    env = {"QA_TOKEN": token, "QA_USERNAME": "root"}
    if expanded:
        password = secrets.token_hex(32) + "Qa!"
        peer = api("users", {"username": "rollbackpeer", "email": "rollbackpeer@example.invalid",
                             "name": "Rollback peer", "skip_confirmation": True,
                             "password": password})
        require(peer["username"] == "rollbackpeer" and peer["is_admin"] is False)
        env.update(QA_PEER_USERNAME=peer["username"], QA_PEER_PASSWORD=password)
        env["QA_PEER_TOKEN"] = api(f"users/{peer['id']}/personal_access_tokens",
                                   {"name": "Disposable peer", "scopes": ["api"]})["token"]
    return env, cid


@contextmanager
def ssh_relay(http_relay):
    """Reuse the verified CE endpoint without publishing a container port."""
    with Lab(("127.0.0.1", 0), Relay) as relay:
        relay.target = (http_relay.target[0], 22)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        try:
            yield relay.server_address[1]
        finally:
            relay.shutdown()


@contextmanager
def disposable(peer=False, project_runner=False, with_container=False, with_ssh=False, *, external_diffs=False,
               ce_network=None, ce_config="", repository_storage=False):
    network = {"internal": True}
    if ce_network is not None:
        require(not repository_storage)
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", ce_network))
        details, = json.loads(run("docker", "--host", "unix:///var/run/docker.sock",
                                  "network", "inspect", ce_network))
        require(details["Internal"] is True)
        network = {"external": True, "name": ce_network}
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parents[1])
    project = "rollback-" + secrets.token_hex(12)
    for name in list(os.environ):
        if name.startswith(("FORGE_", "QA_", "COMPOSE_")) or name == "DATABASE_URL":
            del os.environ[name]
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    if repository_storage:
        # Upstream reads the Gitaly log via "docker exec gitlab", including for snippets.
        require(not run("docker", "ps", "-aq", "--filter", "name=^/gitlab$").strip())
    require(empty(project))
    with tempfile.TemporaryDirectory() as work, Lab(("127.0.0.1", 0), Relay) as relay:
        origin = "http://127.0.0.1:" + str(relay.server_address[1])
        os.environ["FORGE_CE_WEB_PUBLIC_URL"] = origin
        compose = ["docker", "compose", "--env-file", "/dev/null", "-p", project,
                   "-f", "deploy/ce-web.compose.yaml"]
        gitlab = json.loads(run(*compose, "config", "--format", "json"))["services"]["gitlab"]
        require(gitlab["image"] == PIN and not gitlab.get("ports"))
        require(all(v["type"] == "volume" for v in gitlab["volumes"]))
        isolated = Path(work, "isolated.json")
        config = gitlab["environment"]["GITLAB_OMNIBUS_CONFIG"]
        if external_diffs:
            config += "\ngitlab_rails['external_diffs_enabled'] = true\n"
        config += "\ngitlab_rails['gitlab_email_enabled'] = false\n" + ce_config
        service = {"environment": {"GITLAB_OMNIBUS_CONFIG": config}}
        if repository_storage:
            service["container_name"] = "gitlab"
        isolated.write_text(json.dumps({"networks": {"default": network}, "services": {"gitlab": service}}))
        compose += ["-f", str(isolated)]
        print("Starting isolated CE lab", flush=True)
        try:
            run(*compose, "up", "-d", "--wait", "--wait-timeout", "900", "--no-build",
                "gitlab", timeout=1200)
            print("Checking CE image, network, version and disposable identities", flush=True)
            private, cid = setup(compose, relay, peer, project_runner,
                                 named_project=project if repository_storage else None)
            env = dict(os.environ, FORGE_TEST_CE_URL=origin, NO_PROXY="*", no_proxy="*",
                       TMPDIR=work, **private)
            with (ssh_relay(relay) if with_ssh else nullcontext()) as port:
                if port is not None:
                    env["FORGE_TEST_CE_SSH_PORT"] = str(port)
                yield (env, cid) if with_container else env
        finally:
            run(*compose, "down", "-v", "--timeout", "30", timeout=180)
            require(empty(project))
            print("Isolated CE cleanup verified", flush=True)
