#!/usr/bin/env python3
"""List the test inventory or run a named compatibility contract in a temporary directory."""
import argparse
import csv
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "tests/scenarios.tsv"
RUNNABLE = ("pr", "existing", "packaged", "isolated")
BENCHMARK_POSTGRES = {
    "compat.benchmark.test_schema_pg": "GITCRAB_SCHEMA_TEST",
    "compat.benchmark.test_snapshot_pg": "GITCRAB_SNAPSHOT_TEST",
    "compat.benchmark.test_rollback_pg": "GITCRAB_ROLLBACK_TEST",
}
SECRETS = {
    "ce": ("QA_USERNAME", "QA_TOKEN"),
    "reader": ("QA_READER_TOKEN",),
    "peer": ("QA_PEER_USERNAME", "QA_PEER_TOKEN", "QA_PEER_PASSWORD"),
}
LOCAL_TOOLS = ("git", "initdb", "postgres", "pg_isready", "psql", "pg_dump", "pg_restore")


def inventory():
    with MATRIX.open(encoding="utf-8") as source:
        return parse_inventory(source)


def parse_inventory(source):
    catalog = {}
    for row in csv.DictReader(source, delimiter="\t"):
        name = row["name"]
        if not re.fullmatch(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*", name) or name in catalog:
            raise SystemExit("Invalid or duplicate scenario name")
        if (not all(row.values()) or not re.fullmatch(r"tests/(?:\w+/)*\w+\.py", row["source"])
                or row["tier"] not in (*RUNNABLE, "manual", "helper")):
            raise SystemExit(f"Invalid record for {name}")
        row["expected"] = int(row["expected"])
        if (row["tier"] == "helper") != (row["expected"] == 0) or row["expected"] < 0:
            raise SystemExit(f"Invalid expected count for {name}")
        catalog[name] = row
    return catalog


def benchmark_tests(rows):
    return {(r["source"], r["name"], r["tier"]) for r in rows
            if r["source"].startswith("tests/compat/benchmark/test_")}


def check_base(rows, base):
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        print("Expected a full base SHA")
        return False
    result = subprocess.run(
        ["git", "cat-file", "blob", f"{base}:tests/scenarios.tsv"], cwd=ROOT,
        capture_output=True, text=True, check=False,
    )
    if result.returncode or not result.stdout.strip():
        print("Cannot read the base scenario inventory")
        return False
    previous = parse_inventory(result.stdout.splitlines())
    if not previous:
        print("Empty base scenario inventory")
        return False
    removed = benchmark_tests(previous.values()) - benchmark_tests(rows)
    for source, name, tier in sorted(removed):
        print("lost benchmark registration", source, name, tier)
    return not removed


def check(rows, base=None):
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "tests"],
        cwd=ROOT, text=True,
    )
    paths = {path for path in tracked.split("\0") if path.endswith(".py")}
    known = {row["source"] for row in rows}
    missing = paths - known
    stale = known - paths | {path for path in known if not (ROOT / path).is_file()}
    for group, files in [("unclassified", missing), ("missing source", stale)]:
        for path in sorted(files):
            print(group, json.dumps(path))
    if missing or stale or (base is not None and not check_base(rows, base)):
        return 1
    print(f"PASS {len(paths)} Python files classified, {len(rows)} entries including variants")
    return 0


def command(row):
    if row["tier"] == "helper":
        return []
    path = Path(row["source"])
    if path.name.startswith("test_"):
        return ["-B", "-m", "unittest", "discover", "-s", str(path.parent), "-p", path.name]
    args = [] if row["arguments"] == "-" else shlex.split(row["arguments"])
    return ["-B", str(path), *args]


def display(rows):
    for row in rows:
        cmd = " ".join(["python3", *command(row)]) if row["tier"] != "helper" else "import"
        print("{name}\t{tier}\t{area}\t{expected}\t{needs}\t{lifecycle}\t{via}".format(**row), cmd, sep="\t")


def dependencies(row):
    needs = set(row["needs"].split(","))
    missing = []
    tools = needs.intersection({"git", "git-lfs"})
    if "local" in needs or row["name"] in BENCHMARK_POSTGRES:
        tools.update(LOCAL_TOOLS)
    if "local" in needs and not os.access(binary(), os.X_OK):
        missing.append("FORGE_BIN")
    if "ssh" in needs:
        tools.update(("ssh", "ssh-keygen"))
    missing.extend(name for name in sorted(tools) if not shutil.which(name))
    for name, module in [("browser", "playwright"), ("python-gitlab", "gitlab")]:
        if name in needs and not importlib.util.find_spec(module):
            missing.append(module)
    for name, var, default in [("browser", "CHROMIUM", "chromium"), ("runner", "GITLAB_RUNNER", "gitlab-runner")]:
        if name in needs and not shutil.which(os.getenv(var, default)):
            missing.append(var)
    for dependency in sorted(needs.intersection(SECRETS)):
        missing.extend(key for key in SECRETS[dependency] if not os.getenv(key))
    if "ce" in needs or "ce-lfs" in needs:
        # Only disposable loopback HTTP origins are accepted for these write scenarios.
        if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/?", os.getenv("CE_URL", "")):
            missing.append("CE_URL")
        else:
            try:
                if not urlsplit(os.environ["CE_URL"]).port:
                    missing.append("CE_URL")
            except ValueError:
                missing.append("CE_URL")
    if "ce-lfs" in needs:
        for key in ("CE_LFS_OWNER", "CE_LFS_PEER"):
            file = Path(os.getenv(key, "")).resolve()
            if not file.is_file() or file.is_relative_to(ROOT):
                missing.append(key)
    return missing


def binary():
    return Path(os.getenv("FORGE_BIN", ROOT / "target/debug/forge-server")).resolve()


def environment(row, work):
    # Avoid passing ambient cloud credentials, shell options or PYTHONOPTIMIZE
    # to fixture subprocesses. In particular, Python assertions must execute.
    keys = {"PATH", "LANG", "LC_ALL", "PGSHAREDIR", "FORGE_STOCK_ASSETS_DIR"}
    for item in row["needs"].split(","):
        keys.update(SECRETS.get(item, ()))
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if row["tier"] == "manual" and row["name"] in BENCHMARK_POSTGRES:
        env[BENCHMARK_POSTGRES[row["name"]]] = "1"
    env.update(HOME=str(work), TMPDIR=str(work), FORGE_BIN=str(binary()),
               FORGE_GRAVATAR_ENABLED="false", GIT_TERMINAL_PROMPT="0", NO_PROXY="*",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    for key, default in [("CHROMIUM", "chromium"), ("GITLAB_RUNNER", "gitlab-runner")]:
        executable = shutil.which(os.getenv(key, default))
        if executable:
            env[key] = str(Path(executable).absolute())
    return env


def route_progress(log, status, details):
    """Count failed probes as executed without granting a pass or relaying raw log text."""
    expected = [b"project", b"unknown_slug", b"group", b"artifact", b"file_head"]
    steps = set(b"startup identity group_create project_create commit runner pipeline jobs claim upload finish "
                b"completion runner_cleanup cleanup compare report".split()) | set(expected)
    observed = []
    matched = 0
    for line in log:
        fields = line.split()
        if (len(fields) == 3 and fields[0] == b"ROUTE_STEP" and fields[1] in (b"ce", b"forge", b"both")
                and fields[2] in steps):
            details["last_step"] = ".".join(field.decode("ascii") for field in fields[1:])
        if len(fields) == 2 and fields[0] in (b"PASS", b"FAIL"):
            observed.append(fields[1])
            matched += fields[0] == b"PASS"
    details["matched"] = matched
    if observed != expected or matched != len(expected):
        status = status or 1
    return status, len(observed)


def readme_checks(log):
    expected = (b"dom.empty", b"dom.markdown-anonymous", b"dom.markdown-reporter",
                b"dom.plain-anonymous", b"dom.plain-reporter", b"dom.private", b"dom.revoked")
    confirmed = 0
    for line in log:
        if line.startswith(b"CE_CASE "):
            if confirmed == len(expected) or line.rstrip() != b"CE_CASE " + expected[confirmed]:
                return 0
            confirmed += 1
    return confirmed


def run_child(row, work, seed, timeout, output=None, *, progress=None):
    params = dict(seed=seed, work=str(work), ce=os.getenv("CE_URL", "").rstrip("/"),
                  owner=str(Path(os.getenv("CE_LFS_OWNER", "")).resolve()),
                  peer=str(Path(os.getenv("CE_LFS_PEER", "")).resolve()))
    if row["name"] in ("compat.route_observations", "ce.route_observations"):
        params["observations"] = str((output or work).resolve() / (row["name"] + ".json"))
    args = [str(ROOT / arg) if arg.startswith("tests/") else arg.format(**params) for arg in command(row)]
    # Only counts, fixed step names and exit codes leave this private temporary log.
    with tempfile.TemporaryFile(dir=work) as log:
        # unittest writes its summary to stderr. A tested CLI may flush its own
        # report paths to stdout on exit, after the test runner has finished.
        unit = "-m" in args
        proc = subprocess.Popen([sys.executable, *args], cwd=work, env=environment(row, work),
                                stdout=subprocess.DEVNULL if unit else log, stderr=log,
                                start_new_session=True)
        try:
            status = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            if progress is None:
                return 124, 0
            status = 124
        log.seek(0)
        if progress is not None:
            return route_progress(log, status if status >= 0 else 128 - status, progress)
        if unit:
            summary = log.read()
            ran = re.search(rb"^Ran (\d+) tests? in ", summary, re.M)
            count = int(ran[1]) if ran and summary.rstrip().endswith(b"\nOK") else 0
        elif row["name"] in ("compat.project_summary.browser", "ce.project_summary.browser"):
            count = readme_checks(log)
        else:
            count = sum(line.startswith((b"PASS ", b"PASS:")) for line in log)
        return status if status >= 0 else 128 - status, count


def execute(row, timeout, output=None):
    failure = dependencies(row)
    result = dict(name=row["name"], expected=row["expected"], executed=0)
    if failure:
        return result | dict(status="missing", prerequisites=failure, exit=2)
    seed = secrets.token_hex(12)
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="gc-") as directory:
        work = Path(directory)
        paired = row["name"] == "ce.paired_lfs"
        runs = [row]
        if paired:
            result["sides"] = {}
            runs.append(inventory()["compat.paired_lfs"])
        for side in runs:
            kwargs = {}
            if side["name"] in ("compat.route_observations", "ce.route_observations"):
                kwargs["progress"] = result
            code, count = run_child(side, work, seed, max(0, timeout - (time.monotonic() - start)), output, **kwargs)
            result["executed"] += count
            if paired:
                label = "ce" if side is row else "forge"
                result["sides"][label] = count
            if code:
                return result | dict(status="timeout" if code == 124 else "failed", exit=code)
            if paired:
                # The standalone candidate invocation allows no reference report.
                # A paired run must actually produce one report and one pass per side.
                if count != 1:
                    return result | dict(status="count-mismatch", exit=1)
                try:
                    report = json.loads((work / f"{label}-lfs.json").read_bytes())
                except (OSError, ValueError):
                    report = None
                if not isinstance(report, dict) or not all(isinstance(report.get(k), dict) and report[k]
                                                           for k in ("checks", "http_statuses")):
                    return result | dict(status="missing-evidence", exit=1)
                if label == "ce":
                    reference = report
                elif report != reference:
                    return result | dict(status="different", exit=1)
    if result["executed"] != row["expected"]:
        return result | dict(status="count-mismatch", exit=1)
    return result | dict(status="passed", exit=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    verify = commands.add_parser("check", help="compare Python tests with the inventory")
    verify.add_argument("--base", help="also check benchmark registrations against a full base commit SHA")
    listing = commands.add_parser("list")
    listing.add_argument("--tier", choices=(*RUNNABLE, "manual", "helper"))
    run = commands.add_parser("run")
    selection = run.add_mutually_exclusive_group(required=True)
    selection.add_argument("name", nargs="?")
    selection.add_argument("--tier", choices=RUNNABLE)
    selection.add_argument("--benchmark-postgres", action="store_true",
                           help="run the three disposable schema, snapshot and rollback controls")
    run.add_argument("--timeout", type=int, default=180, help="seconds per scenario")
    run.add_argument("--output", type=Path, help="new summary directory outside the checkout")
    run.add_argument("--allow-external", action="store_true", help="opt in to disposable CE or Runner fixtures")
    catalog = inventory()
    args = parser.parse_args()
    if args.action == "check":
        return check(catalog.values(), args.base)
    rows = [r for r in catalog.values() if not args.tier or r["tier"] == args.tier]
    if args.action == "list":
        display(rows)
        return 0
    if args.benchmark_postgres:
        rows = []
        for name in BENCHMARK_POSTGRES:
            row = catalog.get(name)
            if (not row or row["source"] != "tests/" + name.replace(".", "/") + ".py"
                    or row["tier"] != "manual" or row["lifecycle"] != "fixture"
                    or row["needs"] != "git,postgres,python" or row["arguments"] != "-" or row["via"] != "-"):
                parser.error(f"Missing or unsafe PostgreSQL control {name}")
            rows.append(row)
    if args.name:
        if args.name not in catalog or catalog[args.name]["tier"] not in RUNNABLE:
            parser.error("Choose a runnable scenario from the inventory")
        rows = [catalog[args.name]]
    if args.timeout <= 0 or not rows:
        parser.error("Require a positive timeout and at least one scenario")
    if any(row["tier"] == "isolated" for row in rows) and not args.allow_external:
        parser.error("The isolated tier requires --allow-external and disposable test infrastructure")
    if args.output:
        if args.output.resolve().is_relative_to(ROOT) or args.output.exists():
            parser.error("Choose a new summary directory outside the checkout")
        args.output.mkdir(mode=0o700, parents=True)
    report = []
    status = 0
    for row in rows:
        result = execute(row, args.timeout, args.output)
        report.append(result)
        print(json.dumps(result, sort_keys=True), flush=True)
        status = status or result["exit"]
    if args.output:
        (args.output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
