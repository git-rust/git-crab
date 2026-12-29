"""Reconcile a complete private HTTP shard delivery with the retained F02 ledger and public files."""
import argparse
from datetime import UTC, datetime
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

import ingest
import ledger
import publication
import retention
import scoring
import shards


def deliveries(folder, plan, trusted):
    names = {publication.alias(job["case_id"]) + ".json": job["case_id"]
             for wave in plan["waves"] for job in wave}
    ledger.require(folder.is_dir() and not folder.is_symlink(), "invalid delivery directory")
    incoming, hashes = [], {}
    for path in sorted(folder.iterdir()):
        ledger.require(path.name in names, "unexpected file")
        raw = ledger.read_file(folder, path.name)
        item = ledger.decode(raw)
        ledger.require(item["case_id"] == names[path.name], "misnamed delivery")
        hashes[path.name] = ledger.digest(raw)
        incoming.append(item)
    missing, batches = shards.reconcile(plan, incoming, trusted_plan=trusted)
    return set(missing), batches, hashes


def diagnostics(plan, bindings, missing):
    result = []
    for wave, jobs in enumerate(plan["waves"], 1):
        for job in jobs:
            key = job["case_id"]
            if key in missing:
                count = len(job["legs"]) * len(job["steps"]) * len(ledger.SIDES) * job["attempts"]
                needed = missing.intersection(bindings[key]["needs"])
                result.append(dict(wave=wave, case=publication.alias(key), expected_observations=count,
                                   missing_prerequisites=sorted(map(publication.alias, needed))))
    return result


def check_ledger(directory, run, profile, batches):
    """Tie the sorted deliveries to every retained primary observation in ledger order."""
    events = ledger.decode(ledger.read_file(directory, "events.json"))
    keys = set()
    for (event, observation), retained in zip(ingest.collect(run, profile, batches), events, strict=True):
        key = ledger.digest(ledger.bind(run, event, observation))
        ledger.require(ledger.encode(retained) == ledger.encode(dict(event, artifact_sha256=key)),
                       "different observation in retained ledger")
        keys.add(key)
    ledger.require({p.name for p in (directory / "artifacts").iterdir()} == keys, "changed artifact set")
    members = {"run.json", "scope.json", "profile.json", "events.json", "events.csv", "receipt.json", "artifacts"}
    ledger.require({p.name for p in directory.iterdir()} == members, "unexpected ledger member")


def instant(value):
    moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    ledger.require(moment.strftime("%Y-%m-%dT%H:%M:%SZ") == value, "invalid UTC timestamp")
    return int(moment.timestamp())


def check_uploader(args, revision, started):
    path = args.uploader
    ledger.require(path.stat().st_size <= 1024 * 1024, "oversized uploader metadata")
    raw = ledger.read_file(path.parent, path.name)
    ledger.require(ledger.digest(raw) == args.uploader_sha256, "different uploader receipt")
    metadata = ledger.decode(raw)
    ledger.fields(metadata, ("run", "job"))
    run, job = metadata["run"], metadata["job"]
    for actual, expected in (
        (run["repository"]["id"], args.repository_id), (run["head_repository"]["id"], args.repository_id),
        (run["workflow_id"], args.workflow_id), (run["id"], args.workflow_run_id),
        (job["id"], args.job_id), (job["run_id"], args.workflow_run_id),
        (run["run_attempt"], args.run_attempt), (job["run_attempt"], args.run_attempt),
    ):
        ledger.require(type(actual) is int and actual > 0 and actual == expected, "unrelated upload attempt")
    for item in (run, job):
        ledger.require(item["head_sha"] == revision and item["status"] == "completed"
                       and item["conclusion"] == "success", "unconfirmed uploader")
    ledger.require(instant(run["run_started_at"]) <= instant(job["started_at"]) <= args.store_issued_at
                   <= instant(job["completed_at"]) <= instant(run["updated_at"]) <= started,
                   "artifact outside the pinned job interval")


def retain(args, root, run, scope, profile, rules, batches, hashes):
    directory, report = root / "ledger", root / "report"
    if args.mode == "issue":
        receipt = ledger.seal(directory, run, scope, profile, ingest.collect(run, profile, batches))
        files = publication.rebuild(directory, receipt, args.scope, rules, args.lock)
        report.mkdir(mode=0o700)
        for name, content in files.items():
            with (report / name).open("xb") as stream:
                stream.write(content)
        manifest_sha = None
    else:
        raw = ledger.read_file(root, "index.json")
        ledger.require(ledger.digest(raw) == args.index_sha256, "unexpected index")
        original = ledger.decode(raw)
        receipt, manifest_sha = original["ledger_sha256"], original["manifest_sha256"]
    result = retention.process(SimpleNamespace(
        mode="issue" if args.mode == "issue" else "verify", report=report, ledger=directory,
        receipt=receipt, scope=args.scope, rules=args.rules,
        run_sha256=shards.digest(run), lock=args.lock, issued_at=args.issued_at, expires_at=args.expires_at,
        manifest=root / "retention.json", manifest_sha256=manifest_sha,
    ))
    check_ledger(directory, run, profile, batches)
    index = ledger.encode(dict(version=1, schedule_sha256=args.schedule_sha256, deliveries=hashes,
                               ledger_sha256=receipt, manifest_sha256=result["manifest_sha256"]))
    if args.mode == "issue":
        with (root / "index.json").open("xb") as stream:
            stream.write(index)
    else:
        ledger.require(ledger.digest(index) == args.index_sha256, "stale retained index")
    ledger.require(ledger.read_file(root, "index.json") == index and
                   {p.name for p in root.iterdir()} == {"report", "ledger", "retention.json", "index.json"},
                   "different retained publication")
    manifest = ledger.read_file(root, "retention.json")
    summary = ledger.read_file(report, "summary.json")
    ledger.require(ledger.digest(manifest) == result["manifest_sha256"]
                   and ledger.digest(summary) == ledger.decode(manifest)["members"]["summary.json"]["sha256"],
                   "changed retained summary")
    if args.mode == "verify-store":
        store = SimpleNamespace(**vars(args))
        store.ledger = directory
        store.run_sha256 = shards.digest(run)
        store.issued_at, store.expires_at = args.store_issued_at, args.store_expires_at
        retention.check_store(store, ledger.decode(manifest)["members"])
        result.update(store_issued_at=store.issued_at, store_expires_at=store.expires_at,
                      archive_sha256=args.archive_sha256)
    return dict(result, index_sha256=ledger.digest(index), ledger_sha256=receipt, shards=len(hashes),
                compatible=ledger.decode(summary)["decisions"]["compatibility"], store_verified=args.mode == "verify-store")


def check_window(args, current):
    retention.window(args.issued_at, args.expires_at, current)
    if args.mode == "verify-store":
        retention.window(args.store_issued_at, args.store_expires_at, current)
        ledger.require(args.issued_at <= args.store_issued_at and args.store_expires_at <= args.expires_at,
                       "artifact lifetime exceeds policy")


def process(args):
    started = retention.now()
    check_window(args, started)
    out = args.out
    ledger.require(not out.is_symlink() and not out.resolve().is_relative_to(ledger.ROOT)
                   and not out.resolve().is_relative_to(args.incoming.resolve())
                   and not args.incoming.resolve().is_relative_to(out.resolve()), "invalid destination")
    run, profile, bindings, rules = map(ingest.read, (args.run, args.profile, args.bindings, args.rules))
    scope = ledger.check_inventory(args.scope, profile)
    plan = shards.schedule(run, scope, profile, bindings, parallel=args.parallel)
    ledger.require(plan["full"] and shards.digest(plan) == args.schedule_sha256
                   and scoring.digest([run, rules]) == args.lock, "changed schedule or scoring policy")
    ledger.fields(rules, bindings)
    for case in profile:
        key = case["case_id"]
        rule = rules[key]
        ledger.require(case["driver"] == "contract" and rule["purpose"] == "behavior"
                       and type(rule["attempts"]) is int and rule["attempts"] == bindings[key]["attempts"],
                       "unsupported driver or attempt budget")
    missing, batches, hashes = deliveries(args.incoming, plan, args.schedule_sha256)
    if missing:
        return dict(current=False, release=False, store_verified=False, missing=diagnostics(plan, bindings, missing))

    def checked(root):
        result = retain(args, root, run, scope, profile, rules, batches, hashes)
        if args.uploader is not None:
            check_uploader(args, run["gitcrab_sha"], started)
            result.update(uploader_verified=True, uploader_sha256=args.uploader_sha256)
        completed = retention.now()
        check_window(args, completed)
        ledger.require(completed >= started, "clock moved backwards")
        return result

    if args.mode in ("verify", "verify-store"):
        return checked(out)
    ledger.require(not out.exists(), "use a fresh directory")
    with tempfile.TemporaryDirectory(dir=out.parent) as stage:
        root = Path(stage) / "bundle"
        root.mkdir(mode=0o700)
        result = checked(root)
        ledger.require(not out.exists() and not out.is_symlink(), "destination appeared during collection")
        root.rename(out)
        return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("issue", "verify", "verify-store"))
    for field in ("run", "scope", "profile", "rules", "bindings", "incoming", "out"):
        cli.add_argument("--" + field, type=Path, required=True)
    for field in ("parallel", "issued-at", "expires-at"):
        cli.add_argument("--" + field, type=int, required=True)
    cli.add_argument("--schedule-sha256", required=True)
    cli.add_argument("--lock", required=True)
    cli.add_argument("--index-sha256")
    cli.add_argument("--uploader", type=Path)
    cli.add_argument("--uploader-sha256")
    for name in ("workflow-id", "job-id", "run-attempt"):
        cli.add_argument("--" + name, type=int)
    args = retention.parse_store(cli, argv, sharded=True)
    pins = (args.uploader, args.uploader_sha256, args.workflow_id, args.job_id, args.run_attempt)
    if any(pin is not None for pin in pins) and (args.mode != "verify-store" or None in pins):
        cli.error("supply all uploader pins together with verify-store")
    if (args.mode != "issue") != (args.index_sha256 is not None):
        cli.error("--index-sha256 is required only for verification")
    try:
        result = process(args)
    except retention.STORE_ERRORS:
        print(ledger.encode(dict(current=False, release=False, store_verified=False)).decode().strip())
        return 2
    print(ledger.encode(result).decode().strip())
    return 0 if result["current"] and result["compatible"] else 1


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
