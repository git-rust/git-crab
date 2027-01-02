"""Plan shards, run original QA scenarios and reconcile both targets."""

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
from uuid import uuid4

from .refresh_catalog import PIN
from .report import valid_run, validate_record


ROOT = Path(__file__).resolve().parents[2]
PROFILES = {"ordinary", "pending", "smtp", "webhooks", "metrics", "service_ping_disabled",
            "migrations", "repository_storage"}


def select(catalog, suite):
    if suite == "all":
        return catalog
    if suite == "orchestrated":
        return [r for r in catalog if r["profile"] not in ("ordinary", "pending")]
    key = "category" if suite in ("api", "browser") else "profile"
    return [r for r in catalog if r[key] == suite]


def restrict(cases):
    """Apply the same service requirements to planning, execution and report validation."""
    from .services import runner_allowed

    trusted = runner_allowed()
    result = []
    for row in cases:
        reason = row["reason"]
        if row["profile"] not in PROFILES:
            reason = reason or "unsupported_profile"
        elif not trusted and "privileged_runner" in row["services"]:
            reason = reason or "GitLab QA starts a privileged Runner. This requires a trusted GitHub-hosted run on main."
        elif "instance_runner" in row["services"] or (not trusted and "runner" in row["services"]):
            reason = reason or "unavailable_service"
        result.append(dict(row, reason=reason))
    return result


def balance(files, count):
    bins = [[] for _ in range(count)]
    for rows in sorted(files, key=len, reverse=True):
        min(bins, key=len).extend(rows)
    return [("ordinary", rows) for rows in bins]


def partition(cases, count):
    """Balance whole ordinary spec files. Each other scenario gets its own lab."""
    groups = defaultdict(list)
    blocked = []
    for row in sorted(cases, key=lambda x: (x["path"], x["id"])):
        if row["reason"]:
            blocked.append(row)
        else:
            groups[row["profile"], row["scenario"]].append(row)
    shards = []
    for (profile, _), group in sorted(groups.items()):
        if profile != "ordinary":
            shards.append((profile, group))
            continue
        files = defaultdict(list)
        for row in group:
            files[row["path"]].append(row)
        regular, runners = [], []
        for rows in files.values():
            (runners if "runner" in services(rows) else regular).append(rows)
        slots = min(count, len(files))
        if slots > 1 and regular and runners:
            reserved = max(1, min(slots - 1, round(slots * len(runners) / len(files))))
            shards.extend(balance(regular, slots - reserved))
            shards.extend(balance(runners, reserved))
        else:
            shards.extend(balance(files.values(), slots))
    if blocked:
        shards.append(("blocked", blocked))
    return shards


def services(cases):
    return sorted({service for row in cases if not row["reason"] for service in row["services"]})


def problem(row, stage, reason, status="setup_error"):
    return dict(id=row["id"], status=status, started=False, duration=0, stage=stage, reason=reason)


def checked(cases, records):
    by_id = {row["id"]: row for row in records}
    if len(by_id) != len(records) or by_id.keys() - {case["id"] for case in cases}:
        raise ValueError("unexpected QA results")
    result = []
    for case in cases:
        row = by_id.get(case["id"])
        if row is None:
            row = problem(case, "collect", "missing_result", "not_run")
        try:
            validate_record(row, case)
        except ValueError:
            row = problem(case, "collect", "invalid_result")
        result.append(row)
    return result


def needs_lab(target, profile):
    return profile != "blocked" and not (target == "gitcrab" and profile == "repository_storage")


def attempt(root, target, profile, cases, args, problems):
    if not needs_lab(target, profile):
        return [problem(row, "plan", row["reason"] or "missing_secondary_storage", "blocked") for row in cases]
    if root is None or not root.is_dir():
        return [problem(row, "dependencies", "setup_failed") for row in cases]
    stage, reason = "setup", "setup_failed"
    try:
        from .lab import lab
        from .runner import run
        with lab(root, target, "ordinary" if profile == "pending" else profile,
                 args.browser, services=services(cases)) as (url, env):
            stage, reason = "scenario", "runner_failed"
            records = run(root, url, env, cases, seed=args.seed, timeout=args.timeout, problems=problems)
            stage, reason = "collect", "invalid_result"
            result = checked(cases, records)
            stage, reason = "teardown", "cleanup_failed"
        return result
    except Exception as error:
        # Exception messages, commands and source lines may contain credentials.
        locations = []
        for frame, line in traceback.walk_tb(error.__traceback__):
            path = Path(frame.f_code.co_filename)
            if path.is_relative_to(ROOT / "qa"):
                locations.append(f"{path.relative_to(ROOT)}:{line}")
        print(target, profile, stage, "failed at", *locations, file=sys.stderr)
        timed_out = isinstance(error, subprocess.TimeoutExpired)
        if stage == "teardown":
            problems.append("teardown_timeout" if timed_out else reason)
            return result
        if timed_out:
            return [problem(row, stage, "timeout", "timeout") for row in cases]
        return [problem(row, stage, reason) for row in cases]


def pull_images(target, profile, cases, browser, pulled):
    from .services import IMAGES
    from qa.ce_lab import PIN

    images = [PIN] if target == "gitlab" or profile == "migrations" else []
    if profile in ("smtp", "migrations"):
        images.append(IMAGES["smtp"])
    if profile == "webhooks":
        images.append(IMAGES["webhooks"])
    if "runner" in services(cases):
        images.extend((IMAGES["runner"], IMAGES["registry"]))
    for image in images:
        if image not in pulled:
            if not prepare(["docker", "--host", "unix:///var/run/docker.sock", "pull", "--quiet", image], browser):
                return False
            pulled.add(image)
    return True


def run_identity(parser, args):
    actions = os.getenv("GITHUB_ACTIONS") == "true"
    if args.local_run_id is not None and (actions or args.mode != "run"):
        parser.error("--local-run-id is only available for manual shards outside GitHub Actions")
    if actions and args.mode != "local":
        run = dict(reference=PIN, run_id=os.getenv("GITHUB_RUN_ID"),
                   run_attempt=os.getenv("GITHUB_RUN_ATTEMPT"), github_sha=os.getenv("GITHUB_SHA"))
    elif args.mode == "report":
        return None  # Offline replay must derive one consistent identity from the receipts.
    else:
        run = dict(reference=PIN, local_id=uuid4().hex if args.local_run_id is None else args.local_run_id)
    if not valid_run(run):
        parser.error("invalid or missing run identity")
    return run


def run_shard(args, root, output, target, number, profile, cases, pulled):
    code = 0
    if needs_lab(target, profile) and root and root.is_dir():
        if not pull_images(target, profile, cases, args.browser, pulled):
            root = None
    for index in range(1, 3 if args.retry_failed else 2):
        problems = []
        records = attempt(root, target, profile, cases, args, problems)
        shard = dict(run=args.run, target=target, seed=args.seed, browser=args.browser,
                     shard=number, attempt=index, records=records)
        if problems:
            shard["problems"] = sorted(set(problems))
        with (output / f"result-{target}-{number}-{index}.json").open("x") as handle:
            json.dump(shard, handle, allow_nan=False)
        if problems or any(row["status"] not in ("passed", "failed") for row in records):
            code = 2
        cases = [case for case, row in zip(cases, records, strict=True) if row["status"] == "failed"]
        if not cases:
            break
        code = max(1, code)
    return code


def prepare(command, browser):
    try:
        subprocess.run(command, cwd=ROOT, env=dict(os.environ, QA_BROWSER=browser, CARGO_TARGET_DIR=str(ROOT / "target")),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=3600)
    except (OSError, subprocess.SubprocessError):
        print(command[0], "failed during QA preparation", file=sys.stderr)
        return False
    return True


def main(argv=None):
    from .catalog import catalog
    from .report import report

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--mode", choices=("local", "plan", "run", "report"), default="local")
    parser.add_argument("--target", choices=("gitcrab", "gitlab", "both"), default="gitcrab")
    parser.add_argument("--suite", default="all")
    parser.add_argument("--browser", choices=("chrome", "firefox"), default="chrome")
    parser.add_argument("--seed", type=int, default=20261)
    parser.add_argument("--timeout", type=int, default=3600, help="seconds per scenario attempt")
    parser.add_argument("--shard-count", type=int, default=1, help="ordinary shards, from 1 to 96")
    parser.add_argument("--shard", type=int)
    parser.add_argument("--local-run-id", help="shared 32-character lowercase hex ID for manual --mode run shards")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--setup-failed", action="store_true")
    parser.add_argument("--root", type=Path, help="prepared private QA directory")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--inputs", type=Path)
    args = parser.parse_args(argv)
    if not (1 <= args.shard_count <= 96 and 1 <= args.timeout <= 7200 and 0 <= args.seed < 2**31):
        parser.error("invalid shard count, timeout or seed")
    if os.getenv("GITHUB_EVENT_NAME", "").startswith("pull_request") and (
        args.target != "gitcrab" or args.suite != "ordinary"
    ):
        parser.error("pull requests require ordinary GitCrab examples")
    rows = restrict(catalog())
    chosen = select(rows, args.suite)
    if not chosen or len(set(r["id"] for r in rows)) != len(rows):
        parser.error("unknown suite or duplicate example ID")
    targets = ["gitcrab", "gitlab"] if args.target == "both" else [args.target]
    shards = partition(chosen, args.shard_count)
    if args.mode == "plan":
        if args.local_run_id is not None:
            parser.error("--local-run-id requires --mode run")
        jobs = [dict(target=target, shard=i, profile=profile, services=",".join(services(cases)))
                for i, (profile, cases) in enumerate(shards, 1) for target in targets]
        priority = {"smtp": 0, "webhooks": 1, "ordinary": 2, "blocked": 4}
        jobs.sort(key=lambda job: priority.get(job["profile"], 3))
        if len(jobs) > 256:
            parser.error("matrix too large")
        print(json.dumps({"include": jobs}, separators=(",", ":")))
        return 0
    if args.mode == "run":
        if len(targets) != 1 or not args.shard or not 1 <= args.shard <= len(shards):
            parser.error("run requires one target and a nonempty shard")
    elif args.shard is not None or args.setup_failed:
        parser.error("--shard and --setup-failed require --mode run")
    if args.mode != "local" and args.output is None:
        parser.error("--output is required")
    if args.mode == "report" and not args.inputs:
        parser.error("--inputs is required")
    args.run = run_identity(parser, args)
    output = args.output or Path(tempfile.mkdtemp(prefix="gitlab-e2e-report-"))
    if args.inputs and args.inputs.resolve() == output.resolve():
        parser.error("keep report inputs and outputs separate")
    if output.is_symlink() or output.resolve().is_relative_to(ROOT) or (output.exists() and any(output.iterdir())):
        parser.error("use a new or empty external output directory")
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = args.root
    if root and (root.is_symlink() or root.resolve().is_relative_to(ROOT)):
        parser.error("use an external private QA root")
    pulled = set()
    if args.mode == "run":
        return run_shard(args, None if args.setup_failed else root, output, args.target,
                         args.shard, *shards[args.shard - 1], pulled)
    selected = [r["id"] for r in chosen]
    options = dict(seed=args.seed, browser=args.browser, retry_failed=args.retry_failed, expected_run=args.run,
                   shard_by_id={row["id"]: number for number, (_, cases) in enumerate(shards, 1) for row in cases})
    if args.mode == "report":
        return report(rows, selected, targets, args.inputs, output, **options)

    print(f"GitLab E2E report directory: {output}")
    with tempfile.TemporaryDirectory(prefix="gitlab-e2e-") as work:
        inputs = Path(work) / "results"
        inputs.mkdir()
        runnable = {t for t in targets if any(needs_lab(t, profile) for profile, _ in shards)}
        if root is None and sys.platform == "linux" and runnable:
            path = Path(work) / "qa"
            if prepare(["bash", "qa/prepare-gitlab-qa.sh", str(path)], args.browser):
                root = path
        if runnable and root:
            check = ["bash", "qa/check-gitlab-qa-browser.sh", str(root.resolve())]
            if not root.is_dir() or not prepare(check, args.browser):
                root = None
        for target in targets:
            ready = root
            if target in runnable and root and target == "gitcrab" and not os.getenv("FORGE_BIN"):
                if not prepare(["cargo", "build", "--locked", "--bin", "forge-server", "--jobs", "2"], args.browser):
                    ready = None
            for number, (profile, cases) in enumerate(shards, 1):
                run_shard(args, ready, inputs, target, number, profile, cases, pulled)
        return report(rows, selected, targets, inputs, output, **options)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError):
        sys.exit("GitLab E2E invocation or evidence invalid")
