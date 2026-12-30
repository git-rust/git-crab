"""Seed a fresh GitCrab cluster and optionally replay selected checks after restart."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

import lab_driver as driver
import ledger
import samples

ERRORS = (*driver.ERRORS, RuntimeError, AssertionError, StopIteration)

# Discard fixture notifications locally. Without a private sendmail, the
# restarted worker can inherit pending retries or contact the host's MTA.
SINK = '''from email.parser import BytesParser
import sys
raw = sys.stdin.buffer.read(32769)
mail = BytesParser().parsebytes(raw, headersonly=True)
if (len(raw) > 32768 or sys.argv[1:] != ["-i", "-t"] or mail.defects
        or mail.get_all("To") not in (["swapowner@example.org"], ["swapreader@example.org"])
        or "Cc" in mail or "Bcc" in mail or mail.get_all("Auto-Submitted") != ["auto-generated"]):
    sys.exit(65)
'''


def mail_sink(root):
    ledger.require(sys.executable.startswith("/") and not any(c.isspace() for c in sys.executable),
                   "unsupported interpreter path")
    path = root / "sendmail"
    with path.open("x") as stream:
        stream.write(f"#!{sys.executable} -I\n" + SINK)
    path.chmod(0o700)
    return path


def mail_receipts(env):
    sql = """
        SELECT count(*), count(*) FILTER (WHERE d.sent_at IS NOT NULL AND d.next_attempt IS NULL
            AND d.attempts=1 AND e.part=0 AND e.state='delivered' AND e.receipt='sendmail')
        FROM notification_deliveries d FULL JOIN
            (SELECT * FROM delivery_effects WHERE destination='mail') e ON e.queue_id=d.id
    """
    with driver.lab.readiness_timer("local mail", 10):
        for _ in range(40):
            total, accepted = map(int, driver.runtime_probe.query(env, sql).split(b"|"))
            if total == accepted and total > 0:
                return total
            time.sleep(0.1)
    raise TimeoutError("incomplete local mail receipts")


def expected():
    entries = driver.plan(100)["cases"]["seed"]
    if not entries or len(entries) != len(set(entries)):
        raise ValueError("invalid seed manifest")
    return entries


def focus(count, selectors, pin):
    if selectors is None and pin is None:
        return None
    ledger.hexadecimal(pin)
    # The serial timing profile has no native restart leg.
    ledger.require(selectors and "perf.success" not in selectors, "expected a local replay selection")
    plan = driver.focus_plan(count, selectors)
    preview = (json.dumps(plan, sort_keys=True) + "\n").encode()
    ledger.require(ledger.digest(preview) == pin, "changed replay preview")
    return plan


def observations(record, names):
    rows = record["cases"]
    ledger.require(isinstance(rows, dict), "unexpected cases")
    checks = {name: "public_api/v4/" + schema + ".json" for name, schema in driver.upstream.SCHEMAS.items()
              if name in names}
    missing = [k for k in names if k not in rows]
    invalid = [k for k in names if k in rows and (
        rows[k].get("kind") not in ("check", "rest", "git") or rows[k].get("ok") is not True
        or rows[k].get("schema_errors")
        or (k in checks and (rows[k].get("upstream_schema") != checks[k]
                             or rows[k].get("kind") != "rest" or rows[k].get("status") != 200)))]
    unexpected = len(rows.keys() - set(names))
    good = (record.get("started") is True and record.get("errors") == [] and not missing and not invalid
            and not unexpected)
    # All public labels are drawn from the trusted plan. Never emit server errors or client payloads.
    return good, dict(expected=len(names), missing=missing, invalid=invalid, unexpected=unexpected,
                      error_count=len(record["errors"]), schemas_expected=len(checks),
                      schemas_checked=sum(rows.get(k, {}).get("upstream_schema") == v for k, v in checks.items()))


def assess(record, count):
    ledger.require(record.get("target") == "rust" and record.get("phase") == "seed", "unexpected seed")
    good, case_summary = observations(record, expected())
    timing = samples.verify(record["performance"], target="rust", count=count) if "performance" in record else None
    good = good and case_summary["schemas_expected"] > 0 and timing is not None and timing["all_successful"]
    return dict(case_summary, seed_ok=good, paired=False, release_verified=False, timing=timing)


def assess_focus(record, plan):
    ledger.require(record.get("target") == "native_replay" and record.get("phase") == "replay"
                   and "performance" not in record, "unexpected local replay")
    good, summary = observations(record, [case for block in plan["replay"] for case in block["cases"]])
    return dict(summary, replay_ok=good)


def restart(args, native, env, work, original, admin, credentials, plan):
    import bench

    repos = native/"repos"
    created = repos.lstat()
    target = bench.record("replay") | {"target": "native_replay"}
    with bench.smoke.application(native, env, with_process=True, guard=bench.native_guard) as (base, proc):
        ledger.require(driver.digest(Path(f"/proc/{proc.pid}/exe")) == args.binary_sha256, "changed executable")
        startup = (native/"app.log").read_text()
        ssh = int(startup.split("SSH listening on 127.0.0.1:")[1].split()[0])
        key = driver.runtime_probe.repository_host_key(repos, created, env, ssh, startup)
        ledger.require(key == original["repository_host_key_sha256"], "different repository host")
        pg = original["postgres"]
        runtime = driver.runtime_probe.native(env, ssh, base, expected=pg["cluster_sha256"])
        ledger.require(ledger.encode(runtime["postgres"]) == ledger.encode(pg), "changed database catalog")
        before = mail_receipts(env)
        runtime["workers"] = driver.runtime_probe.workers(base, "rust", admin)
        target["started"] = True
        session = bench.client.Client(base, credentials, ssh, target)
        # bench.exercise would issue a fallback POST when the issues block is intentionally omitted.
        blocks = {block["name"] for block in plan["replay"]}
        bench.workload.run(session, work, "replay", replay_blocks=blocks)
        if session.upstream:
            bench.upstream.check(session, bench.upstream.root())
        after = mail_receipts(env)
        ledger.require(after >= before, "lost local mail receipts")
        runtime["repository_host_key_sha256"] = driver.runtime_probe.repository_host_key(repos, created, env, ssh, startup)
        ledger.require(proc.poll() is None and runtime["repository_host_key_sha256"] == key, "changed server")
    for name in ("app.log", "pg.log"):
        target["errors"].extend(bench.exchange.signatures((native/name).read_bytes()))
    result = assess_focus(target, plan)
    path = args.out / "replay-runtime.json"
    driver.save(path, runtime)
    return dict(result, runtime_sha256=driver.digest(path), local_mail_before=before, local_mail_after=after)


def run(args, scratch):
    plan = focus(args.samples, args.focus, args.expect_focus)
    safe = driver.environment(args, scratch)
    facts = dict(gitcrab=args.candidate, binary_sha256=args.binary_sha256, ce=driver.lab.PIN,
                 cases_sha256=driver.digest(driver.SWAP / "cases.json"))
    if reason := driver.check_sources(args, safe, facts):
        raise ValueError(reason)
    if plan is not None:
        facts["focus_sha256"] = args.expect_focus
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
    if plan is not None:
        env["FORGE_SENDMAIL"] = str(mail_sink(scratch))
    target = bench.record("seed") | {"target": "rust"}
    with bench.smoke.cluster(native, env) as dsn:
        env["DATABASE_URL"] = dsn
        admin = bench.smoke.run(bench.smoke.BINARY, "create-user", "swapadmin", env=env).stdout.decode().strip()
        bench.smoke.run(bench.smoke.BINARY, "grant-instance-admin", "swapadmin", env=env)
        credentials = bench.rust_run(target, native, env, work, args.samples, admin=admin)
        result = assess(target, args.samples)
        if plan is not None:
            report = dict(target="native_replay", requested=plan["requested"], omitted=len(plan["omitted"]),
                          plan_sha256=args.expect_focus, replay_ok=False)
            result.update(focus=report, behavioral_passes=0)
            if not result["seed_ok"]:
                report["blocker"] = "seed_failed"
            else:
                try:
                    ledger.require(target["runtime"]["postgres"]["sqlx_sha256"] == facts["sqlx_sha256"],
                                   "unmatched seed migrations")
                    report.update(restart(args, native, env, work, target["runtime"], admin, credentials, plan))
                except ERRORS:
                    report["blocker"] = "restart_or_replay"
    if driver.check_sources(args, safe, {}) is not None:
        raise ValueError("changed inputs")
    driver.save(args.out / "runtime.json", target["runtime"])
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
    parser.add_argument("--focus", action="append", metavar="REPLAY_CASE",
                        help="restart GitCrab after seed and replay selected blocks (repeatable)")
    parser.add_argument("--expect-focus", metavar="SHA256", help="required SHA-256 of the exact plan preview")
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
    except ERRORS:
        print(json.dumps({"seed_ok": False, "paired": False, "blocker": "setup_or_execution"}))
        return 2
    print(json.dumps({k: v for k, v in result.items() if k != "timing"}, sort_keys=True))
    if not result["seed_ok"]:
        return 1
    if "focus" in result:
        if "blocker" in result["focus"]:
            return 2
        return 0 if result["focus"]["replay_ok"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
