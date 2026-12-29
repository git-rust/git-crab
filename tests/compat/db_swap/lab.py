"""One disposable Omnibus, with no host volumes or pre-existing database."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import subprocess
import time

PIN = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
IMAGE = "gitlab/gitlab-ce@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba"
DIGEST = "sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"
PG = "/opt/gitlab/embedded/bin/"
DB = "gitlabhq_production"
REPOS = "/var/opt/gitlab/git-data/repositories"
SOCKET = "/var/opt/gitlab/postgresql"


READINESS = {"ce": ("/api/v4/projects", {"projects"}), "rust": ("/health/ready", {"database", "storage"})}


def unique(pairs):
    data = dict(pairs)
    if len(pairs) != len(data):
        raise ValueError("ambiguous readiness response")
    return data


def fetch_status(base, origin, *, admin=None, timeout=5):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", base)
    if not match or not 1024 <= int(match[1]) <= 65535 or origin not in READINESS:
        raise ValueError("expected a disposable application")
    path = READINESS[origin][0]
    headers = {"Accept": "application/json"}
    if admin is not None:
        if not isinstance(admin, str) or not re.fullmatch(r"[!-~]+", admin):
            raise ValueError("invalid worker credential")
        path = "/api/v4/sidekiq/process_metrics" if origin == "ce" else "/api/v4/admin/worker_status"
        headers["PRIVATE-TOKEN"] = admin
    conn = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=timeout)
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        media = response.headers.get_all("Content-Type", [])
        if (response.status != 200 or len(media) != 1
                or media[0].split(";")[0].strip().lower() != "application/json"):
            raise ValueError("application not ready")
        limit = 65536 if origin == "ce" or admin is not None else 4096
        lengths = response.headers.get_all("Content-Length", [])
        if lengths and (len(lengths) != 1 or response.chunked or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
                        or int(lengths[0]) > limit):
            raise ValueError("invalid readiness length")
        body = response.read(limit + 1)
        if len(body) > limit or (lengths and int(lengths[0]) != len(body)):
            raise ValueError("incomplete or oversized readiness response")
        return json.loads(body, object_pairs_hook=unique)
    except (http.client.HTTPException, RecursionError, UnicodeError, json.JSONDecodeError):
        raise ValueError("invalid readiness response") from None
    finally:
        conn.close()


class TimerInUse(ValueError):
    """The lab child must own the real-time timer before it probes an origin."""


@contextlib.contextmanager
def readiness_timer(kind, seconds):
    # A socket timeout resets on every read, including partial HTTP headers.
    if any(signal.getitimer(signal.ITIMER_REAL)):
        raise TimerInUse(f"{kind} timer already in use")

    def expired(_signal, _frame):
        raise TimeoutError(f"{kind} readiness expired")

    deadline = time.monotonic() + seconds
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield deadline
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{kind} readiness expired")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def check_application(base, origin):
    with readiness_timer("application", 5):
        data = fetch_status(base, origin)
    checks = READINESS[origin][1]
    if origin == "ce":
        if not isinstance(data, list):
            raise ValueError("expected a project list")
    elif not isinstance(data, dict) or any(data.get(key) is not True for key in checks):
        raise ValueError("GitCrab database or storage unavailable")
    return dict.fromkeys(sorted(checks), True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=kw.pop("timeout", 360), **kw).stdout


class Terminated(KeyboardInterrupt):
    """Managed cancellation from SIGTERM, distinct from an ordinary interrupt."""


@contextlib.contextmanager
def defer_interrupts(managed):
    """Keep process acquisition and teardown paired across managed cancellation."""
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
        if pending[0] == signal.SIGTERM:
            raise Terminated
        raise KeyboardInterrupt


def record(journal, event, **fields):
    if journal:
        journal.write(json.dumps(dict(event=event, **fields)) + "\n")
        journal.flush()
        os.fsync(journal.fileno())


def read_cid(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("invalid creator file")
        return creator_id(file.read(66))


def creator_id(raw):
    if not re.fullmatch(rb"[0-9a-f]{64}\n?", raw):
        raise ValueError("invalid creator ID")
    return raw[:64].decode()


class Lab:
    def __init__(self):
        self.label = secrets.token_hex(12)
        self.port = free_port()
        self.ssh = free_port()
        while self.ssh == self.port:
            self.ssh = free_port()
        self.url = f"http://127.0.0.1:{self.port}"

    def verify(self, cidfile=None):
        items = json.loads(docker("inspect", self.cid))
        if not isinstance(items, list) or len(items) != 1:
            raise RuntimeError("ambiguous container")
        obj = items[0]
        if (obj["Id"] != self.cid or obj["Image"] != DIGEST or
                obj["Config"]["Labels"].get("org.gitcrab.swap") != self.label or
                obj["HostConfig"]["AutoRemove"] is not True):
            raise RuntimeError("foreign container")
        bindings = {f"{port}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(target)}]
                    for port, target in [(8080, self.port), (22, self.ssh)]}
        if obj["HostConfig"]["PortBindings"] != bindings:
            raise RuntimeError("wrong port binding")
        if cidfile is not None and read_cid(cidfile) != self.cid:
            raise RuntimeError("foreign creator ID")
        return dict(cid=self.cid, label=self.label, http=self.port, ssh=self.ssh,
                    image=obj["Image"], auto_remove=obj["HostConfig"]["AutoRemove"])

    def cmd(self, *args, user="root", stdin=None, timeout=360):
        return docker("exec", "-i", "-u", user, self.cid, *args, input=stdin, timeout=timeout)

    def pg(self, sql, db=DB):
        return self.cmd(PG+"psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", SOCKET,
                        "-d", db, "-c", sql, user="gitlab-psql").decode().strip()

    def wait(self):
        last_error = None
        for _ in range(160):
            try:
                check_application(self.url, "ce")
                break
            except TimerInUse:
                raise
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
            cidfile = Path(path + ".cid") if journal else None
            options = ["--pull", "never", "--cidfile", str(cidfile)] if journal else []
            allocation = dict(label=self.label, http=self.port, ssh=self.ssh)
            record(journal, "allocation", **allocation)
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
                    self.cid = candidate
                    owner = self.verify(cidfile)
                    if owner != dict(allocation, cid=candidate, image=DIGEST, auto_remove=True):
                        raise RuntimeError("changed allocation")
                    cid = candidate
                    record(journal, "owned", **owner)
                self.wait()
                record(journal, "ready", cid=cid)
                yield self
            except Terminated:
                if cid:
                    record(journal, "interrupted", cid=cid, signal="SIGTERM")
                raise
            finally:
                if cid:
                    with defer_interrupts(journal):
                        if journal and self.verify(cidfile) != owner:
                            raise RuntimeError("changed allocation")
                        stopped = docker("stop", "--timeout", "45", cid, timeout=100)
                        if journal and stopped.strip() != cid.encode():
                            raise RuntimeError("unexpected stop response")
                        record(journal, "stopped", **owner)
