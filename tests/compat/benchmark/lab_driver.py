#!/usr/bin/env python3
"""Plan, check or supervise a new disposable direct DB Swap run on Linux."""
import argparse
import contextlib
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import clients as transport
import lab_build
import ledger
import samples as timings
import schema
from snapshot import CheckpointError

ROOT = Path(__file__).resolve().parents[3]
SWAP = ROOT / "tests/compat/db_swap"
sys.path.insert(0, str(SWAP))
import compare  # noqa: E402
import lab  # noqa: E402
import runtime_probe  # noqa: E402
import upstream  # noqa: E402

SOCKET = Path("/var/run/docker.sock")
LOCAL = "unix://" + str(SOCKET)
GIB = 1 << 30
MIN_DISK = 12 * GIB
MIN_MEMORY = 8 * GIB
CAPACITY = {"available_memory": MIN_MEMORY, "free_docker": MIN_DISK,
            "free_scratch": MIN_DISK}
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, subprocess.SubprocessError)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def plan(samples):
    cases = (SWAP / "cases.json").read_bytes()
    return dict(driver="db_swap", version="19.6.2", ce=lab.PIN, image=lab.IMAGE,
                image_id=lab.DIGEST, samples=samples, cases_sha256=ledger.digest(cases),
                cases=ledger.decode(cases),
                stages=["seed.ce", "seed.rust", "freeze", "B.ce_to_rust", "C.rust_to_ce",
                        "report", "teardown"], min_disk_bytes=MIN_DISK, min_memory_bytes=MIN_MEMORY)


# Keep stateful calls inside each workload.run block together. Measurement follows all writes.
REPLAY_BLOCKS = (
    ("fixture", ("fixture.",), ()),
    ("accounts", ("auth.", "users."), ("fixture",)),
    ("project", ("groups.", "projects."), ("accounts",)),
    ("git", ("git.",), ("project",)),
    ("issues", ("labels.", "issues."), ("project",)),
    ("mr", ("mr.",), ("git",)),
    ("measure", ("perf.",), ("issues", "mr")),
)


def focus_plan(samples, selectors):
    """Expand exact DB Swap replay IDs for offline diagnosis on both legs."""
    full = plan(samples)
    cases = full["cases"]
    ledger.fields(cases, ("seed", "replay"))
    for names in cases.values():
        ledger.require(isinstance(names, list) and names and names == sorted(set(names)), "invalid case list")
        for case in names:
            ledger.token(case)
    replay = cases["replay"]
    requested = set(selectors)
    ledger.require(requested and len(requested) == len(selectors) and requested.issubset(replay),
                   "expected unique replay cases")
    blocks = {}
    for name, prefixes, requires in REPLAY_BLOCKS:
        members = [case for case in replay if case.startswith(prefixes)]
        ledger.require(members and set(requires) <= blocks.keys(), "missing replay dependency")
        blocks[name] = dict(name=name, requires=list(requires), cases=members)
    ledger.require(sorted(case for block in blocks.values() for case in block["cases"]) == replay
                   and set(upstream.SCHEMAS).issubset(replay), "unmapped replay cases")
    needed = {name for name, block in blocks.items() if requested.intersection(block["cases"])}
    for name in reversed(blocks):
        if name in needed:
            needed.update(blocks[name]["requires"])
    selected = [block for name, block in blocks.items() if name in needed]
    retained = {case for block in selected for case in block["cases"]}
    metadata = {k: v for k, v in full.items() if k != "cases"}
    return dict(metadata, kind="db_swap_replay_focus", full_plan_sha256=ledger.digest(ledger.encode(full)),
                requested=sorted(requested), seed=cases["seed"], replay=selected,
                omitted=sorted(set(replay) - retained),
                schemas={case: schema for case, schema in upstream.SCHEMAS.items() if case in retained},
                executed=False, behavioral_passes=0, release=False)


def environment(args, scratch):
    # No inherited client configuration, endpoints, Git credentials or tokens.
    carry = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    return dict(carry, HOME=str(scratch), TMPDIR=str(scratch), LC_ALL="C", LANG="C", TZ="UTC",
                GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
                GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", DOCKER_HOST=LOCAL,
                SWAP_CE_SOURCE=str(args.ce_source), FORGE_SOURCE=str(ROOT), FORGE_BIN=str(args.binary),
                SWAP_LAB_JOURNAL=str(args.out / "journal.jsonl"))


def probe(env, *command):
    return subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=30, check=True).stdout.strip()


def sqlx_digest(candidate):
    """Bind each version to its recorded SHA-384, in numeric order without a trailing newline."""
    try:
        expected = schema.native_sources(candidate)
    except CheckpointError as error:
        raise ValueError("unavailable candidate migrations") from error
    return ledger.digest("\n".join(f"{version}:{expected[version]['sha384']}" for version in sorted(expected)).encode())


def check_sources(args, env, facts):
    def git(path, *command):
        return probe(env, "git", "-C", path, *command)

    if git(ROOT, "rev-parse", "HEAD") != args.candidate or git(ROOT, "status", "--porcelain"):
        return "candidate_revision"
    if not os.access(args.binary, os.X_OK) or digest(args.binary) != args.binary_sha256:
        return "candidate_binary"
    migrations = git(ROOT, "ls-tree", "-r", "HEAD", "migrations").splitlines()
    if not migrations or not all((ROOT / line.split("\t")[1]).is_file() for line in migrations):
        return "migrations"
    facts.update(migrations=len(migrations), migrations_tree=git(ROOT, "rev-parse", "HEAD:migrations"))
    ce = args.ce_source
    schemas = ce / "spec/fixtures/api/schemas/public_api/v4"
    if (git(ce, "rev-parse", "HEAD") != lab.PIN or git(ce, "status", "--porcelain")
            or not all((schemas / (name + ".json")).is_file() for name in upstream.SCHEMAS.values())):
        return "ce_revision_or_schemas"
    helper = ROOT / "tools/ce"
    expected = git(ROOT, "rev-parse", "HEAD:tools/ce")
    if (not (helper / "api/schemas.rb").is_file() or git(helper, "rev-parse", "HEAD") != expected
            or git(helper, "status", "--porcelain")):
        return "ce_validator_revision"
    facts["validator"] = expected
    facts["sqlx_sha256"] = sqlx_digest(args.candidate)
    return None


PG_TOOLS = ("postgres", "initdb", "pg_dump", "psql", "pg_isready")
PG_VERSION = r"[1-9][0-9]+\.(?:0|[1-9][0-9]{0,3})"


def pg_client(env, tool):
    line = probe(env, tool, "--version")
    match = re.fullmatch(re.escape(tool) + r" \(PostgreSQL\) (" + PG_VERSION + r")(?: [^\n]+)?", line)
    if not match:
        raise ValueError("unexpected PostgreSQL tool or version")
    return match[1]


def postgres_version(clients):
    for tool in PG_TOOLS:
        ledger.require(re.fullmatch(PG_VERSION, clients[tool]), "invalid PostgreSQL version")
    major, patch = map(int, clients["postgres"].split("."))
    ledger.require(int(clients["initdb"].split(".")[0]) == major, "initdb and postgres majors differ")
    ledger.require(int(clients["pg_dump"].split(".")[0]) >= major, "pg_dump older than server major")
    return major * 10000 + patch


def verify_pg_clients(tools, versions):
    ledger.fields(tools, PG_TOOLS)
    for name in PG_TOOLS:
        item = tools[name]
        ledger.fields(item, ("version", "sha256"))
        ledger.hexadecimal(item["sha256"])
        ledger.require(item["version"] == versions[name], "different PostgreSQL version")
    postgres_version(versions)


def pg_clients(env):
    tools = {}
    for name in PG_TOOLS:
        selected = shutil.which(name, path=env["PATH"])
        ledger.require(selected and Path(selected).is_absolute(), "missing PostgreSQL launcher")
        path = Path(selected)
        before = digest(path)
        version = pg_client(env, name)
        ledger.require(shutil.which(name, path=env["PATH"]) == selected and digest(path) == before,
                       "PostgreSQL launcher changed during probe")
        tools[name] = dict(version=version, sha256=before)
    return tools


def check_pg_clients(env, facts):
    tools = pg_clients(env)
    if "postgres" in facts.get("clients", {}):
        verify_pg_clients(tools, facts["clients"])
    facts["pg_clients"] = tools
    return None


GIT_TOOLS = ("git", "ssh", "ssh-keygen")


def verify_git_clients(tools, version):
    ledger.fields(tools, GIT_TOOLS)
    for name in GIT_TOOLS:
        item = tools[name]
        ledger.fields(item, ("version", "sha256"))
        pattern = r"[0-9]+(?:[.][0-9]+)+" if name == "git" else r"[0-9]+[.][0-9]+p[0-9]+"
        ledger.require(isinstance(item["version"], str) and re.fullmatch(pattern, item["version"]),
                       "invalid Git or OpenSSH version")
        ledger.hexadecimal(item["sha256"])
    ledger.require(tools["git"]["version"] == version and tools["ssh"]["version"] == tools["ssh-keygen"]["version"],
                   "inconsistent transport versions")


def git_clients(env):
    # T05 resolves executables on the current PATH in an isolated home.
    ledger.require(env["PATH"] == os.environ["PATH"], "changed launch PATH")
    tools = {name: transport.installed(name) for name in GIT_TOOLS}
    ledger.require(isinstance(tools["git"], dict), "missing Git")
    verify_git_clients(tools, tools["git"].get("version"))
    return tools


def check_git_clients(env, facts):
    tools = git_clients(env)
    if "git" in facts.get("clients", {}):
        verify_git_clients(tools, facts["clients"]["git"])
    facts["git_clients"] = tools
    return None


def check_runtime(env, facts):
    if (os.geteuid() == 0 or sys.version_info < (3, 12) or sys.platform != "linux"
            or platform.machine() != "x86_64"):
        return "requires_nonroot_linux_amd64_python312"
    tools = ("git", "ssh", "ssh-keygen", "docker", "bash", *PG_TOOLS, "ruby", "tar", "sha256sum")
    missing = [tool for tool in tools if not shutil.which(tool, path=env["PATH"])]
    if missing:
        return "missing_" + "_".join(missing)
    versions = facts["clients"] = {"python": platform.python_version()}
    for tool in ("git", "docker", "ruby"):
        match = re.search(r"\b\d+(?:\.\d+)+", probe(env, tool, "--version"))
        if not match:
            return "version_" + tool
        versions[tool] = match[0]
    try:
        versions.update({tool: pg_client(env, tool) for tool in PG_TOOLS})
        postgres_version(versions)
    except (ValueError, OSError, subprocess.SubprocessError):
        return "postgres_toolchain"
    try:
        probe(env, "ruby", "-e", "gem 'json_schemer', '= 2.4.0'; require 'json_schemer'")
    except (OSError, subprocess.SubprocessError):
        return "ruby_json_schemer_probe"
    versions["json_schemer"] = "2.4.0"
    return None


def memory_headroom():
    """Bound host memory by remaining capacity at every visible level of the worker's hierarchy."""
    available = int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) * 1024
    membership = Path("/proc/self/cgroup")
    original = membership.read_text()
    legacy, unified = [], []
    for line in original.splitlines():
        hierarchy, controllers, group = line.split(":", 2)
        if "memory" in controllers.split(","):
            legacy.append(group)
        elif hierarchy == "0" and not controllers:
            unified.append(group)
    # Hybrid systems may assign the memory controller to v1.
    selected = legacy or unified
    ledger.require(len(selected) == 1 and len(unified) <= 1, "ambiguous memory hierarchy")
    root = Path("/sys/fs/cgroup")
    if legacy:
        root = root / "memory"
        maximum, usage = "memory.limit_in_bytes", "memory.usage_in_bytes"
    else:
        ledger.require((root / "cgroup.controllers").is_file(), "missing unified mount")
        maximum, usage = "memory.max", "memory.current"
    name = selected[0]
    ledger.require(name.startswith("/") and ".." not in name.split("/"), "invalid cgroup path")
    group = root / name.lstrip("/")
    ledger.require(group.resolve(strict=True) == group and group.is_dir(), "indirect cgroup")
    while True:
        try:
            limit = (group / maximum).read_text().strip()
        except FileNotFoundError:
            # The v2 root and undelegated descendants may have no memory controller.
            if legacy or not group.is_dir() or (group / usage).exists():
                raise
            limit = "max"
        if legacy or limit != "max":
            used = (group / usage).read_text().strip()
            ledger.require(limit.isdecimal() and used.isdecimal(), "invalid memory counters")
            available = min(available, max(0, int(limit) - int(used)))
        if group == root:
            break
        group = group.parent
    ledger.require(membership.read_text() == original, "memory hierarchy changed")
    return available


def check_capacity(env, facts):
    available = memory_headroom()
    facts["available_memory"] = available
    facts["free_scratch"] = shutil.disk_usage(env["TMPDIR"]).free
    facts["memory_shortfall"] = max(0, MIN_MEMORY - available)
    facts["scratch_shortfall"] = max(0, MIN_DISK - facts["free_scratch"])
    if available < MIN_MEMORY:
        return "memory"
    if facts["free_scratch"] < MIN_DISK:
        return "scratch_space"
    # Check simultaneous capacity. Docker and the native server bind their own ports later.
    with contextlib.ExitStack() as stack:
        for _ in range(4):
            stack.enter_context(socket.socket()).bind(("127.0.0.1", 0))
    return None


def verify_engine(engine):
    ledger.fields(engine, ("os", "arch", "version", "memory_bytes"))
    ledger.require(engine["os"] == "linux" and engine["arch"] in ("amd64", "x86_64"),
                   "unsupported Docker platform")
    ledger.require(isinstance(engine["version"], str)
                   and re.fullmatch(r"[0-9]+(?:\.[0-9]+)+(?:[-+][A-Za-z0-9.+~-]+)?", engine["version"]),
                   "invalid Docker server version")
    ledger.require(type(engine["memory_bytes"]) is int and engine["memory_bytes"] >= 0,
                   "invalid Docker memory")


def engine_info(env):
    query = ('{"root":{{json .DockerRootDir}},"engine":{"os":{{json .OSType}},"arch":{{json .Architecture}},'
             '"version":{{json .ServerVersion}},"memory_bytes":{{json .MemTotal}}}}')
    info = ledger.decode(probe(env, "docker", "info", "--format", query))
    ledger.fields(info, ("root", "engine"))
    verify_engine(info["engine"])
    return info["root"], info["engine"]


def check_engine(env, facts):
    if not SOCKET.is_socket():
        return "docker_socket"
    try:
        image = probe(env, "docker", "image", "inspect", "--format", "{{.Id}}", lab.IMAGE)
    except subprocess.TimeoutExpired:
        return "docker_image_timeout"
    except subprocess.CalledProcessError as error:
        missing = f"Error response from daemon: No such image: {lab.IMAGE}"
        if error.returncode == 1 and error.stdout in ("", "\n") and error.stderr in (missing, missing + "\n"):
            return "docker_image_missing"
        return "docker_image_probe"
    except (OSError, subprocess.SubprocessError):
        return "docker_image_probe"
    if image != lab.DIGEST:
        return "ce_image"
    facts["image_id"] = lab.DIGEST
    try:
        root, engine = engine_info(env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "docker_info_probe"
    facts["docker_engine"] = engine
    if engine["memory_bytes"] < MIN_MEMORY:
        return "docker_memory"
    if not isinstance(root, str) or not Path(root).is_absolute():
        return "docker_storage"
    try:
        facts["free_docker"] = shutil.disk_usage(root).free
    except PermissionError:
        return "docker_storage_permission"
    except OSError:
        return "docker_storage_unavailable"
    facts["docker_shortfall"] = max(0, MIN_DISK - facts["free_docker"])
    if facts["free_docker"] < MIN_DISK:
        return "docker_space"
    return None


def check_build(args, facts):
    if args.build_receipt is not None:
        if (args.binary.name != "forge-server"
                or lab_build.verify(args.candidate, args.binary.parent, args.build_receipt) != args.binary_sha256):
            return "candidate_build"
        facts["build_receipt"] = args.build_receipt
    return None


def preflight(args, env):
    facts = dict(gitcrab=args.candidate, binary_sha256=args.binary_sha256, arch=platform.machine(),
                 locale=env["LC_ALL"], timezone=env["TZ"])
    blockers = []
    for label, check in (("runtime", lambda: check_runtime(env, facts)),
                         ("pg_clients", lambda: check_pg_clients(env, facts)),
                         ("git_clients", lambda: check_git_clients(env, facts)),
                         ("sources", lambda: check_sources(args, env, facts)),
                         ("build", lambda: check_build(args, facts)),
                         ("capacity", lambda: check_capacity(env, facts)),
                         ("engine", lambda: check_engine(env, facts))):
        try:
            if reason := check():
                blockers.append(reason)
        except ERRORS:
            blockers.append(label + "_probe")
    return dict(facts=facts, blockers=blockers)


def normalized_facts(args, measured):
    """Check all resources before excluding volatile counters from the launch identity."""
    ledger.require(isinstance(measured, dict), "missing measurements")
    facts = measured.copy()
    for field, minimum in CAPACITY.items():
        value = facts.pop(field)
        ledger.require(type(value) is int and value >= minimum, "insufficient resources")
    clients = facts["clients"]
    ledger.fields(clients, ("python", "git", "docker", *PG_TOOLS, "ruby", "json_schemer"))
    ledger.require(all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version) for version in clients.values())
                   and tuple(map(int, clients["python"].split(".")[:2])) >= (3, 12)
                   and clients["json_schemer"] == "2.4.0", "client versions")
    verify_pg_clients(facts["pg_clients"], clients)
    verify_git_clients(facts["git_clients"], clients["git"])
    verify_engine(facts["docker_engine"])
    ledger.require(facts["docker_engine"]["memory_bytes"] >= MIN_MEMORY, "insufficient Docker memory")
    ledger.hexadecimal(facts["migrations_tree"], 40)
    ledger.hexadecimal(facts["validator"], 40)
    ledger.require(type(facts["migrations"]) is int and facts["migrations"] > 0, "missing migrations")
    expected = dict(gitcrab=args.candidate, binary_sha256=args.binary_sha256, arch="x86_64", locale="C",
                    timezone="UTC", image_id=lab.DIGEST, clients=clients, migrations=facts["migrations"],
                    git_clients=facts["git_clients"], pg_clients=facts["pg_clients"], docker_engine=facts["docker_engine"],
                    migrations_tree=facts["migrations_tree"], validator=facts["validator"],
                    sqlx_sha256=sqlx_digest(args.candidate),
                    scratch_shortfall=0, memory_shortfall=0, docker_shortfall=0)
    if args.build_receipt is not None:
        ledger.hexadecimal(args.build_receipt)
        expected["build_receipt"] = args.build_receipt
    ledger.require(ledger.encode(facts) == ledger.encode(expected), "preflight mismatch")
    return facts


def launch_digest(planned, facts, timeout):
    ledger.require(type(timeout) is int and timeout > 0, "invalid deadline")
    record = dict(kind="lab_launch", version=1, plan=planned, facts=facts, timeout=timeout)
    return ledger.digest(ledger.encode(record))


def ownership(raw, cid):
    """Match the creator file to both independent inspections and the original allocation."""
    rows = [ledger.decode(line) for line in raw.splitlines()]
    ledger.require(len(rows) in (3, 4, 5), "incomplete lifecycle")
    allocation = rows[0]
    ledger.fields(allocation, ("event", "label", "http", "ssh"))
    ledger.hexadecimal(allocation["label"], 24)
    ports = (allocation["http"], allocation["ssh"])
    ledger.require(all(type(p) is int and 0 < p <= 65535 for p in ports) and ports[0] != ports[1],
                   "invalid loopback ports")
    owner = dict(cid=cid, label=allocation["label"], http=ports[0], ssh=ports[1],
                 image=lab.DIGEST, auto_remove=True)
    ready = rows[2].get("event") == "ready"
    interrupted = rows[-2].get("event") == "interrupted"
    expected = [dict(allocation, event="allocation"), dict(owner, event="owned")]
    if ready:
        expected.append(dict(event="ready", cid=cid))
    if interrupted:
        expected.append(dict(event="interrupted", cid=cid, signal="SIGTERM"))
    expected.append(dict(owner, event="stopped"))
    ledger.require(ledger.encode(rows) == ledger.encode(expected), "mismatched container lifecycle")
    return owner, "stopped" if ready else "stopped_before_ready", interrupted


def journal(out):
    return ownership(ledger.read_file(out, "journal.jsonl"), lab.read_cid(out / "journal.jsonl.cid"))


def journal_status(out):
    try:
        return journal(out)[1:]
    except ERRORS:
        return "unverified", False


@dataclass(frozen=True)
class Supervision:
    child_exit: int
    trigger: str | None = None
    terminate_requested: bool = False
    forced: bool = False


def supervise(command, env, timeout):
    pending = []
    with contextlib.ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, lambda signum, _: pending.append(signum))
            stack.callback(signal.signal, sig, previous)
        proc = subprocess.Popen(command, env=env, cwd=ROOT, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        while not pending and time.monotonic() < deadline:
            try:
                code = proc.wait(timeout=0.25)
                return Supervision(code, signal.Signals(pending[0]).name if pending else None)
            except subprocess.TimeoutExpired:
                continue
        # The child has a SIGTERM handler. Give docker run + inspect + stop their bounded grace.
        trigger = signal.Signals(pending[0]).name if pending else "deadline"
        proc.terminate()
        try:
            return Supervision(proc.wait(timeout=1600), trigger, terminate_requested=True)
        except subprocess.TimeoutExpired:
            # Only the unreaped session leader and its own process group. Never look up PIDs by name.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            return Supervision(proc.wait(timeout=30), trigger, terminate_requested=True, forced=True)


def evidence(args, scratch, clients):
    out = args.out / "db_swap"
    raw = ledger.decode(ledger.read_file(out, "results.json"))
    if raw["runs"]["ce"].get("started") is True and raw.get("origin_label") != journal(args.out)[0]["label"]:
        raise ValueError("unrelated origin")
    return review(args, scratch, raw, ledger.decode(ledger.read_file(out, "diff.json")),
                  digest(out / "compat_report.md"), clients)


def review(args, scratch, raw, saved, markdown_sha256, clients):
    if (raw["gitcrab"] != args.candidate or raw["binary_sha256"] != args.binary_sha256
            or raw["ce"] != lab.PIN or raw["version"] != "19.6.2" or raw["image"] != lab.IMAGE
            or raw["source_dirty"] is not False or raw["schemas"] != "CE 19.6.2 + projections"
            or raw["expected"] != plan(args.samples)["cases"]):
        raise ValueError("unmatched evidence")
    result = compare.report(raw, scratch / "recheck")
    # Python equality treats True, 1 and 1.0 as interchangeable inside dictionaries.
    if (ledger.encode(result) != ledger.encode(saved)
            or markdown_sha256 != digest(scratch / "recheck/compat_report.md")):
        raise ValueError("report mismatch")
    clusters = set()
    for origin in ("rust", "ce"):
        run = raw["runs"][origin]
        if "runtime" in run or result["passed"]:
            runtime_probe.verify(run["runtime"], origin)
            runtime_probe.verify_workers(run["runtime"].get("workers"), origin)
            cluster = run["runtime"]["postgres"]["cluster_sha256"]
            if cluster in clusters:
                raise ValueError("shared origin database")
            clusters.add(cluster)
            if origin == "rust":
                key = run["runtime"]["repository_host_key_sha256"]
                ledger.hexadecimal(key)
                ledger.require(key != "0"*64, "invalid native repository host key")
            if origin == "rust" and run["runtime"]["postgres"]["server_version_num"] != postgres_version(clients):
                raise ValueError("unexpected native PostgreSQL version")
            if origin == "rust" and run["runtime"]["postgres"]["sqlx_sha256"] != sqlx_digest(args.candidate):
                raise ValueError("unexpected SQLx history")
    for target in timings.PHASE:
        summary = timings.verify_run(raw["runs"][target], target=target, count=args.samples)
        if result["passed"] and (summary is None or not summary["all_successful"]
                                 or not result["runs"][target]["upstream_checks"]):
            raise ValueError("invalid samples or missing upstream coverage")
    legs = {name: dict(startup=run["startup"], errors=len(run["errors"]), counts=run["counts"])
            for name, run in result["runs"].items()}
    return legs, result["passed"]


def save(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, sort_keys=True, indent=2, allow_nan=False)
        file.write("\n")


def execute(args, scratch):
    env = environment(args, scratch)
    run = args.mode == "run"
    planned = plan(args.samples)
    if run:
        args.out.mkdir(mode=0o700)
        save(args.out / "plan.json", planned)
    checks = preflight(args, env)
    pinned = args.expect_launch is not None if run else args.pin
    if pinned and not checks["blockers"]:
        try:
            facts = normalized_facts(args, checks["facts"])
            identity = launch_digest(planned, facts, args.timeout)
            if run and identity != args.expect_launch:
                checks["blockers"].append("launch_changed")
            else:
                checks["launch"] = dict(timeout=args.timeout, sha256=identity)
        except ERRORS:
            checks["blockers"].append("launch_unverified")
    if not run:
        return (2 if checks["blockers"] else 0), checks
    save(args.out / "preflight.json", checks)
    status = dict(blockers=checks["blockers"], container="not_requested", legs={}, exit=2)
    if not status["blockers"]:
        env["SWAP_SQLX_SHA256"] = checks["facts"]["sqlx_sha256"]
        clients = checks["facts"]["clients"]
        env["SWAP_POSTGRES_VERSION_NUM"] = str(postgres_version(clients))
        command = [sys.executable, "-B", str(SWAP / "bench.py"), "--out", str(args.out / "db_swap"),
                   "--samples", str(args.samples)]
        try:
            child = supervise(command, env, args.timeout)
        except ERRORS:
            child = Supervision(2, forced=True)
        code = child.child_exit
        status["container"], acknowledged = journal_status(args.out)
        if child.forced:
            status["blockers"].append("child_cleanup_unverified")
        if status["container"] != "stopped":
            status["blockers"].append("container_" + status["container"])
        for key, inspect in (("git_clients", git_clients), ("pg_clients", pg_clients),
                             ("docker_engine", lambda env: engine_info(env)[1])):
            try:
                if inspect(env) != checks["facts"][key]:
                    status["blockers"].append(key + "_changed")
            except ERRORS:
                status["blockers"].append(key + "_unverified")
        try:
            status["legs"], passed = evidence(args, scratch, clients)
            if code in (0, 1) and passed is not (code == 0):
                status["blockers"].append("inconsistent_exit")
        except ERRORS:
            status["blockers"].append("incomplete_evidence")
        if child.trigger is not None:
            status["shutdown"] = dict(trigger=child.trigger, terminate_requested=child.terminate_requested,
                                      child_exit=code)
            if child.trigger == "deadline":
                status["blockers"].append("deadline")
                status["exit"] = 124
            else:
                if not (child.terminate_requested and acknowledged and code == 128 + signal.SIGTERM):
                    status["blockers"].append("interruption_unverified")
                status["blockers"].append("interrupted")
                status["exit"] = 128 + signal.Signals[child.trigger]
        elif code not in (0, 1) or acknowledged:
            status["blockers"].append("child_error")
        elif not status["blockers"]:
            status["exit"] = code
    save(args.out / "status.json", status)
    return status["exit"], status


def validate(args):
    if args.mode == "run" and args.expect_launch is not None:
        ledger.hexadecimal(args.expect_launch)
    if args.timeout < 1:
        raise ValueError("invalid input")
    validate_inputs(args)


def validate_inputs(args):
    if (not re.fullmatch("[0-9a-f]{40}", args.candidate)
            or not re.fullmatch("[0-9a-f]{64}", args.binary_sha256)):
        raise ValueError("invalid input")
    if (os.getenv("DOCKER_HOST", LOCAL) != LOCAL or any(os.getenv(v) for v in
            ("BASE_URL", "DATABASE_URL", "DOCKER_CONTEXT", "FORGE_REPOS", "SWAP_LAB_JOURNAL"))):
        raise ValueError("external configuration")
    parent = args.out.parent
    if (parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o022 or args.out.is_symlink()
            or args.out.exists() or parent.resolve() != parent
            or any(args.out.is_relative_to(path) for path in (ROOT, args.ce_source))):
        raise ValueError("unsafe output")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    for mode in ("plan", "preflight", "run"):
        parser = modes.add_parser(mode)
        parser.add_argument("--samples", type=int, default=100)
        if mode == "plan":
            parser.add_argument("--focus", action="append", metavar="REPLAY_CASE",
                                help="preview exact replay cases and prerequisites offline (repeatable)")
            continue
        parser.add_argument("--out", type=Path, required=True)
        parser.add_argument("--ce-source", type=Path, required=True)
        parser.add_argument("--candidate", required=True)
        parser.add_argument("--binary", type=Path, required=True)
        parser.add_argument("--binary-sha256", required=True)
        parser.add_argument("--build-receipt", help="independent digest of the private lab_build receipt")
        parser.add_argument("--timeout", type=int, default=3600)
        if mode == "preflight":
            parser.add_argument("--pin", action="store_true", help="emit a launch pin if every check succeeds")
        else:
            parser.add_argument("--disposable", action="store_true", required=True)
            parser.add_argument("--expect-launch", help="require the same plan, deadline and preflight facts")
    args = cli.parse_args(argv)
    if args.samples < 4 or args.samples % 4:
        cli.error("--samples needs a positive multiple of four")
    if args.mode == "plan":
        try:
            result = plan(args.samples) if args.focus is None else focus_plan(args.samples, args.focus)
        except ERRORS:
            print(json.dumps({"blockers": ["invalid_focus_or_manifest"]}))
            return 2
        print(json.dumps(result, sort_keys=True))
        return 0
    try:
        args.out = args.out.absolute()
        args.ce_source = args.ce_source.resolve()
        args.binary = args.binary.resolve()
        validate(args)
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="swap-lab-") as directory:
            code, status = execute(args, Path(directory))
    except ERRORS:
        code, status = 2, {"blockers": ["invalid_inputs_or_io"]}
    print(json.dumps(status, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
