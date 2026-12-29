"""One private GitCrab serial GET diagnostic with a live web-process trace (P01)."""
import argparse
from contextlib import chdir
import http.client
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import budgets
import clients
import clients_git as local
import ledger
import memory_trace as meter
import samples
import snapshot

COUNT = 8
PLAN = dict(roles=("app",), max_gap_ns=5_000_000_000)
OWNER = "swapowner"
TITLE = "Serial measurement"
PROFILE = "gitcrab-local-serial-meter-v1"


def scope():
    return dict(profile=PROFILE, target="rust", count=COUNT, paired=False, behavioral_passes=0,
                blocked_legs=list(ledger.LEGS), capacity_verified=False, max_gap_ns=PLAN["max_gap_ns"])


def identity(user, project, issue, branch):
    """Project only synthetic keys. Never serialize response bodies or tokens."""
    ledger.require(isinstance(user, dict) and isinstance(project, dict)
                   and isinstance(issue, dict) and isinstance(branch, dict), "incomplete graph")
    pid = project.get("id")
    ledger.require(samples.semantic("user", user, None) and user.get("is_admin", False) is False
                   and samples.semantic("project", project, None)
                   and samples.semantic("issues", [issue], pid) and issue.get("title") == TITLE
                   and samples.semantic("branches", [branch], pid), "wrong fixture")
    commit = branch["commit"]["id"]
    ledger.hexadecimal(commit, 40)
    return ledger.digest(ledger.encode([user["id"], pid, issue["iid"], commit]))


def cycles(replies):
    ledger.require(len(replies) == COUNT + samples.CYCLE, "incomplete replies")
    keys = []
    for i in range(0, len(replies), samples.CYCLE):
        user, project, issues, branches = replies[i:i+samples.CYCLE]
        ledger.require(all(isinstance(items, list) and len(items) == 1 for items in (issues, branches)),
                       "unexpected project contents")
        keys.append(identity(user, project, issues[0], branches[0]))
    return keys


def ranks(performance):
    """Reconstruct operation ranks directly from starts and ends, including delay."""
    raw, summary = performance["raw"], performance["summary"]
    rows = raw["requests"][samples.CYCLE:]
    quality = {}
    for operation, reported in summary["operations"].items():
        group = [r for r in rows if r["operation"] == operation]
        n = len(group)
        ledger.require(n == reported["attempts"] == reported["successes"] == COUNT // samples.CYCLE
                       and reported["successful_rps"] > 0 and reported["successful_bytes_per_s"] > 0,
                       "incomplete operation")
        for field, a, b in (("latency_ns", "end_ns", "start_ns"), ("delay_ns", "start_ns", "scheduled_ns")):
            ordered = sorted(r[a] - r[b] for r in group)
            for p in (50, 95, 99):
                ledger.require(reported[field][f"p{p}"] == ordered[(n*p + 99)//100 - 1],
                               "incorrect percentile")
        quality[operation] = dict(n=n, insufficient=[key for key, minimum in budgets.REQUIREMENTS.items()
                                                     if n < minimum])
    return quality


def verify(record, *, binary_sha256, source_sha):
    ledger.fields(record, ("scope", "driver_sha", "driver_dirty", "source_sha_declared", "binary_sha256",
                           "postgres", "fixture_sha256", "cycle_sha256", "performance", "memory",
                           "rank_quality", "stage", "no_ci"))
    ledger.hexadecimal(record["driver_sha"], 40)
    ledger.hexadecimal(binary_sha256)
    ledger.hexadecimal(source_sha, 40)
    ledger.require(samples.same(record["scope"], scope()) and record["driver_dirty"] is False
                   and record["stage"] == "finished" and record["no_ci"] is True
                   and record["binary_sha256"] == binary_sha256 and record["source_sha_declared"] == source_sha
                   and samples.natural(record["postgres"]) and 170000 <= record["postgres"] < 180000,
                   "wrong or incomplete local run")
    ledger.hexadecimal(record["fixture_sha256"])
    ledger.require(record["cycle_sha256"] == [record["fixture_sha256"]] * (1 + COUNT // samples.CYCLE),
                   "fixture changed")
    perf = record["performance"]
    meter.reconcile(record["memory"], perf, target="rust", count=COUNT, **PLAN)
    ledger.require(samples.same(record["rank_quality"], ranks(perf)), "wrong rank quality")
    return perf["summary"]


def project_fixture(proc, port, token):
    def api(path, body=None):
        return local.api(proc, port, token, path, body)

    actor = api("/user")
    group = api("/groups", dict(name="swap-lab", path="swap-lab", visibility="private"))
    ledger.require(group.get("full_path") == "swap-lab" and group.get("visibility") == "private"
                   and samples.natural(group.get("id")) and group["id"] > 0, "group fixture")
    project = api("/projects", dict(name="sample", path="sample", namespace_id=group["id"],
                  visibility="private", default_branch="main", initialize_with_readme=True,
                  auto_devops_enabled=False, builds_access_level="disabled"))
    ledger.require(samples.semantic("project", project, None)
                   and project.get("builds_access_level") == "disabled"
                   and project.get("jobs_enabled") is False, "project fixture")
    return actor, project


def fixture(proc, port, token):
    actor, project = project_fixture(proc, port, token)
    project_path = f"/projects/{project['id']}"
    issue = local.api(proc, port, token, project_path + "/issues", dict(title=TITLE))
    branch = local.api(proc, port, token, project_path + "/repository/branches/main")
    return identity(actor, project, issue, branch)


def measure(proc, port, token, record):
    replies = []
    origin = f"http://127.0.0.1:{port}"

    def fetch(path, trace):
        if proc.poll() is not None:
            raise RuntimeError("application stopped")
        status, _, value = local.client.request(origin, token, "GET", path, timeout=samples.TIMEOUT, trace=trace)
        replies.append(value)
        return status, value

    probe = meter.Probe(proc)
    record["performance"] = samples.collect("rust", COUNT, fetch, probe)
    record["memory"] = dict(raw=probe.raw, summary=meter.summarize(probe.raw, **PLAN))
    record["cycle_sha256"] = cycles(replies)
    record["rank_quality"] = ranks(record["performance"])


def serial_workload(proc, port, token, record, *, root, env, binary):
    record["stage"] = "fixture"
    record["fixture_sha256"] = fixture(proc, port, token)
    record["stage"] = "measurement"
    measure(proc, port, token, record)


def exercise(root, env, binary, record, workload, launch):
    def query(statement):
        return snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", statement).strip()

    info = query("SELECT current_setting('data_directory'), current_setting('listen_addresses'), "
                 "current_setting('server_version_num')")
    data, listener, version = info.decode().split("|")
    ledger.require(data == str(root/"pg") and not listener and 170000 <= int(version) < 180000,
                   "unexpected database")
    record["postgres"] = int(version)
    record["stage"] = "application"
    token = snapshot.invoke(env, str(binary), "create-user", OWNER).decode().strip()
    ledger.require(bool(token), "missing owner")
    if launch is not None:
        launch["start_ns"] = time.perf_counter_ns()
    with local.serve(binary, root, env) as (proc, ports, _):
        if launch is not None:
            launch["listeners_ns"] = time.perf_counter_ns()
        ledger.require(clients.digest(f"/proc/{proc.pid}/exe") == record["binary_sha256"], "wrong server")
        if launch is not None:
            launch["verified_ns"] = time.perf_counter_ns()
        workload(proc, ports[0], token, record, root=root, env=env, binary=binary)
        record["stage"] = "postcheck"
        record["no_ci"] = query("SELECT (SELECT count(*) FROM ci_pipelines), "
                                "(SELECT count(*) FROM ci_jobs)") == b"0|0"
        ledger.require(proc.poll() is None and record["no_ci"], "unexpected server or CI state")


def isolated(args, record, workload, *, launch=None):
    """Invoke an in-tree workload with a private PG17 cluster and a verified local app."""
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    binary = args.binary.resolve(strict=True)
    ledger.require(clients.digest(binary) == args.binary_sha256, "binary mismatch")
    git = ["git", "-C", ledger.ROOT]
    record.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                  driver_sha=subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip(),
                  driver_dirty=bool(subprocess.check_output([*git, "status", "--porcelain"])))
    ledger.require(not record["driver_dirty"], "commit the driver before measuring")
    ledger.require(shutil.disk_usage(tempfile.gettempdir()).free >= 655*meter.MIB, "insufficient scratch")
    record["stage"] = "database"
    with tempfile.TemporaryDirectory(prefix="p01-") as raw, chdir(raw):
        root = Path(raw)
        env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR") if k in os.environ}
        env.update(HOME=raw, TMPDIR=raw, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   PGHOST=str(root/"socket"), PGDATABASE="postgres", PGCONNECT_TIMEOUT="2",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        with local.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            exercise(root, env, binary, record, workload, launch)
    record["stage"] = "finished"


def run(args, record):
    record["scope"] = scope()
    isolated(args, record, serial_workload)
    verify(record, binary_sha256=args.binary_sha256, source_sha=args.source_sha)


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def trial_cli(description, execute, validate, report):
    parser = argparse.ArgumentParser(description=description)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--source-sha", required=True)
    args = parser.parse_args()
    if bool(args.out) != bool(args.binary) or bool(args.verify) != bool(args.sha256):
        parser.error("use --out with --binary, or --verify with --sha256")
    signal.signal(signal.SIGTERM, interrupt)
    record = dict(stage="preflight")
    try:
        if args.out:
            ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT), "keep trial outside checkout")
            with open(args.out, "xb", opener=meter.private_open) as output:
                try:
                    execute(args, record)
                except (Exception, KeyboardInterrupt):
                    record["blocked_at"] = record["stage"]
                    record["stage"] = "blocked"
                    raise
                finally:
                    output.write(ledger.encode(record))
            data = ledger.encode(record)
        else:
            data = args.verify.read_bytes()
            ledger.require(ledger.digest(data) == args.sha256, "digest mismatch")
        summary = validate(ledger.decode(data), binary_sha256=args.binary_sha256, source_sha=args.source_sha)
        return report(summary, ledger.digest(data))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException,
            KeyboardInterrupt) as error:
        print("local trial blocked", record.get("blocked_at", "verification"), type(error).__name__, file=sys.stderr)
        return 2


def main():
    def report(_summary, digest):
        print(f"GitCrab only, {COUNT} timed GETs, sparse tails, sha256={digest}")
        return 0

    return trial_cli(__doc__, run, verify, report)


if __name__ == "__main__":
    raise SystemExit(main())
