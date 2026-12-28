"""One disposable Omnibus, with no host volumes or pre-existing database."""
import contextlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import time
from urllib.request import build_opener, ProxyHandler

PIN = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
IMAGE = "gitlab/gitlab-ce@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba"
DIGEST = "sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"
PG = "/opt/gitlab/embedded/bin/"
DB = "gitlabhq_production"
REPOS = "/var/opt/gitlab/git-data/repositories"
SOCKET = "/var/opt/gitlab/postgresql"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=kw.pop("timeout", 360), **kw).stdout


@contextlib.contextmanager
def defer_interrupts(managed):
    """Finish the bounded Docker operation before unwinding an owned lab."""
    pending = []
    previous = {}
    try:
        if managed:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, lambda signum, _: pending.append(signum))
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if pending:
        raise KeyboardInterrupt


def record(journal, event, **fields):
    if journal:
        journal.write(json.dumps(dict(event=event, **fields)) + "\n")
        journal.flush()
        os.fsync(journal.fileno())


class Lab:
    def __init__(self):
        self.label = secrets.token_hex(12)
        self.port = free_port()
        self.ssh = free_port()
        while self.ssh == self.port:
            self.ssh = free_port()
        self.url = f"http://127.0.0.1:{self.port}"

    def verify(self):
        obj = json.loads(docker("inspect", self.cid))[0]
        if (obj["Id"] != self.cid or obj["Image"] != DIGEST or
                obj["Config"]["Labels"].get("org.gitcrab.swap") != self.label or
                not obj["HostConfig"]["AutoRemove"]):
            raise RuntimeError("foreign container")
        for port, target in [(8080, self.port), (22, self.ssh)]:
            if obj["HostConfig"]["PortBindings"][f"{port}/tcp"] != [
                    {"HostIp": "127.0.0.1", "HostPort": str(target)}]:
                raise RuntimeError("wrong port binding")

    def cmd(self, *args, user="root", stdin=None, timeout=360):
        return docker("exec", "-i", "-u", user, self.cid, *args, input=stdin, timeout=timeout)

    def pg(self, sql, db=DB):
        return self.cmd(PG+"psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", SOCKET,
                        "-d", db, "-c", sql, user="gitlab-psql").decode().strip()

    def wait(self):
        opener = build_opener(ProxyHandler({}))
        last_error = None
        for _ in range(160):
            try:
                with opener.open(self.url + "/api/v4/projects", timeout=5) as r:
                    if r.status == 200 and isinstance(json.load(r), list):
                        break
            except (OSError, ValueError) as exc:
                # During bootstrap the proxy may return HTML before Rails is ready.
                last_error = exc
            time.sleep(4)
        else:
            raise TimeoutError("CE startup") from last_error
        self.verify()
        prefix = "/opt/gitlab/embedded/service/gitlab-rails/"
        if (self.cmd("cat", prefix+"VERSION").strip() != b"19.6.2" or
                self.cmd("cat", prefix+"REVISION").strip().decode() != PIN[:11]):
            raise RuntimeError("unexpected CE version")

    def admin(self):
        output = self.cmd("gitlab-rails", "runner", "-", stdin=b"""
u = User.find_by_username!('root')
t = u.personal_access_tokens.create!(name: 'DB swap fixture', scopes: [:api], expires_at: Date.current + 1.day)
puts 'SWAP=' + t.token
""")
        return next(line[5:].decode() for line in output.splitlines() if line.startswith(b"SWAP="))

    @contextlib.contextmanager
    def clean(self):
        host = os.getenv("DOCKER_HOST", "")
        if os.getenv("DOCKER_CONTEXT") and host:
            raise ValueError("use one local Docker context or DOCKER_HOST")
        if host and not host.startswith("unix:///"):
            raise ValueError("use a local Unix Docker socket")
        if not host and not docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").startswith(b"unix:///"):
            raise ValueError("use a local Docker context")
        config = f"""
external_url '{self.url}'
nginx['listen_port'] = 8080
nginx['listen_https'] = false
letsencrypt['enable'] = false
puma['listen'] = '127.0.0.1'
puma['port'] = 8188
puma['worker_processes'] = 0
sidekiq['concurrency'] = 4
prometheus_monitoring['enable'] = false
gitlab_rails['gitlab_email_enabled'] = false
gitlab_rails['smtp_enable'] = false
gitlab_rails['usage_ping_enabled'] = false
gitlab_rails['gitlab_shell_ssh_port'] = {self.ssh}
"""
        path = os.getenv("SWAP_LAB_JOURNAL")
        with open(path, "x", encoding="utf-8") if path else contextlib.nullcontext() as journal:
            options = ["--pull", "never", "--cidfile", path + ".cid"] if journal else []
            record(journal, "allocation", label=self.label, http=self.port, ssh=self.ssh)
            cid = None
            try:
                with defer_interrupts(journal):
                    candidate = docker("run", "--rm", "-d", *options, "--name", "swap-"+self.label,
                                       "--label", "org.gitcrab.swap="+self.label, "--hostname", "gitlab",
                                       "--shm-size", "256m", "-p", f"127.0.0.1:{self.port}:8080",
                                       "-p", f"127.0.0.1:{self.ssh}:22", "-e", "GITLAB_OMNIBUS_CONFIG="+config,
                                       IMAGE, timeout=720).decode().strip()
                    if not re.fullmatch(r"[a-f0-9]{64}", candidate):
                        raise RuntimeError("unexpected container ID")
                    self.cid = cid = candidate
                    self.verify()
                    record(journal, "owned", cid=cid)
                self.wait()
                record(journal, "ready", cid=cid)
                yield self
            finally:
                if cid:
                    with defer_interrupts(journal):
                        if journal:
                            self.verify()
                        docker("stop", "--timeout", "45", cid, timeout=100)
                        record(journal, "stopped", cid=cid)
