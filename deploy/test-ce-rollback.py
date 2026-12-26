"""One exact crash replay in a fresh CE reference lab. No existing CE endpoint is accepted."""

import argparse
import hashlib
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
import sys
import tempfile
import threading
import time

BASE = "migration_rehearsal::rollback::replay_confirmed_writes_after_a_crash"
CASES = {"baseline": BASE, "expanded": BASE + "_two_projects"}
PIN = "gitlab/gitlab-ce:19.6.2-ce.0@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba"
IMAGE = "sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"
VERSION = ("19.6.2", "1d622aeef06")


def require(ok):
    if not ok:
        raise ValueError("isolated rehearsal check failed")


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


def evidence(output):
    summary = re.findall(r"^test result: .*", output, re.M)
    require(len(summary) == 1 and summary[0].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    records = re.findall(r"rollback report (\{[^\n]*\})", output)
    require(len(records) == 1)
    report = json.loads(records[0])
    require((report["ce"], report["ce_revision"]) == VERSION)
    require(report["lost_logical_writes"] == 0)
    clocks = {key: report[key] for key in ["before_write_ms", "freeze_to_verified_ce_ms"]}
    require(all(type(value) is int and value >= 0 for value in clocks.values()))
    return dict(clocks, passed=1, skipped=0, lost=0,
                evidence_sha256=hashlib.sha256(records[0].encode()).hexdigest())


def empty(project):
    label = "label=com.docker.compose.project=" + project
    return all(not run("docker", *cmd, "--filter", label).strip() for cmd in [
        ("ps", "-aq"), ("volume", "ls", "-q"), ("network", "ls", "-q")])


def setup(compose, relay, expanded):
    cid = run(*compose, "ps", "-q", "gitlab").strip()
    require(re.fullmatch("[a-f0-9]{64}", cid))
    container, = json.loads(run("docker", "inspect", cid))
    require(container["Image"] == IMAGE and container["State"]["Health"]["Status"] == "healthy")
    require(not any((container["NetworkSettings"]["Ports"] or {}).values()))
    network, = container["NetworkSettings"]["Networks"].values()
    details, = json.loads(run("docker", "network", "inspect", network["NetworkID"]))
    require(details["Internal"] and ip_address(network["IPAddress"]).is_private)
    relay.target = (network["IPAddress"], 8080)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    header = run(*compose, "exec", "-T", "gitlab", "gitlab-rails", "runner", "-",
                 timeout=240, data=b"""
abort if Project.exists?
user = User.find_by_username!('root')
token = user.personal_access_tokens.create!(name: 'Disposable rollback lab', scopes: [:api], expires_at: Date.current + 2.days)
puts "LAB_TOKEN=#{token.token}"
""")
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
    require((version["version"], version["revision"]) == VERSION)
    env = {"QA_TOKEN": token}
    if expanded:
        peer = api("users", {"username": "rollbackpeer", "email": "rollbackpeer@example.invalid",
                             "name": "Rollback peer", "skip_confirmation": True,
                             "password": secrets.token_hex(32) + "Qa!"})
        env["QA_PEER_TOKEN"] = api(f"users/{peer['id']}/personal_access_tokens",
                                   {"name": "Disposable peer", "scopes": ["api"]})["token"]
    return env


def exercise(scenario):
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parents[1])
    project = "rollback-" + secrets.token_hex(12)
    for name in list(os.environ):
        if name.startswith(("FORGE_", "QA_", "COMPOSE_")) or name == "DATABASE_URL":
            del os.environ[name]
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
        isolated.write_text(json.dumps({
            "networks": {"default": {"internal": True}},
            "services": {"gitlab": {"environment": {"GITLAB_OMNIBUS_CONFIG": config +
                         "\ngitlab_rails['gitlab_email_enabled'] = false\n"}}}}))
        compose += ["-f", str(isolated)]
        start = time.monotonic()
        try:
            run(*compose, "up", "-d", "--wait", "--wait-timeout", "900", "--no-build",
                "gitlab", timeout=1200)
            private = setup(compose, relay, scenario == "expanded")
            env = dict(os.environ, FORGE_TEST_CE_URL=origin, NO_PROXY="*", no_proxy="*",
                       TMPDIR=work, **private)
            output = run("cargo", "test", "--locked", "--test", "server", "--", "--ignored",
                         "--exact", CASES[scenario], "--nocapture", env=env, timeout=1200)
            result = evidence(output)
        finally:
            run(*compose, "down", "-v", "--timeout", "30", timeout=180)
            require(empty(project))
            print("Isolated CE cleanup verified", flush=True)
        result["elapsed_ms"] = int(1000 * (time.monotonic() - start))
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=CASES)
    try:
        exercise(parser.parse_args().scenario)
    except Exception:
        # Never pass fixture output, endpoint details or credentials to CI logs.
        sys.exit("Isolated CE rollback failed. Missing evidence or cleanup blocks release.")
