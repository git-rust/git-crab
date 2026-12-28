"""Loopback HTTP client, contract recorder and serial performance probe."""
import datetime
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import statistics
import sys
import time
from urllib.parse import urlsplit

from compare import normalize
import contracts
import upstream

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmark"))
import samples as timings  # noqa: E402

FIELDS = ("X-Page", "X-Total", "X-Per-Page", "X-Total-Pages", "X-Next-Page", "X-Prev-Page")


def request(base, token, method, path, body=None, timeout=30, *, trace=None):
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", base):
        raise ValueError("use a disposable IPv4 loopback server")
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("REST paths only")
    headers = {"Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    conn = http.client.HTTPConnection("127.0.0.1", urlsplit(base).port, timeout=timeout)
    try:
        conn.request(method, "/api/v4"+path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        if trace is not None:
            trace["received_bytes"] = len(raw)
        fields = {k: resp.getheader(k) for k in FIELDS if resp.getheader(k) is not None}
        fields["Content-Type"] = resp.getheader("Content-Type", "").split(";")[0]
        if resp.getheader("Link"):
            fields["Link"] = sorted(re.findall(r'rel="?([a-z]+)', resp.getheader("Link")))
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            value = "<non-json>"
        return resp.status, fields, value
    finally:
        conn.close()


def token_expiry():
    return datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=2)


def token_set(base, admin, *, expiry=None):
    """Use the same REST provisioning requests and non-admin roles on both products."""
    def post(path, payload):
        code, _, data = request(base, admin, "POST", path, payload, 90)
        if code != 201 or not isinstance(data, dict):
            raise RuntimeError(f"fixture {path} HTTP {code}")
        return data

    result = {}
    if expiry is None:
        expiry = token_expiry()
    for role, name in (("owner", "swapowner"), ("reader", "swapreader")):
        user = post("/users", dict(name=name, username=name, email=name+"@example.org",
                                   password=secrets.token_urlsafe(34), skip_confirmation=True,
                                   can_create_group=True, projects_limit=20))
        if user.get("username") != name or user.get("is_admin"):
            raise RuntimeError("unexpected fixture role")
        for key in ([role, "temporary"] if role == "owner" else [role]):
            pat = post(f"/users/{user['id']}/personal_access_tokens",
                       {"name": "swap-"+key, "expires_at": str(expiry), "scopes": ["api"]})
            result[key] = pat["token"]
    return result


def percentile(values, p):
    return round(sorted(values)[math.ceil(len(values)*p/100)-1], 3)


class Client:
    user = "swapowner"
    reader = "swapreader"

    def __init__(self, base, credentials, ssh_port, record):
        self.base = base
        self.ssh_port = ssh_port
        self.tokens = dict(credentials, guest="", invalid="invalid-synthetic-token")
        self.token = self.tokens["owner"]
        self.reader_token = self.tokens["reader"]
        self.temporary_token = self.tokens["temporary"]
        self.record = record
        self.upstream = {}

    def add(self, name, kind, ok, **fields):
        if name in self.record["cases"]:
            raise ValueError("duplicate case " + name)
        self.record["cases"][name] = dict(kind=kind, ok=bool(ok), **fields)

    def api(self, case, method, path, *, body=None, actor="owner", expect=(200,)):
        t = time.perf_counter()
        try:
            code, headers, value = request(self.base, self.tokens[actor], method, path, body)
        except (OSError, http.client.HTTPException) as e:
            code, headers, value = 0, {}, None
            self.record["errors"].append(case+" "+type(e).__name__)
        ms = round(1000*(time.perf_counter()-t), 3)
        key = {"replay.existing": "projects.read", "replay.write": "issues.next"}.get(case, case)
        errors = contracts.validate(key, code, value)
        if case in upstream.SCHEMAS:
            self.upstream[case] = (code, value)
        ok = code in expect and value != "<non-json>" and not errors
        self.add(case, "rest", ok, status=code, headers=headers, body=normalize(value, self.base), ms=ms)
        if errors:
            self.record["cases"][case]["schema_errors"] = errors
        return code, value

    def git(self, case, ok, elapsed_ms):
        self.add(case, "git", ok, ms=round(elapsed_ms, 3))

    def check(self, case, ok):
        self.add(case, "check", ok)

    def skip(self, case, reason):
        self.add(case, "skip", False, reason=reason)

    def measure(self, samples, memory):
        """Retain the original mixed HTTP-time metrics alongside paired wall-time samples."""
        if "target" in self.record:
            target = self.record["target"]
            if timings.PHASE.get(target) != self.record.get("phase"):
                raise ValueError("unexpected DB Swap target for phase")

            def fetch(path, trace):
                code, _, value = request(self.base, self.token, "GET", path, timeout=timings.TIMEOUT, trace=trace)
                return code, value

            bundle = timings.collect(target, samples, fetch, memory)
            self.record["performance"] = bundle
            rows = bundle["raw"]["requests"][timings.CYCLE:]
            elapsed = [(row["end_ns"] - row["start_ns"]) / 1e6 for row in rows]
            bad = sum(not row["payload_ok"] for row in rows)
            pss = [r["mib"] for r in bundle["raw"]["pss"]] if bundle["summary"]["pss"]["complete"] else []
            success = bundle["summary"]["all_successful"]
        else:
            elapsed, pss, bad = self._standalone(samples, memory)
            success = bad == 0
        metrics = dict(samples=samples, failures=bad, rps=round((samples-bad)*1000/sum(elapsed), 2),
                       **{f"p{p}_ms": percentile(elapsed, p) for p in (50, 95, 99)})
        if pss:
            metrics.update(scope=timings.PSS_SCOPE,
                           mean_mib=round(statistics.mean(pss), 2), peak_mib=round(max(pss), 2))
        self.record["metrics"] = metrics
        self.record["latency_ms"] = [round(x, 4) for x in elapsed]
        self.check("perf.success", success)

    def _standalone(self, samples, memory):
        paths = tuple(timings.GETS.values())
        elapsed, pss = [], []
        bad = 0
        for path in paths:
            request(self.base, self.token, "GET", path)
        for i in range(samples):
            if memory and i % max(1, samples//4) == 0:
                pss.append(memory())
            t = time.perf_counter()
            status, _, value = request(self.base, self.token, "GET", paths[i % len(paths)])
            elapsed.append(1000*(time.perf_counter()-t))
            if status != 200 or not isinstance(value, (list, dict)):
                bad += 1
        if memory:
            pss.append(memory())
        return elapsed, pss, bad


def from_env():
    return {role: os.environ["SWAP_"+role.upper()+"_TOKEN"] for role in ("owner", "reader", "temporary")}
