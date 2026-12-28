"""R02 offline freshness check for a regenerated, sanitized HTTP publication."""
import argparse
import json
import os
from pathlib import Path
import time

import ingest
import ledger
import publication


def window(issued, expires, now):
    ledger.require(all(type(t) is int and t > 0 for t in (issued, expires, now))
                   and issued <= now < expires, "outside the retention window")


def manifest(args):
    """Use the independently planned run, including its unique ID, even on a repeated build."""
    for expected in (args.receipt, args.run_sha256, args.lock):
        ledger.hexadecimal(expected)
    index = ledger.read_file(args.ledger, "receipt.json")
    ledger.require(ledger.digest(index) == args.receipt, "unexpected ledger")
    ledger.require(ledger.decode(index)["run.json"] == args.run_sha256, "unexpected run")

    # Rebuild from the primary observations. A digest over the submitted public
    # directory alone would also endorse an extra private file or an edited score.
    files = publication.rebuild(args.ledger, args.receipt, args.scope, ingest.read(args.rules), args.lock)
    publication.check(args.report, files)
    members = {name: dict(bytes=len(data), sha256=ledger.digest(data)) for name, data in files.items()}
    return ledger.encode(dict(version=1, scope="http-report-only", release=False, members=members,
                              run_sha256=args.run_sha256, ledger_sha256=args.receipt, lock_sha256=args.lock,
                              issued_at=args.issued_at, expires_at=args.expires_at))


def now():
    return int(time.time())


def process(args):
    path = args.manifest
    ledger.require(not path.is_symlink() and all(not path.resolve().is_relative_to(root.resolve())
                                                for root in (args.report, args.ledger)),
                   "manifest must be separate")
    started = now()
    window(args.issued_at, args.expires_at, started)
    expected = manifest(args)
    receipt = ledger.digest(expected)
    if args.mode == "verify":
        ledger.hexadecimal(args.manifest_sha256)
        ledger.require(receipt == args.manifest_sha256 and path.is_file() and path.read_bytes() == expected,
                       "different publication manifest")
    completed = now()
    window(args.issued_at, args.expires_at, completed)
    ledger.require(completed >= started, "clock moved backwards")
    if args.mode == "issue":
        with path.open("xb") as out:
            out.write(expected)
    return dict(manifest_sha256=receipt, expires_at=args.expires_at,
                current=True, scope="http-report-only", release=False)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("issue", "verify"))
    for name in ("ledger", "scope", "rules", "report", "manifest"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("run-sha256", "receipt", "lock"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--issued-at", type=int, required=True)
    cli.add_argument("--expires-at", type=int, required=True)
    cli.add_argument("--manifest-sha256")
    args = cli.parse_args(argv)
    if (args.mode == "verify") != (args.manifest_sha256 is not None):
        cli.error("--manifest-sha256 is required only for verification")
    try:
        result = process(args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        print(json.dumps(dict(current=False, release=False)))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
