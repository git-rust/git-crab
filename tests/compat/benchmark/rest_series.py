"""Run disposable REST diagnostics serially and index only completed receipts from one build."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import ledger
import selector_inventory as index

DRIVERS = {
    "users": "users_local",
    "projects": "projects_local",
    "content": "git_content_local",
    "planning": "planning_local",
    "reviews": "reviews_local",
    "wiki": "collaboration_wiki",
    "pipelines": "pipelines_local",
    "runner": "runner_local",
    "packages": "registry_packages_local",
    "releases": "releases_local",
    "effects": "effects_local",
    "admin": "admin_local",
}
SCOPED = {"projects", "planning", "pipelines", "runner", "effects"}


def preflight(args):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.hexadecimal(args.scope_receipt)
    ledger.require(
        not any(
            os.environ.get(key) for key in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")
        ),
        "use local fixtures",
    )
    out = args.out
    ledger.require(
        out.parent.is_dir()
        and not out.is_symlink()
        and not out.exists()
        and not any(
            out.resolve().is_relative_to(root.resolve())
            for root in (ledger.ROOT, args.scope, args.ce_source)
        ),
        "choose a fresh private directory outside the checkouts and scope",
    )
    ledger.require(
        args.binary.is_file() and os.access(args.binary, os.X_OK),
        "local binary missing",
    )
    with args.binary.open("rb") as stream:
        ledger.require(
            hashlib.file_digest(stream, "sha256").hexdigest() == args.binary_sha256,
            "wrong binary",
        )
    ledger.require(
        ledger.digest(ledger.read_file(args.scope, "scope.lock.json"))
        == args.scope_receipt,
        "wrong scope receipt",
    )
    index.catalog(args.scope)
    git = ["git", "-C", ledger.ROOT]
    ledger.require(
        not subprocess.check_output(
            [*git, "status", "--porcelain", "--", "tests/compat", "tests/smoke.py"]
        ),
        "dirty benchmark",
    )
    return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()


def launch(args, module, work):
    cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).with_name(DRIVERS[module] + ".py")),
        "--ce-source",
        str(args.ce_source),
        "--binary",
        str(args.binary),
        "--binary-sha256",
        args.binary_sha256,
        "--source-sha",
        args.source_sha,
    ]
    if module in SCOPED:
        cmd.extend(["--scope", str(args.scope)])
    if module == "users":
        cmd.extend(["--out", str(work / "users")])
    elif module != "wiki":
        cmd.extend(["--out", str(work / "report.json")])
    # W06 emits the sanitized report on stdout. Never keep other CLI output.
    if module == "wiki":
        with (work / "report.json").open("xb") as stream:
            return subprocess.run(
                cmd, stdout=stream, stderr=subprocess.DEVNULL, check=False
            ).returncode
    return subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
    ).returncode


def admit(args, driver, module, code, work, evidence):
    ledger.require(code in (0, 1), "driver error")
    raw = ledger.read_file(
        work, "users/status.json" if module == "users" else "report.json"
    )
    report = ledger.decode(raw)
    pins = index.pins(module, report)
    ledger.require(
        pins
        == {
            "driver_sha": driver,
            "source_sha_declared": args.source_sha,
            "binary_sha256": args.binary_sha256,
        },
        "changed build or driver",
    )
    sidecar = None
    if module == "users":
        review, sidecar = index.sidecar(work / "users")
    else:
        review = None
    index.adapters.parse(module, report, review)
    if sidecar:
        raw_review = ledger.read_file(work / "users", sidecar["name"])
        ledger.require(
            ledger.digest(raw_review) == sidecar["sha256"], "changed user sidecar"
        )
        with (evidence / "user-routes.jsonl").open("xb") as stream:
            stream.write(raw_review)
    with (evidence / f"{module}.json").open("xb") as stream:
        stream.write(raw)
    return ledger.digest(raw)


def run(args):
    driver = preflight(args)
    out = args.out
    out.mkdir(mode=0o700)
    evidence = out / "evidence"
    evidence.mkdir(mode=0o700)
    rows = []
    for module in DRIVERS:
        work = out / module
        work.mkdir(mode=0o700)
        row = dict(module=module, state="blocked")
        try:
            code = launch(args, module, work)
            row["exit"] = code
            digest = admit(args, driver, module, code, work, evidence)
            row.update(sha256=digest, state="recorded" if code == 0 else "needs_review")
        except (ValueError, KeyError, TypeError, OSError) as exc:
            row["error"] = type(exc).__name__
        rows.append(row)
        print(module, row["state"], flush=True)

    result = dict(
        source_sha_declared=args.source_sha,
        binary_sha256=args.binary_sha256,
        scope_receipt=args.scope_receipt,
        driver_sha=driver,
        ce_sha=ledger.CE,
        paired=False,
        behavioral_passes=0,
        blocked_legs=list(ledger.LEGS),
        modules=rows,
    )
    approved = {r["module"]: r["sha256"] for r in rows if "sha256" in r}
    if approved:
        summary = index.run(
            args.scope, evidence, args.source_sha, args.binary_sha256, out / "index"
        )
        ledger.require(
            {r["module"]: r["sha256"] for r in summary["reports"]} == approved
            and all(r["current"] for r in summary["reports"]),
            "inconsistent index",
        )
        result["selector_receipt"] = ledger.digest(
            ledger.read_file(out / "index", "summary.json")
        )
    with (out / "series.json").open("xb") as stream:
        stream.write(ledger.encode(result))
    if len(approved) != len(DRIVERS):
        return 2
    return int(any(r["state"] == "needs_review" for r in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "binary-sha256", "source-sha"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        return run(args)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        print("REST series blocked", type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
