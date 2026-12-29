"""R02 offline freshness check for a regenerated, sanitized HTTP publication."""
import argparse
from datetime import UTC, datetime
import io
import json
import os
from pathlib import Path
import stat
import time
import zipfile
import zlib

import ingest
import ledger
import publication


def window(issued, expires, now):
    ledger.require(all(type(t) is int and t > 0 for t in (issued, expires, now))
                   and issued <= now < expires, "outside the retention window")


def serial_inputs(args):
    return dict(serial=args.serial, serial_lock=args.serial_lock, serial_receipt=args.serial_receipt)


def manifest(args):
    """Use the independently planned run, including its unique ID, even on a repeated build."""
    for expected in (args.receipt, args.run_sha256, args.lock):
        ledger.hexadecimal(expected)
    index = ledger.read_file(args.ledger, "receipt.json")
    ledger.require(ledger.digest(index) == args.receipt, "unexpected ledger")
    ledger.require(ledger.decode(index)["run.json"] == args.run_sha256, "unexpected run")

    # Rebuild from the primary observations. A digest over the submitted public
    # directory alone would also endorse an extra private file or an edited score.
    files = publication.rebuild(args.ledger, args.receipt, args.scope, ingest.read(args.rules), args.lock,
                                **serial_inputs(args))
    publication.check(args.report, files)
    members = {name: dict(bytes=len(data), sha256=ledger.digest(data)) for name, data in files.items()}
    record = dict(version=1, scope="http-report-only", release=False, members=members,
                  run_sha256=args.run_sha256, ledger_sha256=args.receipt, lock_sha256=args.lock,
                  issued_at=args.issued_at, expires_at=args.expires_at)
    if args.serial is not None:
        summary = ledger.decode(files["summary.json"])
        performance = summary["performance"]
        record.update(version=2, scope="http-with-serial", serial_lock_sha256=performance["lock"],
                      serial_receipt_sha256=performance["receipt"], serial_budget_met=performance["serial_budget_met"],
                      compatible=summary["decisions"]["compatibility"])
    return record


def store_metadata(args, record, revision):
    workflow = record["workflow_run"]
    for found, expected in ((record["id"], args.artifact_id), (workflow["id"], args.workflow_run_id),
                            (workflow["repository_id"], args.repository_id),
                            (workflow["head_repository_id"], args.repository_id)):
        ledger.require(type(found) is int and found == expected and found > 0, "wrong artifact origin")
    ledger.require(record["name"] == args.artifact_name and workflow["head_sha"] == revision,
                   "wrong publication job")
    ledger.hexadecimal(args.archive_sha256)
    ledger.require(record["digest"] == "sha256:" + args.archive_sha256, "different archive receipt")
    ledger.require(record["expired"] is False, "expired artifact")
    for field, stamp in (("created_at", args.issued_at), ("expires_at", args.expires_at)):
        expected = datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        ledger.require(record[field] == expected, "different retention policy")


def check_store(args, members):
    info, archive = args.metadata, args.archive
    ledger.require(info.stat().st_size <= 65536, "oversized artifact metadata")
    record = ledger.decode(ledger.read_file(info.parent, info.name))
    run = ledger.read_file(args.ledger, "run.json")
    ledger.require(ledger.digest(run) == args.run_sha256, "changed run")
    store_metadata(args, record, ledger.decode(run)["gitcrab_sha"])
    # Bound archive overhead separately from the independently rebuilt member sizes.
    limit = sum(entry["bytes"] for entry in members.values()) + 1024 * 1024
    size = record["size_in_bytes"]
    ledger.require(type(size) is int and 0 < size <= limit and archive.stat().st_size == size,
                   "unexpected archive size")
    raw = ledger.read_file(archive.parent, archive.name)
    ledger.require(len(raw) == size and ledger.digest(raw) == args.archive_sha256, "changed archive")
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        entries = bundle.infolist()
        ledger.require(len(entries) == len(members) and {e.orig_filename for e in entries} == members.keys(),
                       "different archive members")
        for entry in entries:
            expected = members[entry.orig_filename]
            ledger.require(stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
                           and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                           and not entry.flag_bits & 1 and entry.file_size == expected["bytes"],
                           "invalid archive entry")
            with bundle.open(entry) as stream:
                contents = stream.read(expected["bytes"] + 1)
            ledger.require(ledger.digest(contents) == expected["sha256"], "changed member")


def now():
    return int(time.time())


def process(args):
    path = args.manifest
    ledger.require(not path.is_symlink() and all(not path.resolve().is_relative_to(root.resolve())
                                                for root in (args.report, args.ledger)),
                   "manifest must be separate")
    started = now()
    window(args.issued_at, args.expires_at, started)
    record = manifest(args)
    expected = ledger.encode(record)
    receipt = ledger.digest(expected)
    if args.mode in ("verify", "verify-store"):
        ledger.hexadecimal(args.manifest_sha256)
        ledger.require(receipt == args.manifest_sha256 and path.is_file() and path.read_bytes() == expected,
                       "different publication manifest")
    if args.mode == "verify-store":
        check_store(args, record["members"])
    completed = now()
    window(args.issued_at, args.expires_at, completed)
    ledger.require(completed >= started, "clock moved backwards")
    if args.mode == "issue":
        with path.open("xb") as out:
            out.write(expected)
    result = dict(manifest_sha256=receipt, expires_at=args.expires_at,
                  current=True, scope=record["scope"], release=False)
    if args.serial is not None:
        result.update(compatible=record["compatible"], serial_budget_met=record["serial_budget_met"],
                      capacity_verified=False)
    if args.mode == "verify-store":
        result["store_verified"] = True
    return result


STORE_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError,
                OverflowError, zipfile.BadZipFile, NotImplementedError, zlib.error, EOFError)


def parse_store(cli, argv, *, sharded=False):
    cli.add_argument("--serial", type=Path)
    cli.add_argument("--serial-lock")
    cli.add_argument("--serial-receipt")
    store = {"metadata": Path, "archive": Path, "archive-sha256": str, "artifact-id": int,
             "workflow-run-id": int, "repository-id": int, "artifact-name": str}
    if sharded:
        store.update({"store-issued-at": int, "store-expires-at": int})
    for name, kind in store.items():
        cli.add_argument("--" + name, type=kind)
    args = cli.parse_args(argv)
    serial = serial_inputs(args).values()
    if any(value is not None for value in serial) and None in serial:
        cli.error("supply the series, serial lock and serial receipt together")
    for name in store:
        present = getattr(args, name.replace("-", "_")) is not None
        if present != (args.mode == "verify-store"):
            cli.error("--" + name + " is required only with verify-store")
    return args


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("issue", "verify", "verify-store"))
    for name in ("ledger", "scope", "rules", "report", "manifest"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("run-sha256", "receipt", "lock"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--issued-at", type=int, required=True)
    cli.add_argument("--expires-at", type=int, required=True)
    cli.add_argument("--manifest-sha256")
    args = parse_store(cli, argv)
    if (args.mode != "issue") != (args.manifest_sha256 is not None):
        cli.error("--manifest-sha256 is required only for verification")
    try:
        result = process(args)
    except STORE_ERRORS:
        print(json.dumps(dict(current=False, release=False)))
        return 2
    print(json.dumps(result, sort_keys=True))
    return int(args.serial is not None and not (result["compatible"] and result["serial_budget_met"]))


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
