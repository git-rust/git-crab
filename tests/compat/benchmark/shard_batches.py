"""Rehearse pinned wave batches with fixed offline workers, without sealing an F02 ledger."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

import ingest
import ledger
import publication
import shard_blocked
import shard_owned as owned
import shard_watch as watch
import shards


def check_batch(out, plan, trusted, owner, batch, jobs):
    """Reproduce each child one at a time. No worker-supplied result becomes a new input."""
    deliveries = {}
    for index in range(batch["first_wave"], batch["last_wave"] + 1):
        for job in plan["waves"][index - 1]:
            name = publication.alias(job["case_id"]) + ".json"
            incoming = out / "collection" / "incoming" / name
            expected = shard_blocked.blocked(owned.worker_request(plan, trusted, owner, job))
            digest = shards.digest(expected)
            ledger.require(ledger.digest(ledger.read_file(incoming.parent, name)) == digest,
                           "different blocked worker output")
            marker = owned.handoff(out / "workers" / name, incoming)
            jobs[name] = dict(wave=index, slots=owned.size(job), exit=0, forced=False, handoff_sha256=marker)
            deliveries[name] = digest
    ledger.require(len(deliveries) == batch["jobs"]
                   and sum(jobs[name]["slots"] for name in deliveries) == batch["slots"], "wrong batch size")
    return dict(batch, deliveries_sha256=shards.digest(deliveries))


def dispatch(out, plan, rows, run, profile, controller, deadline=None):
    spool = out / "collection"
    folder = spool / "incoming"
    spool.mkdir(mode=0o700)
    folder.mkdir(mode=0o700)
    cases = {case["case_id"]: case for case in profile}
    status = dict(schedule_sha256=controller.trusted, deliveries={})
    issued, checked, jobs, batches = {}, {}, {}, []
    end = watch.now() + plan["deadline_s"] * watch.SECOND
    if deadline is not None:
        end = min(end, deadline)
    for row in rows:
        for index in range(row["first_wave"], row["last_wave"] + 1):
            controller.guard()
            status["wave"] = index
            wave = plan["waves"][index - 1]
            watch.receive(folder, plan, wave, status, end, run=run, cases=cases, controller=controller)
            issued[f"wave-{index}.json"] = shards.digest(watch.ticket(controller.trusted, index, wave))
            watch.barrier(folder, issued, status["deliveries"], checked)
        batches.append(check_batch(out, plan, controller.trusted, controller.owner, row, jobs))
        ledger.require(not controller.active and controller.jobs == jobs
                       and controller.digests == status["deliveries"], "incomplete batch handoff")
        if watch.now() >= end:
            raise TimeoutError
    return batches


def complete(out, plan, trusted, layout, owner, rows):
    ledger.hexadecimal(owner)
    spool = out / "collection"
    workers = out / "workers"
    ledger.require(not out.is_symlink() and not workers.is_symlink() and not spool.is_symlink()
                   and not (spool / "incoming").is_symlink(), "indirect batch directory")
    tickets = watch.tickets(spool, plan, trusted)
    jobs = {}
    batches = [check_batch(out, plan, trusted, owner, row, jobs) for row in rows]
    ledger.require({p.name for p in workers.iterdir()} == jobs.keys()
                   and {p.name for p in (spool / "incoming").iterdir()} == jobs.keys()
                   and {p.name for p in spool.iterdir()} == tickets.keys() | {"incoming"}, "changed batch file set")
    return dict(state="offline_batches", schedule_sha256=trusted, slot_batches_sha256=layout,
                owner_sha256=owner, lease_sha256=None, jobs=jobs, batches=batches,
                blocked=sum(row["slots"] for row in rows), behavioral_passes=0, release=False)


def rehearse(out, run, scope, profile, bindings, *, parallel, trusted, layout, receipt=None):
    plan = watch.schedule(out, run, scope, profile, bindings, parallel, trusted)
    estimate = owned.batch_budget(plan)
    rows = estimate["slot_batches"]
    ledger.require(rows and layout == estimate["slot_batches_sha256"], "unavailable or changed batch layout")
    return _process(out, plan, run, profile, trusted, layout, rows, receipt)


def _process(out, plan, run, profile, trusted, layout, rows, receipt, deadline=None):
    """Execute or verify a validated wave range. Only the caller constructs the plan."""
    if receipt is not None:
        ledger.hexadecimal(receipt)
        ledger.require(not out.is_symlink() and {p.name for p in out.iterdir()} == {"workers", "collection", "owner.json"},
                       "unexpected rehearsal contents")
        raw = ledger.read_file(out, "owner.json")
        ledger.require(ledger.digest(raw) == receipt, "changed receipt")
        saved = ledger.decode(raw)
        ledger.require(saved["state"] == "offline_batches", "unfinished batch rehearsal")
        expected = complete(out, plan, trusted, layout, saved["owner_sha256"], rows)
        ledger.require(ledger.encode(expected) == raw == ledger.read_file(out, "owner.json"), "changed batch evidence")
        return expected
    with owned.supervise(out, plan, trusted) as (controller, result):
        batches = dispatch(out, plan, rows, run, profile, controller, deadline)
        expected = complete(out, plan, trusted, layout, controller.owner, rows)
        ledger.require(expected["jobs"] == controller.jobs and expected["batches"] == batches
                       and {p.name for p in out.iterdir()} == {"workers", "collection"}, "changed batch handoff")
        controller.guard()
        result.update(expected)
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("run", "scope", "profile", "bindings", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--parallel", type=int, required=True)
    cli.add_argument("--schedule-sha256", required=True)
    cli.add_argument("--batch-sha256", required=True)
    cli.add_argument("--verify-owner", metavar="SHA256")
    args = cli.parse_args(argv)
    try:
        ledger.require(not args.out.resolve().is_relative_to(args.scope.resolve()), "private output required")
        profile = ingest.read(args.profile)
        scope = ledger.check_inventory(args.scope, profile)
        result = rehearse(args.out, ingest.read(args.run), scope, profile, ingest.read(args.bindings),
                          parallel=args.parallel, trusted=args.schedule_sha256, layout=args.batch_sha256,
                          receipt=args.verify_owner)
    except KeyboardInterrupt:
        print("Batch rehearsal interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError,
            subprocess.SubprocessError):
        print("Batch rehearsal blocked.", file=sys.stderr)
        return 2
    print(ledger.encode(dict(state=result["state"], workers=len(result["jobs"]), blocked=result["blocked"],
                             batches=len(result["batches"]), owner_receipt=shards.digest(result),
                             verified=args.verify_owner is not None, paired=False, release=False,
                             behavioral_passes=0)).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
