"""One disposable Omnibus, with no host volumes or pre-existing database."""
import contextlib
from dataclasses import dataclass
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
from typing import BinaryIO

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


@dataclass
class Journal:
    stream: BinaryIO
    prefix: bytes = b""

    def check(self):
        fd = self.stream.fileno()
        current = os.lstat(self.stream.name)
        if (current.st_nlink != 1 or current.st_uid != os.getuid() or
                not os.path.samestat(current, os.fstat(fd)) or
                os.pread(fd, len(self.prefix)+1, 0) != self.prefix):
            raise RuntimeError("changed allocation journal")

    def record(self, event, **fields):
        self.check()
        row = (json.dumps(dict(event=event, **fields)) + "\n").encode()
        self.stream.write(row)
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.prefix += row


def creator_snapshot(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("invalid creator file")
        cid = creator_id(file.read(66))
        current = os.lstat(path)
        if not os.path.samestat(info, current) or info.st_ctime_ns != current.st_ctime_ns:
            raise ValueError("changed creator file")
        return cid, (info.st_dev, info.st_ino, info.st_ctime_ns)


def read_cid(path):
    return creator_snapshot(path)[0]


def creator_id(raw):
    if not re.fullmatch(rb"[0-9a-f]{64}\n?", raw):
        raise ValueError("invalid creator ID")
    return raw[:64].decode()


def allocation_settings():
    return os.getenv("DOCKER_HOST"), os.getenv("DOCKER_CONTEXT"), os.getenv("SWAP_LAB_JOURNAL")


@dataclass(frozen=True)
class Lease:
    cid: str
    label: str
    http: int
    ssh: int
    creator: Path
    identity: tuple[int, int, int]
    journal: Journal
    settings: tuple[str | None, str | None, str | None]


class Lab:
    def __init__(self):
        self._lease = None
        self.label = secrets.token_hex(12)
        self.port = free_port()
        self.ssh = free_port()
        while self.ssh == self.port:
            self.ssh = free_port()
        self.url = f"http://127.0.0.1:{self.port}"

    def check_lease(self):
        lease = self._lease
        if lease is None:
            return
        if lease.journal.stream.closed:
            raise RuntimeError("expired allocation")
        if (allocation_settings() != lease.settings or self.cid != lease.cid or
                self.label != lease.label or self.port != lease.http or
                self.ssh != lease.ssh or self.url != f"http://127.0.0.1:{lease.http}"):
            raise RuntimeError("changed allocation")
        if creator_snapshot(lease.creator) != (lease.cid, lease.identity):
            raise RuntimeError("changed creator file")
        lease.journal.check()

    def verify(self):
        self.check_lease()
        items = json.loads(docker("inspect", self.cid))
        self.check_lease()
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
        return dict(cid=self.cid, label=self.label, http=self.port, ssh=self.ssh,
                    image=obj["Image"], auto_remove=obj["HostConfig"]["AutoRemove"])

    def cmd(self, *args, user="root", stdin=None, timeout=360):
        self.check_lease()
        return docker("exec", "-i", "-u", user, self.cid, *args, input=stdin, timeout=timeout)

    def pg(self, sql, db=DB):
        return self.cmd(PG+"psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", SOCKET,
                        "-d", db, "-c", sql, user="gitlab-psql").decode().strip()

    def wait(self):
        last_error = None
        for _ in range(160):
            self.check_lease()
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
        if self._lease is not None and not self._lease.journal.stream.closed:
            raise RuntimeError("allocation already active")
        settings = allocation_settings()
        host, context, path = settings
        if context and host:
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
        with open(path, "x+b") if path else contextlib.nullcontext() as stream:
            journal = Journal(stream) if stream else None
            cidfile = Path(path + ".cid") if journal else None
            options = ["--pull", "never", "--cidfile", str(cidfile)] if journal else []
            allocation = dict(label=self.label, http=self.port, ssh=self.ssh)
            if journal:
                journal.record("allocation", **allocation)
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
                    if journal:
                        creator, identity = creator_snapshot(cidfile)
                        if creator != candidate:
                            raise RuntimeError("foreign creator ID")
                        self._lease = Lease(candidate, **allocation, creator=cidfile, identity=identity,
                                            journal=journal, settings=settings)
                    else:
                        self._lease = None
                    owner = self.verify()
                    if owner != dict(allocation, cid=candidate, image=DIGEST, auto_remove=True):
                        raise RuntimeError("changed allocation")
                    cid = candidate
                    if journal:
                        journal.record("owned", **owner)
                self.wait()
                self.check_lease()
                if journal:
                    journal.record("ready", cid=cid)
                yield self
            except Terminated:
                if journal and cid:
                    journal.record("interrupted", cid=cid, signal="SIGTERM")
                raise
            finally:
                if cid:
                    with defer_interrupts(journal):
                        if journal and self.verify() != owner:
                            raise RuntimeError("changed allocation")
                        stopped = docker("stop", "--timeout", "45", cid, timeout=100)
                        if journal and stopped.strip() != cid.encode():
                            raise RuntimeError("unexpected stop response")
                        if journal:
                            journal.record("stopped", **owner)
