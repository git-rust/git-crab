"""Reconcile a complete private HTTP shard delivery with the retained F02 ledger and public files."""
import argparse
from datetime import UTC, datetime
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace

import ingest
import ledger
import publication
import retention
import scoring
import shard_owned
import shards
import shard_watch


def standalone(incoming, expected=None):
    """A watched spool cannot be reissued by omitting both collector pins."""
    parent = incoming.resolve(strict=True).parent
    ledger.require(not any(p.name == "status.json" or p.match("wave-*.json") for p in parent.iterdir()),
                   "collector pins required")
    if expected is not None:
        ledger.require(incoming.is_dir() and not incoming.is_symlink()
                       and {p.name for p in incoming.iterdir()} == expected.keys(), "changed delivery set")
        for name, digest in expected.items():
            ledger.require(ledger.digest(ledger.read_file(incoming, name)) == digest, "changed delivery")


def recheck_deliveries(args, plan, hashes):
    """Check the pinned spool again after the four Actions reads, without replaying F02."""
    incoming = args.incoming
    ledger.require(incoming.is_dir() and not incoming.is_symlink(), "changed delivery directory")
    names = {path.name for path in incoming.iterdir()}
    ledger.require(names <= hashes.keys(), "extra delivery")
    present = {name: hashes[name] for name in names}
    if args.collector_status_sha256 is None:
        standalone(incoming, present)
    else:
        spool = incoming.parent
        issued = {f"wave-{i}.json": shards.digest(shard_watch.ticket(args.schedule_sha256, i, wave))
                  for i, wave in enumerate(plan["waves"], 1)}
        shard_watch.confirm_spool(spool, issued, present, issued.keys() | {"incoming", "status.json", "ledger"})
        ledger.require(ledger.digest(ledger.read_file(spool, "status.json")) == args.collector_status_sha256,
                       "changed collector status")
        directory = spool/"ledger"
        ledger.require(not directory.is_symlink()
                       and ledger.digest(ledger.read_file(directory, "receipt.json")) == args.collector_ledger_sha256,
                       "changed collector receipt")
    return hashes.keys() - names


def instant(value):
    moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    ledger.require(moment.strftime("%Y-%m-%dT%H:%M:%SZ") == value, "invalid UTC timestamp")
    return int(moment.timestamp())


def pinned_json(path, digest, limit):
    ledger.require(path.stat().st_size <= limit, "oversized upload metadata")
    raw = ledger.read_file(path.parent, path.name)
    ledger.require(len(raw) <= limit and ledger.digest(raw) == digest, "different upload metadata")
    return ledger.decode(raw)


def check_upload_step(args, job):
    receipt = pinned_json(args.upload_receipt, args.upload_receipt_sha256, 16 * 1024)
    steps = job["steps"]
    ledger.require(isinstance(steps, list), "missing job steps")
    by_number = {}
    for step in steps:
        number = step["number"]
        ledger.require(type(number) is int and number > 0 and number not in by_number, "ambiguous step number")
        by_number[number] = step
    selected = by_number[receipt["step_number"]]
    name = selected["name"]
    ledger.require(isinstance(name, str) and name.strip() and sum(s["name"] == name for s in steps) == 1,
                   "ambiguous upload step")
    expected = dict(workflow_run_id=args.workflow_run_id, run_attempt=args.run_attempt, job_id=args.job_id,
                    step_number=selected["number"], step_name=name, index_sha256=args.index_sha256,
                    artifact_id=str(args.artifact_id), artifact_digest=args.archive_sha256)
    ledger.require(ledger.encode(receipt) == ledger.encode(expected), "unrelated upload outputs")
    ledger.require(selected["status"] == "completed" and selected["conclusion"] == "success",
                   "upload step did not succeed")
    ledger.require(instant(job["started_at"]) <= instant(selected["started_at"]) <= args.store_issued_at
                   <= instant(selected["completed_at"]) <= instant(job["completed_at"]),
                   "artifact outside the upload step")
    return selected["started_at"], selected["completed_at"]


# Only the trusted controller opts into these reads. Never take a URL or
# executable, repository name or jq expression from a retained artifact.
PROJECTIONS = {
    "runs": ("{id, workflow_id, run_attempt, head_sha, status, conclusion, run_started_at, updated_at, "
             "repository: {id: .repository.id}, head_repository: {id: .head_repository.id}}"),
    "jobs": ("{id, run_id, run_attempt, head_sha, status, conclusion, started_at, completed_at, "
             "steps: [.steps[]? | {number, name, status, conclusion, started_at, completed_at}]}"),
    "artifacts": ("{id, name, digest, size_in_bytes, expired, created_at, expires_at, "
                  "workflow_run: (.workflow_run | {id, repository_id, head_repository_id, head_sha})}"),
}


def actions_record(kind, number):
    ledger.require(kind in PROJECTIONS and type(number) is int and number > 0, "invalid Actions endpoint")
    path = f"repos/git-rust/git-crab/actions/{kind}/{number}"
    try:
        query = subprocess.run(
            ["gh", "api", "--hostname", "github.com", "--method", "GET", path, "--jq", PROJECTIONS[kind]],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=15,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except subprocess.SubprocessError:
        raise ValueError("Actions read failed") from None
    ledger.require(len(query.stdout) <= 1024 * 1024, "oversized Actions record")
    return ledger.decode(query.stdout)


def refresh_actions(args, revision, started, size):
    run = actions_record("runs", args.workflow_run_id)
    job = actions_record("jobs", args.job_id)
    record = actions_record("artifacts", args.artifact_id)
    latest = actions_record("runs", args.workflow_run_id)
    ledger.require(ledger.encode(run) == ledger.encode(latest), "workflow changed during verification")
    interval = check_attempt(args, revision, started, run, job)
    store = SimpleNamespace(**vars(args))
    store.issued_at, store.expires_at = args.store_issued_at, args.store_expires_at
    retention.store_metadata(store, record, revision)
    actual = record["size_in_bytes"]
    ledger.require(type(actual) is int and actual > 0 and actual == size, "changed artifact size")
    return interval


def check_uploader(args, revision, started):
    metadata = pinned_json(args.uploader, args.uploader_sha256, 1024 * 1024)
    ledger.fields(metadata, ("run", "job"))
    return check_attempt(args, revision, started, metadata["run"], metadata["job"])


def check_attempt(args, revision, started, run, job):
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
    step = check_upload_step(args, job) if args.upload_receipt is not None else None
    return run["run_started_at"], run["updated_at"], job["started_at"], job["completed_at"], step


def retain(args, root, run, scope, profile, rules, batches, hashes):
    directory, report = root / "ledger", root / "report"
    if args.mode == "issue":
        receipt = ledger.seal(directory, run, scope, profile, ingest.collect(run, profile, batches))
        files = publication.rebuild(directory, receipt, args.scope, rules, args.lock, **retention.serial_inputs(args))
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
        **retention.serial_inputs(args),
    ))
    shard_watch.check_ledger(directory, run, profile, batches)
    record = dict(version=1, schedule_sha256=args.schedule_sha256, deliveries=hashes,
                  ledger_sha256=receipt, manifest_sha256=result["manifest_sha256"])
    if args.collector_status_sha256 is not None:
        ledger.require(receipt == args.collector_ledger_sha256, "retained ledger differs from the collector")
        record.update(version=2, collector_status_sha256=args.collector_status_sha256)
    if args.owner_receipt is not None:
        record.update(version=3, owner_receipt=args.owner_receipt, lease_sha256=args.lease_sha256)
    index = ledger.encode(record)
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
    refresh = getattr(args, "refresh_actions", False)
    if refresh:
        ledger.require(args.mode == "verify-store" and args.uploader is not None, "refresh needs upload evidence")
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
    spool = args.incoming.parent
    watched = args.collector_status_sha256 is not None
    owned = args.owner_receipt is not None
    if owned:
        ledger.require(watched and spool.name == "collection" and not out.resolve().is_relative_to(spool.parent.resolve()),
                       "separate worker and retention roots required")
    if watched:
        ledger.hexadecimal(args.collector_status_sha256)
        ledger.hexadecimal(args.collector_ledger_sha256)
        ledger.require(args.incoming.name == "incoming" and not out.resolve().is_relative_to(spool.resolve()),
                       "separate private collector and retention roots required")
    else:
        standalone(args.incoming)

    def incomplete(cases):
        return dict(current=False, release=False, store_verified=False, missing=shard_watch.diagnostics(plan, bindings, cases))

    missing, batches, hashes = shard_watch.deliveries(args.incoming, plan, args.schedule_sha256)
    if missing:
        return incomplete(missing)

    # Copying the fixed children's envelopes out of a spool must not discard their provenance.
    if not owned:
        ledger.require(not any(row["observation"].get("stage") == "offline_rehearsal"
                               for batch in batches for row in batch["records"]), "owner receipt required")

    def confirm_collection():
        if owned:
            owner = shard_owned.verify(spool.parent, run, scope, profile, bindings, parallel=args.parallel,
                                       trusted=args.schedule_sha256, owner_receipt=args.owner_receipt,
                                       lease_sha256=args.lease_sha256)
            raw = ledger.read_file(spool, "status.json")
            ledger.require(ledger.digest(raw) == owner["status_sha256"] == args.collector_status_sha256,
                           "unrelated owner and collector")
            status = ledger.decode(raw)
        else:
            status = shard_watch.verify(spool, run, scope, profile, bindings, parallel=args.parallel,
                                        trusted=args.schedule_sha256, status_sha256=args.collector_status_sha256)
        ledger.require(status["deliveries"] == hashes and status["receipt"] == args.collector_ledger_sha256,
                       "unrelated collector receipt or delivery")

    if watched:
        confirm_collection()

    def checked(root):
        result = retain(args, root, run, scope, profile, rules, batches, hashes)
        pinned = None
        if args.uploader is not None:
            pinned = check_uploader(args, run["gitcrab_sha"], started)
            result.update(uploader_verified=True, uploader_sha256=args.uploader_sha256)
            if args.upload_receipt is not None:
                result.update(upload_step_verified=True, upload_receipt_sha256=args.upload_receipt_sha256)
        if watched:
            confirm_collection()
            result.update(collector_verified=True, collector_status_sha256=args.collector_status_sha256)
            if owned:
                ledger.require(result["compatible"] is False, "offline rehearsal cannot establish compatibility")
                result.update(owner_verified=True, paired=False, behavioral_passes=0)
        else:
            standalone(args.incoming, hashes)
        removed = set()
        if refresh:
            current = refresh_actions(args, run["gitcrab_sha"], started, args.archive.stat().st_size)
            ledger.require(current == pinned, "upload timestamps changed")
            removed = recheck_deliveries(args, plan, hashes)
            if owned and not removed:
                confirm_collection()
        completed = retention.now()
        check_window(args, completed)
        ledger.require(completed >= started, "clock moved backwards")
        if removed:
            return incomplete({key for key in bindings if publication.alias(key)+".json" in removed})
        if refresh:
            result.update(actions_refreshed=True, checked_at=completed)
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
    cli.add_argument("--collector-status-sha256")
    cli.add_argument("--collector-ledger-sha256")
    cli.add_argument("--owner-receipt", help="original owner.json SHA-256 for a local offline rehearsal")
    cli.add_argument("--lease-sha256", help="independent supervisor pin for a lease-bound rehearsal")
    cli.add_argument("--refresh-actions", action="store_true", help="read current GitCrab Actions metadata via gh")
    cli.add_argument("--uploader", type=Path)
    cli.add_argument("--uploader-sha256")
    cli.add_argument("--upload-receipt", type=Path)
    cli.add_argument("--upload-receipt-sha256")
    for name in ("workflow-id", "job-id", "run-attempt"):
        cli.add_argument("--" + name, type=int)
    args = retention.parse_store(cli, argv, sharded=True)
    if (args.collector_status_sha256 is None) != (args.collector_ledger_sha256 is None):
        cli.error("supply both collector pins together")
    if args.owner_receipt is not None and args.collector_status_sha256 is None:
        cli.error("--owner-receipt requires both collector pins")
    if args.lease_sha256 is not None and args.owner_receipt is None:
        cli.error("--lease-sha256 requires --owner-receipt")
    pins = (args.uploader, args.uploader_sha256, args.workflow_id, args.job_id, args.run_attempt)
    if any(pin is not None for pin in pins) and (args.mode != "verify-store" or None in pins):
        cli.error("supply all uploader pins together with verify-store")
    if args.refresh_actions and args.uploader is None:
        cli.error("--refresh-actions requires the uploader pins")
    if ((args.upload_receipt is None) != (args.upload_receipt_sha256 is None)
            or (args.upload_receipt is not None and args.uploader is None)):
        cli.error("supply both upload receipt arguments together with the uploader pins")
    if (args.mode != "issue") != (args.index_sha256 is not None):
        cli.error("--index-sha256 is required only for verification")
    try:
        result = process(args)
    except retention.STORE_ERRORS:
        print(ledger.encode(dict(current=False, release=False, store_verified=False)).decode().strip())
        return 2
    print(ledger.encode(result).decode().strip())
    if not result["current"] or not result["compatible"]:
        return 1
    return int(args.serial is not None and not result["serial_budget_met"])


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
