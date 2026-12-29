"""R02 private wave handoff. Only a complete, pinned schedule may produce a ledger."""
import argparse
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

import ingest
import ledger
import publication
import shard_retention
import shards

now = time.monotonic_ns
SECOND = 1_000_000_000


def publish(out, name, record):
    with tempfile.NamedTemporaryFile(dir=out) as tmp:
        tmp.write(ledger.encode(record))
        tmp.flush()
        os.link(tmp.name, out / name)


def receive(folder, plan, wave, status, end):
    jobs = {publication.alias(job["case_id"]) + ".json": job for job in wave}
    status["pending"] = sorted(path[:-5] for path in jobs)
    accepted = status["deliveries"]
    ledger.require(not folder.is_symlink() and {p.name for p in folder.iterdir()} == accepted.keys(),
                   "premature or missing file")
    start = now()
    if start >= end:
        raise TimeoutError
    expires = {name: min(end, start + job["timeout_s"] * SECOND) for name, job in jobs.items()}
    publish(folder.parent, f"wave-{status['wave']}.json",
            dict(schedule_sha256=status["schedule_sha256"], wave=status["wave"], jobs=wave))
    while jobs:
        ledger.require(folder.is_dir() and not folder.is_symlink(), "changed incoming directory")
        names = {path.name for path in folder.iterdir()}
        ledger.require(accepted.keys() <= names <= accepted.keys() | jobs.keys(), "missing or unrequested file")
        for name in sorted(names & jobs.keys(), key=lambda entry: (expires[entry], entry)):
            if now() >= expires[name]:
                raise TimeoutError
            job = jobs[name]
            raw = ledger.read_file(folder, name)
            item = ledger.decode(raw)
            ledger.fields(item, ("case_id", "schedule_sha256", "batch"))
            ledger.require(item["schedule_sha256"] == status["schedule_sha256"]
                           and item["case_id"] == job["case_id"], "stale or misplaced shard")
            shards.delivery(plan, job, item["batch"])
            if now() >= expires[name]:
                raise TimeoutError
            accepted[name] = ledger.digest(raw)
            del jobs[name]
            status["pending"].remove(name[:-5])
        if jobs:
            remaining = min(expires[name] for name in jobs) - now()
            if remaining <= 0:
                raise TimeoutError
            time.sleep(min(100_000_000, remaining) / SECOND)


def collect(out, run, scope, profile, bindings, *, parallel, trusted):
    plan = shards.schedule(run, scope, profile, bindings, parallel=parallel)
    ledger.require(plan["full"] and plan["waves"] and shards.digest(plan) == trusted, "changed schedule")
    ledger.require(not any(job["dedicated"] for wave in plan["waves"] for job in wave),
                   "capacity requires a dedicated runner")
    ledger.require(not out.resolve().is_relative_to(ledger.ROOT), "private output required")
    out.mkdir(mode=0o700)
    folder = out / "incoming"
    status = dict(state="invalid", schedule_sha256=trusted, wave=0, pending=[], deliveries={},
                  release=False, behavioral_passes=0)
    try:
        folder.mkdir(mode=0o700)
        end = now() + plan["deadline_s"] * SECOND
        for index, wave in enumerate(plan["waves"], 1):
            status["wave"] = index
            receive(folder, plan, wave, status, end)
        missing, batches, hashes = shard_retention.deliveries(folder, plan, trusted)
        ledger.require(not missing and hashes == status["deliveries"], "changed delivery")
        receipt = ledger.seal(out / "ledger", run, scope, profile, ingest.collect(run, profile, batches))
        status.update(state="collected", receipt=receipt)
    except TimeoutError:
        status["state"] = "timeout"
        raise
    except KeyboardInterrupt:
        status["state"] = "interrupted"
        raise
    finally:
        publish(out, "status.json", status)
    return status


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("run", "scope", "profile", "bindings", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--parallel", type=int, required=True)
    cli.add_argument("--schedule-sha256", required=True)
    args = cli.parse_args(argv)
    try:
        ledger.require(not args.out.resolve().is_relative_to(args.scope.resolve()), "output inside inventory")
        profile = ingest.read(args.profile)
        scope = ledger.check_inventory(args.scope, profile)
        result = collect(args.out, ingest.read(args.run), scope, profile, ingest.read(args.bindings),
                         parallel=args.parallel, trusted=args.schedule_sha256)
    except KeyboardInterrupt:
        print("Collection interrupted. Stop the owned workers.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        print("Collection blocked. Check the private schedule and deliveries.", file=sys.stderr)
        return 2
    print(ledger.encode(dict(waves=result["wave"], deliveries=len(result["deliveries"]),
                             receipt=result["receipt"], release=False)).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main())
