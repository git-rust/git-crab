"""Focused GitCrab seed on a fresh PostgreSQL cluster. Never a paired result."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

import lab_driver as driver
import samples


def expected():
    entries = driver.plan(100)["cases"]["seed"]
    if not entries or len(entries) != len(set(entries)):
        raise ValueError("invalid seed manifest")
    return entries


def assess(record, count):
    names = expected()
    rows = record["cases"]
    if record.get("target") != "rust" or record.get("phase") != "seed" or not isinstance(rows, dict):
        raise ValueError("unexpected record")
    checks = {name: "public_api/v4/" + schema + ".json" for name, schema in driver.upstream.SCHEMAS.items()
              if name in names}
    missing = [k for k in names if k not in rows]
    invalid = [k for k in names if k in rows and (
        rows[k].get("kind") not in ("check", "rest", "git") or rows[k].get("ok") is not True
        or rows[k].get("schema_errors")
        or (k in checks and (rows[k].get("upstream_schema") != checks[k]
                             or rows[k].get("kind") != "rest" or rows[k].get("status") != 200)))]
    unexpected = len(rows.keys() - set(names))
    timing = samples.verify(record["performance"], target="rust", count=count) if "performance" in record else None
    good = (record.get("started") is True and record.get("errors") == [] and not missing and not invalid
            and not unexpected and bool(checks) and timing is not None and timing["all_successful"])
    # All public labels are drawn from the trusted plan. Never emit server errors or client payloads.
    return dict(seed_ok=good, paired=False, release_verified=False, expected=len(names), missing=missing,
                invalid=invalid, unexpected=unexpected, error_count=len(record["errors"]),
                schemas_checked=sum(rows.get(k, {}).get("upstream_schema") == v for k, v in checks.items()),
                schemas_expected=len(checks), timing=timing)


def run(args, scratch):
    safe = driver.environment(args, scratch)
    facts = dict(gitcrab=args.candidate, binary_sha256=args.binary_sha256, ce=driver.lab.PIN,
                 cases_sha256=driver.digest(driver.SWAP / "cases.json"))
    if reason := driver.check_sources(args, safe, facts):
        raise ValueError(reason)
    # This CLI runs in its own process. Set these before smoke resolves its binary at import.
    os.environ.update(FORGE_BIN=str(args.binary), SWAP_CE_SOURCE=str(args.ce_source))
    import bench
    if Path(bench.smoke.BINARY) != args.binary or not bench.upstream.root():
        raise ValueError("wrong binary or schema checkout")
    args.out.mkdir(mode=0o700)
    driver.save(args.out / "inputs.json", facts)
    native, work = scratch / "n", scratch / "f"
    native.mkdir(mode=0o700)
    work.mkdir(mode=0o700)
    env = bench.native_environment()
    env.update(HOME=str(native), TMPDIR=str(scratch), TZ="UTC", LC_ALL="C")
    target = bench.record("seed") | {"target": "rust"}
    with bench.smoke.cluster(native, env) as dsn:
        env["DATABASE_URL"] = dsn
        admin = bench.smoke.run(bench.smoke.BINARY, "create-user", "swapadmin", env=env).stdout.decode().strip()
        bench.smoke.run(bench.smoke.BINARY, "grant-instance-admin", "swapadmin", env=env)
        bench.rust_run(target, native, env, work, args.samples, admin=admin)
    if driver.check_sources(args, safe, {}) is not None:
        raise ValueError("changed inputs")
    driver.save(args.out / "runtime.json", target["runtime"])
    result = assess(target, args.samples)
    result["runtime_sha256"] = driver.digest(args.out / "runtime.json")
    if "performance" in target:
        path = args.out / "samples.json"
        driver.save(path, target["performance"])
        result["samples_sha256"] = driver.digest(path)
    result["inputs_sha256"] = driver.digest(args.out / "inputs.json")
    driver.save(args.out / "diagnostic.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable", action="store_true", required=True)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    try:
        if os.geteuid() == 0:
            raise ValueError("requires non-root user")
        samples.metadata("rust", args.samples)
        args.out = args.out.absolute()
        args.ce_source = args.ce_source.resolve()
        args.binary = args.binary.resolve()
        driver.validate_inputs(args)
        with tempfile.TemporaryDirectory(prefix="gc-") as directory:
            result = run(args, Path(directory))
    except (*driver.ERRORS, RuntimeError, AssertionError, StopIteration):
        print(json.dumps({"seed_ok": False, "paired": False, "blocker": "setup_or_execution"}))
        return 2
    print(json.dumps({k: v for k, v in result.items() if k != "timing"}, sort_keys=True))
    return 0 if result["seed_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
