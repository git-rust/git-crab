"""Only the two checked-in jobs may pass this gate to a networkless Runner."""
from base64 import b64encode, b64decode
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

from ce_lab import require, run

SHA256 = "295f0d264b540286e1d1ede2bd572f890269e2a4977c7a656a3f71280845bc2f"
PYTHON = "python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534"
URL = "https://gitlab-runner-downloads.s3.amazonaws.com/v19.6.0/binaries/gitlab-runner-linux-amd64"
TMPFS = "rw,noexec,nosuid,nodev,size=128m,mode=1777"
LIMIT = 2 * 1024 * 1024
VERIFY = "/api/v4/runners/verify"
ASSIGN = "/api/v4/jobs/request"
TAG = "private-rehearsal"
PROJECT = "root/tag-history"
REPO = "/" + PROJECT + ".git"
PACK = REPO + "/git-upload-pack"
CHECKOUT = 'test "$(git rev-parse HEAD)" = "$CI_COMMIT_SHA"'
SCRIPTS = {
    "producer": [CHECKOUT, 'echo "$CI_COMMIT_SHA" > proof.txt', 'echo "produced-$CI_COMMIT_SHA"',
                 'echo "test-value=$LAB_MASK"'],
    "consumer": [CHECKOUT, 'test "$(cat proof.txt)" = "$CI_COMMIT_SHA"', 'echo "consumed-$CI_COMMIT_SHA"'],
}


class Trace:
    """Track accepted bytes and one lost producer acknowledgment, without logging job output."""
    def __init__(self, interrupt):
        self.interrupt = interrupt
        self.length = 0
        self.digest = sha256()
        self.dropped = self.recovered = False
        self.suffix = None

    def record(self, interval, body, status, cursor):
        match = re.fullmatch(r"([0-9]+)-([0-9]+)", interval)
        require(match and body and int(match[2]) + 1 == int(match[1]) + len(body))
        offset = int(match[1])
        if self.dropped and not self.recovered:
            # The Runner may have buffered more output in the meantime. CE and
            # GitCrab return 416 with the committed cursor for a partial overlap.
            require(offset == 0 and len(body) >= self.length and cursor == f"0-{self.length}"
                    and sha256(body[:self.length]).digest() == self.digest.digest()
                    and status == (202 if len(body) == self.length else 416))
            if status == 416:
                tail = body[self.length:]
                self.suffix = len(tail), sha256(tail).digest()
            self.recovered = True
            return False
        require(offset == self.length and status == 202 and cursor == f"0-{offset + len(body)}")
        if self.suffix:
            size, digest = self.suffix
            require(sha256(body[:size]).digest() == digest)
            self.suffix = None
        self.length += len(body)
        self.digest.update(body)
        if self.interrupt and not self.dropped and body:
            self.dropped = True
            return True
        return False

    def proof(self):
        require(self.length > 0 and not self.suffix and (not self.interrupt or self.dropped and self.recovered))
        return self.digest.hexdigest()


class Policy:
    def __init__(self, base, sha, project, pipeline, jobs, name, mask):
        require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and re.fullmatch("[a-f0-9]{40}", sha))
        self.base, self.sha, self.project, self.pipeline, self.mask = base, sha, project, pipeline, mask
        require(name in SCRIPTS and all(type(jobs.get(key)) is int and jobs[key] > 0 for key in SCRIPTS)
                and jobs["producer"] != jobs["consumer"])
        self.name, self.jobs = name, jobs
        self.job = "/api/v4/jobs/" + str(jobs[name])
        self.observed = set()
        self.artifact = self.token = None
        self.trace = Trace(name == "producer")

    def assignment(self, item):
        info, git = item["job_info"], item["git_info"]
        url = urlsplit(git["repo_url"])
        require(item["id"] == self.jobs[self.name] and info["name"] == self.name
                and info["project_id"] == self.project and info["pipeline_id"] == self.pipeline
                and info["project_full_path"] == PROJECT and info["tag_list"] == [TAG]
                and info["stage"] == ("build" if self.name == "producer" else "test")
                and git["ref_type"] == "branch" and git["ref"] == "main" and git["sha"] == self.sha
                and url.path == REPO
                and not (url.query or url.fragment) and url.username == "gitlab-ci-token"
                and url.password == item["token"] and f"{url.scheme}://{url.hostname}:{url.port}" == self.base)
        require(not any(item.get(k) for k in ("hooks", "run", "secrets", "cache", "services", "image")))
        require(len(item["steps"]) == 1 and item["steps"][0]["name"] == "script"
                and item["steps"][0]["script"] == SCRIPTS[self.name])
        variables = item["variables"]
        for var in variables:
            key = var["key"]
            require(re.fullmatch(r"(?:CI|GITLAB|CI_[A-Z0-9_]+|GITLAB_[A-Z0-9_]+|LAB_MASK)", key))
        for key, expected in (("CI_COMMIT_REF_PROTECTED", "true"), ("CI_COMMIT_SHA", self.sha),
                              ("CI_PROJECT_PATH", PROJECT), ("CI_PIPELINE_SOURCE", "push")):
            require([v["value"] for v in variables if v["key"] == key] == [expected])
        mask = [v for v in variables if v["key"] == "LAB_MASK"]
        require(len(mask) == 1 and mask[0]["masked"] is True and mask[0]["value"] == self.mask)
        if self.name == "producer":
            require(not item.get("dependencies") and len(item["artifacts"]) == 1
                    and item["artifacts"][0]["paths"] == ["proof.txt"] and not item["artifacts"][0].get("untracked"))
        else:
            deps = item["dependencies"]
            require(not item.get("artifacts") and len(deps) == 1 and deps[0]["id"] == self.jobs["producer"]
                    and deps[0]["token"] == item["token"])
        self.token = item["token"]

    def forward(self, method, path, headers, body):
        # The box has no route to the host. This process contacts exactly one
        # lab origin. Never forward a supplied Host, destination or redirect.
        require(isinstance(headers, dict) and all(re.fullmatch("[a-z0-9-]+", key) for key in headers))
        require(not (set(headers) & {"host", "content-length", "transfer-encoding", "connection", "upgrade",
                                     "x-http-method-override", "forwarded", "x-forwarded-host"}))
        require(len(body) <= LIMIT and re.fullmatch(r"/[a-z0-9/.\-]+(?:\?[A-Za-z0-9%=._&+\-]+)?", path))
        route = path.split("?", 1)[0]
        producer = f"/api/v4/jobs/{self.jobs['producer']}/artifacts"
        allowed = {("POST", VERIFY), ("POST", ASSIGN)}
        if "assigned" in self.observed:
            allowed = {("GET", REPO + "/info/refs"), ("POST", PACK), ("PATCH", self.job + "/trace"),
                       ("PUT", self.job), ("POST" if self.name == "producer" else "GET", producer)}
        require((method, route) in allowed)
        if route == producer or method in ("PATCH", "PUT"):
            require(self.token and headers.get("job-token") == self.token)
        if method == "PUT":
            require(json.loads(body)["token"] == self.token)
        conn = HTTPConnection("127.0.0.1", urlsplit(self.base).port, timeout=70)
        try:
            conn.request(method, path, body or None, headers)
            reply = conn.getresponse()
            data = reply.read(LIMIT + 1)
            require(len(data) <= LIMIT and not 300 <= reply.status < 400 and not reply.getheader("Content-Encoding"))
            keep = [(k, v) for k, v in reply.getheaders() if k.lower() not in
                    ("connection", "transfer-encoding", "content-length", "set-cookie", "keep-alive")]
            if route == VERIFY and reply.status == 200:
                self.observed.add("verified")
            elif route == ASSIGN and reply.status == 201:
                self.assignment(json.loads(data))
                self.observed.add("assigned")
            elif route == PACK and reply.status == 200:
                self.observed.add("checkout")
            elif route.endswith("/trace"):
                if self.trace.record(headers["content-range"], body, reply.status, reply.getheader("Range")):
                    # Only the Runner can retry. The gate never reconstructs a missing request.
                    return None
                self.observed.add("trace")
            elif route == producer and reply.status in (200, 201):
                self.observed.add("upload" if method == "POST" else "download")
                if method == "GET":
                    self.artifact = data
            elif route == self.job and reply.status in (200, 202) and json.loads(body)["state"] == "success":
                self.observed.add("success")
            return reply.status, keep, b64encode(data).decode()
        finally:
            conn.close()

    def complete(self):
        self.trace.proof()
        transfer = "upload" if self.name == "producer" else "download"
        require(self.observed == {"verified", "assigned", "checkout", "trace", "success", transfer})


@contextmanager
def image():
    # The build sees only the fixed bootstrap. It runs before a lab exists.
    label = "gitcrab.runner=" + secrets.token_hex(16)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        for name in ("runner_box.py", "runner_receiver.py"):
            (root / name).write_bytes(Path(__file__).with_name(name).read_bytes())
        (root / "Dockerfile").write_text(f"""FROM {PYTHON}
RUN apt-get update && apt-get install -y --no-install-recommends git bash ca-certificates \\
    && useradd --uid 10001 --home-dir /tmp/runner --shell /bin/bash lab
ADD --checksum=sha256:{SHA256} {URL} /usr/local/bin/gitlab-runner
RUN chmod 0555 /usr/local/bin/gitlab-runner
COPY --chown=0:10001 --chmod=0440 runner_box.py runner_receiver.py /
USER 10001:10001
RUN test -r /runner_box.py && test -r /runner_receiver.py
ENTRYPOINT ["python3","-I","-B","-u","/runner_box.py"]
""")
        run("docker", "build", "--label", label, "--iidfile", root / "image", root, timeout=600)
        identity = (root / "image").read_text().strip()
        require(re.fullmatch("sha256:[a-f0-9]{64}", identity))
        info, = json.loads(run("docker", "image", "inspect", identity))
        require(info["Config"]["Labels"]["gitcrab.runner"] == label.split("=")[1])
        try:
            yield identity
        finally:
            run("docker", "image", "rm", "--no-prune", identity)


def create_args(identity, label):
    return ["docker", "create", "-i", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user=10001:10001", "--log-driver=none",
            "--tmpfs=/tmp:" + TMPFS, "--pids-limit=128", "--memory=768m", "--cpus=1",
            "--label", label, identity]


def isolated(info, identity):
    host = info["HostConfig"]
    require(info["Image"] == identity and info["Config"]["User"] == "10001:10001"
            and host["NetworkMode"] == "none" and host["ReadonlyRootfs"] and not host["Privileged"]
            and not host["Binds"] and not host["CapAdd"] and host["CapDrop"] == ["ALL"]
            and all(mount["Type"] == "tmpfs" and mount["Destination"] == "/tmp" for mount in info["Mounts"])
            and "no-new-privileges" in host["SecurityOpt"] and host["Tmpfs"] == {"/tmp": TMPFS})


def execute(identity, token, policy):
    label = "gitcrab.worker=" + secrets.token_hex(16)
    cid = run(*create_args(identity, label)).strip()
    require(re.fullmatch("[a-f0-9]{64}", cid))
    try:
        info, = json.loads(run("docker", "inspect", cid))
        isolated(info, identity)
        with subprocess.Popen(["docker", "start", "-ai", cid], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as child:
            timer = threading.Timer(250, child.kill)
            timer.start()
            try:
                reply = [urlsplit(policy.base).port, token]
                while True:
                    child.stdin.write(json.dumps(reply).encode() + b"\n")
                    child.stdin.flush()
                    line = child.stdout.readline(4 * LIMIT)
                    if line == b"done\n":
                        break
                    method, path, headers, encoded = json.loads(line)
                    reply = policy.forward(method, path, headers, b64decode(encoded, validate=True))
                require(child.wait(timeout=20) == 0)
                policy.complete()
            finally:
                timer.cancel()
                if child.poll() is None:
                    child.kill()
    finally:
        run("docker", "rm", "-f", cid)
        require(not run("docker", "ps", "-aq", "--filter", "label=" + label).strip())
