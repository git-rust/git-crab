"""P02. Measure pinned Reporter Git LFS fetches on one disposable local GitCrab."""
import argparse
import http.client
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

import budgets
import clients
import clients_git as harness
import ledger
import memory_trace as meter
import samples
import samples_local as local
import snapshot
import workload_profiles as profiles

git = harness.git_ops
PROFILE = "lfs-fetch-v1"
SPEC = profiles.load(PROFILE)
SELECTED = SPEC["fixture"]["path"]
OTHER = "assets/Other Model.bin"
READER = "swapreader"
PROJECT = "swap-lab/sample"
PLAN = dict(roles=("app",), max_gap_ns=10_000_000_000)
STRIDE = SPEC["timed"] // (meter.SLOTS - 1)


def scope():
    return dict(schema="local-lfs-v1", profile=PROFILE, profile_sha256=profiles.PINS[PROFILE],
                target="rust", paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                capacity_verified=False, role=SPEC["role"], transport="loopback HTTP",
                clock="perf_counter_ns", trace_stride=STRIDE, max_gap_ns=PLAN["max_gap_ns"])


def payload(path):
    fixture = SPEC["fixture"]
    return (fixture["seed"].encode() + b"\0" + path.encode() + b"\r\n") * fixture["repeats"]


def objects():
    result = {}
    for path in (SELECTED, OTHER):
        data = payload(path)
        result[path] = dict(oid=ledger.digest(data), size=len(data))
    return result


def check_settings(settings, remote, store):
    lines = settings.splitlines()
    endpoints = [line.split()[0] for line in lines if line.startswith("Endpoint")]
    media = [line for line in lines if line.startswith("LocalMediaDir=")]
    references = [line for line in lines if line.startswith("LocalReferenceDirs=")]
    ledger.require(endpoints == ["Endpoint=" + remote + "/info/lfs"]
                   and media == [f"LocalMediaDir={store}/objects"] and references == ["LocalReferenceDirs="],
                   "unexpected LFS endpoint or storage")


def inspect_store(store, *, empty, expected=None):
    """Require a private regular file at the canonical path and no other media."""
    media = store / "objects"
    ledger.require(store.resolve() == store and store.is_dir(), "indirect storage")
    pending, files = [media], []
    if empty and not media.exists() and not media.is_symlink():
        return None
    while pending:
        directory = pending.pop()
        ledger.require(not directory.is_symlink() and directory.is_dir(), "indirect media")
        for item in directory.iterdir():
            ledger.require(not item.is_symlink(), "linked media")
            if item.is_dir():
                pending.append(item)
            else:
                files.append(item)
    if empty:
        ledger.require(not files, "warm LFS store")
        return None
    if expected is None:
        expected = payload(SELECTED)
    oid = ledger.digest(expected)
    target = media / oid[:2] / oid[2:4] / oid
    ledger.require(files == [target] and target.is_file() and target.stat().st_nlink == 1
                   and target.stat().st_size == len(expected), "unexpected object inventory")
    data = target.read_bytes()
    ledger.require(data == expected, "wrong object bytes")
    return dict(oid=ledger.digest(data), size=len(data), object_count=len(files))


def fetch(repo, env, remote, store):
    store.mkdir()
    identity = store.stat()
    config = ("-c", f"lfs.storage={store}")
    check_settings(git._local(repo, env, *config, "lfs", "env").decode(), remote, store)
    inspect_store(store, empty=True)
    start = time.perf_counter_ns()
    git._local(repo, env, *config, "lfs", "fetch", "--include=" + SELECTED, "origin", "main")
    end = time.perf_counter_ns()
    observed = inspect_store(store, empty=False)
    ledger.require(store.stat().st_ino == identity.st_ino and store.stat().st_dev == identity.st_dev,
                   "store changed during fetch")
    return dict(observed, empty_local_store=True, start_ns=start, end_ns=end, exit=0,
                store_sha256=ledger.digest(ledger.encode([identity.st_dev, identity.st_ino])))


def summarize(rows, memory):
    plan = profiles.workload(SPEC)
    expected = [dict(request, stage=stage, exit=0, object_count=1)
                for stage in ("warmup", "timed") for request in plan[stage][0]]
    ledger.require(isinstance(rows, list) and len(rows) == len(expected), "missing or extra requests")
    stores = set()
    last = 0
    for row, want in zip(rows, expected):
        ledger.fields(row, (*want, "start_ns", "end_ns", "store_sha256"))
        ledger.require(samples.same(want, {key: row[key] for key in want}), "wrong request or result")
        ledger.hexadecimal(row["store_sha256"])
        ledger.require(row["store_sha256"] not in stores, "repeated store")
        stores.add(row["store_sha256"])
        ledger.require(samples.natural(row["start_ns"]) and samples.natural(row["end_ns"])
                       and last <= row["start_ns"] < row["end_ns"], "invalid or overlapping interval")
        last = row["end_ns"]
    meter.verify(memory, **PLAN)
    for slot, frame in enumerate(memory["raw"]["frames"]):
        at = SPEC["warmup"] + slot*STRIDE
        member = frame["members"]["app"]
        ledger.require(rows[at-1]["end_ns"] <= member["start_ns"]
                       and (at == len(rows) or member["end_ns"] <= rows[at]["start_ns"]), "trace alignment")
    timed = rows[SPEC["warmup"]:]
    window = timed[-1]["end_ns"] - timed[0]["start_ns"]
    size = sum(row["size"] for row in timed)
    return dict(warmup=SPEC["warmup"], successes=len(timed), successful_bytes=size, window_ns=window,
                successful_bytes_per_s=size*1_000_000_000//window, successful_rps=len(timed)*1e9/window,
                latency_ns=samples.nearest([row["end_ns"] - row["start_ns"] for row in timed]),
                insufficient=[key for key, floor in budgets.REQUIREMENTS.items() if len(timed) < floor])


def check_tools(tools):
    ledger.fields(tools, SPEC["tools"])
    for tool in tools.values():
        ledger.fields(tool, ("version", "sha256"))
        ledger.hexadecimal(tool["sha256"])
        ledger.require(isinstance(tool["version"], str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", tool["version"]),
                       "use exact numeric client versions")


def verify(record, *, binary_sha256, source_sha):
    ledger.fields(record, ("scope", "driver_sha", "driver_dirty", "source_sha_declared", "binary_sha256",
                           "postgres", "fixture_sha256", "clients", "requests", "memory", "summary", "stage", "no_ci"))
    ledger.hexadecimal(record["driver_sha"], 40)
    ledger.hexadecimal(binary_sha256)
    ledger.hexadecimal(source_sha, 40)
    ledger.require(samples.same(record["scope"], scope()) and record["driver_dirty"] is False
                   and record["stage"] == "finished" and record["no_ci"] is True
                   and record["binary_sha256"] == binary_sha256 and record["source_sha_declared"] == source_sha
                   and samples.natural(record["postgres"]) and 170000 <= record["postgres"] < 180000,
                   "wrong or incomplete local run")
    check_tools(record["clients"])
    stamps = record["fixture_sha256"]
    ledger.require(isinstance(stamps, list) and len(stamps) == 2 and stamps[0] == stamps[1], "fixture changed")
    ledger.hexadecimal(stamps[0])
    summary = summarize(record["requests"], record["memory"])
    ledger.require(samples.same(record["summary"], summary), "summary changed")
    return summary


def credentials(root, base, user, token):
    helper = (
        '!f() { if [ "$1" = get ]; then printf "username=%s\\npassword=%s\\n" '
        '"$LFS_USER" "$LFS_TOKEN"; fi; }; f'
    )
    return git._environment(root) | dict(
        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"credential.{base}.helper", GIT_CONFIG_VALUE_0=helper,
        GIT_ALLOW_PROTOCOL="http", GIT_LFS_SKIP_SMUDGE="1", LFS_USER=user, LFS_TOKEN=token,
    )


def batch(port, token):
    """Prove both objects are available without populating the client's cache."""
    remote = git._remote(f"http://127.0.0.1:{port}", PROJECT)
    expected = list(objects().values())
    data = ledger.encode(dict(operation="download", transfers=["basic"], objects=expected))
    headers = {"Authorization": harness.smoke.auth(READER, token), "Content-Type": "application/vnd.git-lfs+json"}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        connection.request("POST", f"/{PROJECT}.git/info/lfs/objects/batch", body=data, headers=headers)
        response = connection.getresponse()
        ledger.require(response.status == 200, "LFS batch unavailable")
        observed = ledger.decode(response.read())
    finally:
        connection.close()
    rows = [dict(obj, actions=dict(download=dict(href=remote+"/info/lfs/objects/"+obj["oid"]))) for obj in expected]
    ledger.require(isinstance(observed, dict) and samples.same(observed.get("objects"), rows),
                   "wrong remote object inventory")


def fingerprint(proc, port, owner, reader, pid, uid, head):
    path = f"/projects/{pid}"
    actor = harness.api(proc, port, reader, "/user")
    member = harness.api(proc, port, owner, f"{path}/members/all/{uid}")
    project = harness.api(proc, port, reader, path)
    branch = harness.api(proc, port, reader, path + "/repository/branches/main")
    remote = git._remote(f"http://127.0.0.1:{port}", PROJECT)
    ledger.require(actor.get("username") == READER and actor.get("is_admin", False) is False
                   and samples.same([actor.get("id"), member.get("id"), member.get("access_level")], [uid, uid, 20])
                   and samples.semantic("project", project, None) and project["id"] == pid
                   and project.get("http_url_to_repo") == remote and project.get("default_branch") == "main"
                   and branch.get("name") == "main" and branch.get("can_push") is False
                   and isinstance(branch.get("commit"), dict) and branch["commit"].get("id") == head,
                   "wrong Reporter or project")
    batch(port, reader)
    return ledger.digest(ledger.encode([pid, uid, head, objects()]))


def publish(root, env, remote):
    repo = root/"writer"
    git._local(root, env, "clone", "--template=", "--branch", "main", remote, "writer")
    harness.check_origin(repo, env, remote)
    git._local(repo, env, "lfs", "install", "--local", "--skip-repo", "--skip-smudge")
    git._local(repo, env, "lfs", "track", "--lockable", "*.bin")
    (repo/"assets").mkdir()
    descriptors = objects()
    for path in descriptors:
        (repo/path).write_bytes(payload(path))
    git._local(repo, env, "add", ".gitattributes", "assets")
    git._local(repo, env, "commit", "-m", "Publish LFS pointers [skip ci]")
    git._local(repo, env, "lfs", "push", "--object-id", "origin", *(obj["oid"] for obj in descriptors.values()))
    git._local(repo, env, "push", "origin", "main")
    head = git._local(repo, env, "rev-parse", "HEAD").decode().strip()
    ledger.hexadecimal(head, 40)
    return head


def check_clone(repo, env, remote, head):
    harness.check_origin(repo, env, remote)
    for ref in ("HEAD", "refs/heads/main", "refs/remotes/origin/main"):
        ledger.require(git._local(repo, env, "rev-parse", ref).decode().strip() == head, "wrong local main")
    for path, obj in objects().items():
        pointer = (f"version https://git-lfs.github.com/spec/v1\n"
                   f"oid sha256:{obj['oid']}\nsize {obj['size']}\n").encode()
        ledger.require(git._local(repo, env, "show", "HEAD:" + path) == pointer, "wrong LFS pointer")


def workload(proc, port, token, record, *, root, env, binary):
    record["stage"] = "fixture"
    owner, project = local.project_fixture(proc, port, token)
    pid = project["id"]
    reader = snapshot.invoke(env, str(binary), "create-user", READER).decode().strip()
    ledger.require(reader and reader != token, "missing Reporter")
    uid = harness.api(proc, port, reader, "/user").get("id")
    ledger.require(samples.semantic("user", owner, None) and samples.natural(uid)
                   and uid > 0 and uid != owner["id"], "wrong actor")
    harness.api(proc, port, token, f"/projects/{pid}/members", dict(user_id=uid, access_level=20))
    base = f"http://127.0.0.1:{port}"
    remote = git._remote(base, PROJECT)
    record["stage"] = "publish"
    head = publish(root, credentials(root, base, local.OWNER, token), remote)
    record["stage"] = "reporter"
    auth = credentials(root, base, READER, reader)
    repo = root / "reader"
    git._local(root, auth, "clone", "--template=", "--no-checkout", "--branch", "main", remote, "reader")
    check_clone(repo, auth, remote, head)
    stamps = record["fixture_sha256"] = [fingerprint(proc, port, token, reader, pid, uid, head)]
    probe = meter.Probe(proc)
    rows = record["requests"] = []
    for stage in ("warmup", "timed"):
        record["stage"] = stage
        for attempt in range(SPEC[stage]):
            if stage == "timed" and attempt % STRIDE == 0:
                probe()
            serial = len(rows)+1
            result = fetch(repo, auth, remote, root / f"store-{serial}")
            rows.append(dict(result, stage=stage, client=0, attempt=attempt, serial=serial))
    probe()
    record["stage"] = "recheck"
    check_clone(repo, auth, remote, head)
    stamps.append(fingerprint(proc, port, token, reader, pid, uid, head))
    memory = record["memory"] = dict(raw=probe.raw, summary=meter.summarize(probe.raw, **PLAN))
    record["summary"] = summarize(rows, memory)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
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
    signal.signal(signal.SIGTERM, local.interrupt)
    record = dict(stage="preflight", scope=scope())
    pins = dict(binary_sha256=args.binary_sha256, source_sha=args.source_sha)
    try:
        if args.out:
            ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT), "keep trial outside checkout")
            with open(args.out, "xb", opener=meter.private_open) as output:
                try:
                    tools = {name: clients.installed(name) for name in SPEC["tools"]}
                    check_tools(tools)
                    record["clients"] = tools
                    local.isolated(args, record, workload)
                    verify(record, **pins)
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
        result = verify(ledger.decode(data), **pins)
        print(f"GitCrab only, {result['successes']} timed LFS fetches, sparse p99, sha256={ledger.digest(data)}")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException,
            harness.Difference, KeyboardInterrupt) as error:
        print("local LFS trial blocked", record.get("blocked_at", "verification"), type(error).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
