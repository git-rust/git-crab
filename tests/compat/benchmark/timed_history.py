"""P02. Local GitCrab history diagnostics on two pinned projects with fresh curl processes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import budgets
import clients
import clients_git as local
import ledger
import samples
import samples_local as lab
import snapshot
import workload_profiles as plans


# First hash binds refs, tree and history. The second isolates the ordered 20 response IDs.
FROZEN = {
    "history-c8-v1": ("d0ccd38fc626316f6284844f6665989cc35df334a991bb32c0dd7f2ec9bb2441",
                      "057660abfb329e9592ea65ed3ea0eb6c1d052aa7637c54ea56b6ded968253a31"),
    "large-history-v1": ("efbc1db9499d181cea88abb0cfb17e3be74a4cd83ef1912b0a74772c8e2fc558",
                         "938a3f6168f4832d93e3609295c5986b94a2f2b923eca21fd4df9d208ac2d385"),
}
WINDOWS = {"warmup": 60, "timed": 300}
PROJECT = "history"
LIMIT = 1024*1024
CURL_TIMEOUT_S = 30


def scope(name):
    ledger.require(name in plans.HISTORY, "expected a history profile")
    spec = plans.load(name)
    return dict(profile=name, profile_sha256=plans.PINS[name], operation=spec["operation"],
                workload_sha256=ledger.digest(ledger.encode(plans.workload(spec))), role=spec["role"],
                clients=spec["clients"], transport="gitcrab-local-http", clock="host_monotonic_ns", retries=0,
                measurement="closed-loop-history-v2", connection="fresh", curl_timeout_s=CURL_TIMEOUT_S,
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS), capacity_verified=False)


def seed(name, repo):
    """Match the E7 Git seed, extending its deterministic byte stream and filename width."""
    spec = plans.load(name)["fixture"]
    count, size, branches = spec["commits"], spec["file_bytes"], spec["branches"]
    width = len(str(count-1))
    digits = len(str(branches-1))
    repo.mkdir(mode=0o700)
    plans.schema.git(repo, "init", "--bare", "--template=", "-b", "main")
    data = hashlib.shake_256(b"forge-e7-git\n").digest(count*size)
    chunks = []
    for i in range(count):
        message = f"Commit {i:0{width}}\n"
        chunks.append((f"commit refs/heads/main\nmark :{i+1}\n"
                       "committer Benchmark <bench@example.invalid> 1767225600 +0000\n"
                       f"data {len(message)}\n{message}\nM 100644 inline file-{i:0{width}}.bin\ndata {size}\n").encode())
        chunks.append(data[i*size:(i+1)*size]+b"\n")
    chunks.extend(f"reset refs/heads/feature-{i:0{digits}}\nfrom :{count-i}\n\n".encode() for i in range(1, branches))
    plans.schema.git(repo, "fast-import", "--quiet", data=b"".join(chunks))


def inspect(name, repo):
    info = plans.history_fixture(name, repo)
    plans.schema.git(repo, "fsck", "--full", "--strict")
    ids = plans.schema.git(repo, "rev-list", "--max-count=20", "main").decode().splitlines()
    info["history_sha256"] = ledger.digest(ledger.encode(ids))
    ledger.require((info["fixture_sha256"], info["history_sha256"]) == FROZEN[name], "different Git fixture")
    return info


def projection(body):
    try:
        rows = ledger.decode(body)
        if not isinstance(rows, list) or len(rows) != 20:
            return None
        ids = [row["id"] for row in rows]
        for oid in ids:
            ledger.hexadecimal(oid, 40)
        return ledger.digest(ledger.encode(ids))
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def transport(proc, port, pid, token, root):
    ledger.require(type(port) is int and 1024 <= port <= 65535 and samples.natural(pid) and pid > 0
                   and token and token.isascii() and token.isprintable(), "invalid endpoint")
    path = f"/api/v4/projects/{pid}/repository/commits?ref_name=main&per_page=20"
    command = ["curl", "-qSs", "--noproxy", "*", "--proto", "=http", "--max-time", str(CURL_TIMEOUT_S),
               "--max-filesize", str(LIMIT), "-H", "@-", "-w", "\n%{http_code}", f"http://127.0.0.1:{port}"+path]
    env = dict(PATH=os.environ["PATH"], HOME=str(root), LC_ALL="C")
    header = f"PRIVATE-TOKEN: {token}\n".encode()

    def fetch(row):
        ledger.require(proc.poll() is None, "lost application")
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as curl:
            row.update(pid=curl.pid, sent_ns=time.monotonic_ns())
            try:
                raw, _ = curl.communicate(header, timeout=CURL_TIMEOUT_S+5)
            except subprocess.TimeoutExpired:
                curl.kill()
                curl.communicate()
                raise
            row.update(end_ns=time.monotonic_ns(), exit=curl.returncode)
        body, _, code = raw.rpartition(b"\n")
        row.update(status=int(code) if re.fullmatch(rb"[0-9]{3}", code) else None,
                   received_bytes=len(body), history_sha256=projection(body))

    return fetch


def collect(name, record, fetch):
    schedule = plans.workload(plans.load(name))
    record["stages"] = {}

    def client(lane, calls, barrier, stage, window):
        lane.update(worker=threading.get_native_id(), ready_ns=time.monotonic_ns())
        barrier.wait(timeout=15)
        deadline = stage["released_ns"] + window*10**9
        scheduled = stage["released_ns"]
        for item in calls:
            start = time.monotonic_ns()
            if start >= deadline:
                return
            row = dict(**item, scheduled_ns=scheduled, start_ns=start)
            lane["attempts"].append(row)
            try:
                fetch(row)
            except (OSError, subprocess.SubprocessError) as error:
                row["error"] = type(error).__name__
            finally:
                scheduled = row.setdefault("end_ns", time.monotonic_ns())

    for label, window in WINDOWS.items():
        record["stage"] = label
        lanes = [dict(client=i, attempts=[]) for i in range(schedule["clients"])]
        stage = record["stages"][label] = dict(lanes=lanes)
        barrier = threading.Barrier(len(lanes), action=lambda s=stage: s.update(released_ns=time.monotonic_ns()))
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            jobs = [pool.submit(client, lane, calls, barrier, stage, window)
                    for lane, calls in zip(lanes, schedule[label], strict=True)]
            for job in jobs:
                job.result()


def phase_stats(lanes, release, end, overlap):
    """Project only complete, semantically correct trials onto the P01 counters."""
    window = end-release
    clients = []
    calls = []
    for lane in lanes:
        rows = lane["attempts"]
        calls.extend(dict(row, transport="ok", http_status=row["status"], semantic_ok=True) for row in rows)
        clients.append(dict(client=lane["client"], attempts=len(rows),
                            successful_bytes=sum(r["received_bytes"] for r in rows),
                            delay_ns=sum(r["start_ns"]-r["scheduled_ns"] for r in rows),
                            startup_ns=sum(r["sent_ns"]-r["start_ns"] for r in rows),
                            collection_ns=sum(r["end_ns"]-r["sent_ns"] for r in rows),
                            idle_ns=end-rows[-1]["end_ns"]))
    return dict(samples.statistics_for(calls, window),
                window_ns=window, first_overlap_ns=overlap, clients=clients,
                successful_bytes=sum(c["successful_bytes"] for c in clients),
                startup_ns=samples.nearest(r["sent_ns"]-r["start_ns"] for r in calls),
                collection_ns=samples.nearest(r["end_ns"]-r["sent_ns"] for r in calls),
                insufficient=[k for k, n in budgets.REQUIREMENTS.items() if len(calls) < n])


def summarize(name, stages):
    schedule = plans.workload(plans.load(name))
    ledger.fields(stages, WINDOWS)
    pids = set()
    end = 0
    summary = {}
    for label, seconds in WINDOWS.items():
        stage = stages[label]
        ledger.fields(stage, ("released_ns", "lanes"))
        release = stage["released_ns"]
        lanes = stage["lanes"]
        ledger.require(samples.natural(release) and end < release and len(lanes) == schedule["clients"],
                       "wrong phase or client count")
        previous_end = end
        workers = set()
        first = []
        for i, (lane, calls) in enumerate(zip(lanes, schedule[label], strict=True)):
            ledger.fields(lane, ("client", "worker", "ready_ns", "attempts"))
            worker = lane["worker"]
            ledger.require(samples.natural(worker) and worker > 0 and worker not in workers
                           and samples.natural(lane["client"]) and lane["client"] == i
                           and samples.natural(lane["ready_ns"]) and previous_end <= lane["ready_ns"] <= release
                           and len(lane["attempts"]) == len(calls), "invalid or missing client")
            workers.add(worker)
            last = release
            for row, item in zip(lane["attempts"], calls, strict=True):
                ledger.fields(row, (*item, "scheduled_ns", "start_ns", "sent_ns", "end_ns", "pid", "exit", "status",
                                    "received_bytes", "history_sha256"))
                ledger.require(samples.same(item, {k: row[k] for k in item}), "changed request")
                ledger.require(all(samples.natural(row[k]) for k in (
                    "scheduled_ns", "start_ns", "sent_ns", "end_ns", "pid", "exit", "status", "received_bytes"))
                    and 0 < row["pid"] and row["pid"] not in pids and row["exit"] == 0 and row["status"] == 200
                    and 0 < row["received_bytes"] <= LIMIT and row["history_sha256"] == FROZEN[name][1],
                    "failed history request")
                pids.add(row["pid"])
                ledger.require(row["scheduled_ns"] == last <= row["start_ns"]
                               <= row["sent_ns"] < row["end_ns"] <= release+seconds*10**9,
                               "invalid request timing")
                last = row["end_ns"]
            first.append(lane["attempts"][0])
            end = max(end, last)
        overlap = min(row["end_ns"] for row in first) - max(row["sent_ns"] for row in first)
        ledger.require(overlap > 0, "first requests did not overlap")
        summary[label] = phase_stats(lanes, release, end, overlap)
    return summary


def verify(record, *, profile, source_sha, binary_sha256):
    ledger.fields(record, ("scope", "driver_sha", "driver_dirty", "source_sha_declared", "binary_sha256",
                          "stage", "postgres", "tools", "no_ci", "source", "before", "after",
                          "roles_before", "roles_after", "stages", "summary"))
    ledger.hexadecimal(source_sha, 40)
    ledger.hexadecimal(binary_sha256)
    ledger.hexadecimal(record["driver_sha"], 40)
    ledger.require(samples.same(record["scope"], scope(profile)) and record["driver_dirty"] is False
                   and record["source_sha_declared"] == source_sha and record["binary_sha256"] == binary_sha256
                   and record["stage"] == "finished" and record["no_ci"] is True
                   and samples.natural(record["postgres"]) and 170000 <= record["postgres"] < 180000,
                   "unverified run")
    spec = plans.load(profile)
    ledger.fields(record["tools"], spec["tools"])
    for tool in record["tools"].values():
        ledger.fields(tool, ("version", "sha256"))
        ledger.hexadecimal(tool["sha256"])
        ledger.require(re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", tool["version"]), "unknown version")
    fixture = dict(spec["fixture"])
    del fixture["visibility"]
    fixture["fixture_sha256"], fixture["history_sha256"] = FROZEN[profile]
    ledger.require(all(samples.same(record[k], fixture) for k in ("source", "before", "after")), "fixture drift")
    roles = record["roles_before"]
    ledger.fields(roles, ("owner", "reporter", "project", "access_level", "private", "jobs_enabled"))
    ledger.require(samples.same(roles, record["roles_after"]) and roles["private"] is True
                   and roles["jobs_enabled"] is False and roles["owner"] != roles["reporter"]
                   and all(samples.natural(roles[k]) and roles[k] > 0 for k in ("owner", "reporter", "project", "access_level"))
                   and roles["access_level"] == 20, "wrong actor or project")
    summary = summarize(profile, record["stages"])
    ledger.require(samples.same(summary, record["summary"]), "wrong summary")
    return summary


def roles(proc, port, owner, reader, project_id, remote):
    creator = local.api(proc, port, owner, "/user")
    reporter = local.api(proc, port, reader, "/user")
    for actor, username in ((creator, lab.OWNER), (reporter, local.READER)):
        ledger.require(actor.get("username") == username and actor.get("is_admin", False) is False
                       and samples.natural(actor.get("id")) and actor["id"] > 0, "unexpected account")
    path = f"/projects/{project_id}"
    member = local.api(proc, port, owner, path+f"/members/{reporter['id']}")
    project = local.api(proc, port, reader, path)
    ledger.require(creator["id"] != reporter["id"] and member["id"] == reporter["id"]
                   and member["access_level"] == 20 and project["id"] == project_id
                   and project["path_with_namespace"] == lab.OWNER+"/"+PROJECT
                   and project["default_branch"] == "main" and project["http_url_to_repo"] == remote
                   and project["visibility"] == "private" and project["builds_access_level"] == "disabled"
                   and project["jobs_enabled"] is False, "unexpected membership or project")
    return dict(owner=creator["id"], reporter=reporter["id"], project=project_id,
                access_level=member["access_level"], private=True, jobs_enabled=project["jobs_enabled"])


def tools():
    git = clients.installed("git")
    curl = shutil.which("curl")
    ledger.require(git and git["version"] and curl, "missing client")
    probe = subprocess.run([curl, "-q", "--version"], env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL,
                           capture_output=True, check=True, text=True, timeout=5)
    program, version = probe.stdout.split()[:2]
    ledger.require(program == "curl", "unexpected curl")
    return dict(git=git, curl=dict(version=version, sha256=clients.digest(curl)))


def workload(proc, port, token, record, *, root, env, binary):
    name = record["scope"]["profile"]
    record["stage"] = "accounts"
    reader = snapshot.invoke(env, str(binary), "create-user", local.READER).decode().strip()
    ledger.require(reader and reader != token, "missing reporter")
    uid = local.api(proc, port, reader, "/user")["id"]
    project = local.api(proc, port, token, "/projects", dict(
        name=PROJECT, path=PROJECT, visibility="private", default_branch="main", initialize_with_readme=False,
        auto_devops_enabled=False, builds_access_level="disabled"))
    pid = project["id"]
    ledger.require(all(samples.natural(n) and n > 0 for n in (uid, pid)) and project["visibility"] == "private",
                   "wrong private project")
    grant = local.api(proc, port, token, f"/projects/{pid}/members", dict(user_id=uid, access_level=20))
    ledger.require(grant["id"] == uid and grant["access_level"] == 20, "failed to grant reporter")
    remote = local.git_ops._remote(f"http://127.0.0.1:{port}", lab.OWNER+"/"+PROJECT)
    source = root/"source"
    record["stage"] = "seed"
    seed(name, source)
    record["source"] = inspect(name, source)
    git_env = local.git_ops._environment(root)
    writer = git_env | local.git_ops._auth(lab.OWNER, token) | {"GIT_ALLOW_PROTOCOL": "http"}
    readonly = local.environment(root, "http", "reporter", {"reporter": reader})
    record["stage"] = "push"
    ledger.require(proc.poll() is None and not local.git_ops._local(source, writer, "ls-remote", "--refs", remote),
                   "nonempty fixture")
    local.git_ops._local(source, writer, "push", "--atomic", "--all", remote)
    for label in ("before", "after"):
        record["stage"] = label
        record["roles_"+label] = roles(proc, port, token, reader, pid, remote)
        repo = root/label
        local.git_ops._local(root, readonly, "clone", "--bare", "--no-tags", remote, str(repo))
        local.check_origin(repo, git_env, remote)
        record[label] = inspect(name, repo)
        if label == "before":
            collect(name, record, transport(proc, port, pid, reader, root))
    record["stage"] = "assessment"
    ledger.require(record["tools"] == tools(), "client changed")
    record["summary"] = summarize(name, record["stages"])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    cli.add_argument("--profile", choices=plans.HISTORY, required=True)
    cli.add_argument("--binary", type=Path)
    cli.add_argument("--binary-sha256", required=True)
    cli.add_argument("--source-sha", required=True)
    cli.add_argument("--sha256")
    args = cli.parse_args(argv)
    if bool(args.out) != bool(args.binary) or bool(args.verify) != bool(args.sha256):
        cli.error("use --out with --binary, or --verify with --sha256")
    pins = dict(profile=args.profile, source_sha=args.source_sha, binary_sha256=args.binary_sha256)
    record = dict(stage="preflight")
    try:
        if args.out:
            ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT)
                           and all(key not in os.environ for key in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS")),
                           "use an isolated lab and private output")
            with open(args.out, "xb", opener=lab.meter.private_open) as output:
                try:
                    record.update(scope=scope(args.profile), tools=tools())
                    lab.isolated(args, record, workload)
                    verify(record, **pins)
                except (Exception, KeyboardInterrupt):
                    record["blocked_at"] = record["stage"]
                    record["stage"] = "blocked"
                    raise
                finally:
                    raw = ledger.encode(record)
                    output.write(raw)
        else:
            raw = ledger.read_file(args.verify.parent, args.verify.name)
            ledger.require(ledger.digest(raw) == args.sha256, "receipt mismatch")
        summary = verify(ledger.decode(raw), **pins)
        print(ledger.encode(dict(profile=args.profile, sha256=ledger.digest(raw), summary=summary,
                                 paired=False, capacity_verified=False)).decode().strip())
        return 0
    except (Exception, KeyboardInterrupt) as error:
        print("local history blocked", record.get("blocked_at", "verification"), type(error).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lab.interrupt)
    raise SystemExit(main())
