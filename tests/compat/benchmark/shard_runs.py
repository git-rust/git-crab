"""Rehearse a full offline schedule as consecutive, independently owned runs."""
import argparse
import os
from pathlib import Path
import secrets
import subprocess
import sys

import ingest
import ledger
import shard_batches as batches
import shard_owned as owned
import shard_watch as watch
import shards


def layout(plan):
    """Keep waves indivisible and enforce the original deadline across all runs."""
    estimate = owned.budget(plan)
    limits = estimate["limits"]
    ledger.require(estimate["excess"].keys() <= {"jobs", "slots"}
                   and estimate["peak_workers"] <= limits["jobs"]
                   and estimate["peak_slots"] <= limits["slots"], "wave or schedule exceeds budget")
    rows = []
    for index, wave in enumerate(plan["waves"], 1):
        slots = sum(map(owned.size, wave))
        if (not rows or rows[-1]["jobs"] + len(wave) > limits["jobs"]
                or rows[-1]["slots"] + slots > limits["slots"]):
            rows.append(dict(first_wave=index, jobs=0, slots=0, deadline_s=0))
        row = rows[-1]
        row["last_wave"] = index
        row["slots"] += slots
        row["jobs"] += len(wave)
        row["deadline_s"] += max(job["timeout_s"] for job in wave)
    return dict(schedule_sha256=shards.digest(plan), limits=limits, runs=rows)


def check_time(end):
    if end is not None and watch.now() >= end:
        raise TimeoutError


def traverse(out, plan, run, profile, ranges, session, *, end=None, receipts=None):
    """Bind each local ticket to this invocation and every preceding handoff."""
    ledger.hexadecimal(session)
    if receipts is not None:
        ledger.require(isinstance(receipts, list) and len(receipts) == len(ranges["runs"]), "incomplete receipt list")
        for digest in receipts:
            ledger.hexadecimal(digest)
    pin = shards.digest(ranges)
    completed = []
    blocked = 0
    for number, row in enumerate(ranges["runs"], 1):
        check_time(end)
        part = dict(plan, full=False, waves=plan["waves"][row["first_wave"]-1:row["last_wave"]],
                    deadline_s=row["deadline_s"], runs_sha256=pin, number=number, session=session,
                    predecessor=completed[-1] if completed else None)
        estimate = owned.batch_budget(part)
        ledger.require(not estimate["excess"] and len(estimate["slot_batches"]) == 1, "invalid run budget")
        receipt = None if receipts is None else receipts[number-1]
        result = batches._process(out / f"run-{number}", part, run, profile, shards.digest(part),
                                  estimate["slot_batches_sha256"], estimate["slot_batches"], receipt, end)
        ledger.require(len(result["jobs"]) == row["jobs"] and result["blocked"] == row["slots"],
                       "incomplete offline run")
        completed.append(shards.digest(result))
        blocked += result["blocked"]
        check_time(end)
    return dict(state="offline_runs", schedule_sha256=ranges["schedule_sha256"], runs_sha256=pin,
                session=session, receipts=completed, blocked=blocked, behavioral_passes=0, paired=False, release=False)


def rehearse(out, run, scope, profile, bindings, *, parallel, trusted, layout_sha256, receipt=None):
    plan = watch.schedule(out, run, scope, profile, bindings, parallel, trusted)
    ranges = layout(plan)
    ledger.require(shards.digest(ranges) == layout_sha256, "unexpected run boundaries")
    names = {f"run-{i}" for i in range(1, len(ranges["runs"])+1)}
    end = None
    if receipt is None:
        out.mkdir(mode=0o700)
        end = watch.now() + plan["deadline_s"] * watch.SECOND
        saved = traverse(out, plan, run, profile, ranges, secrets.token_hex(32), end=end)
        raw = ledger.encode(saved)
    else:
        ledger.hexadecimal(receipt)
        ledger.require(not out.is_symlink(), "indirect rehearsal")
        raw = ledger.read_file(out, "runs.json")
        ledger.require(ledger.digest(raw) == receipt, "unexpected rehearsal receipt")
        saved = ledger.decode(raw)
        names.add("runs.json")
    ledger.require(isinstance(saved["receipts"], list), "missing owner receipts")
    checked = traverse(out, plan, run, profile, ranges, saved["session"], receipts=saved["receipts"], end=end)
    ledger.require(ledger.encode(checked) == raw, "changed run evidence")
    ledger.require(not out.is_symlink() and {p.name for p in out.iterdir()} == names, "run set changed during review")
    if receipt is None:
        check_time(end)
        watch.publish(out, "runs.json", checked)
    ledger.require(ledger.read_file(out, "runs.json") == raw, "changed rehearsal receipt")
    return checked


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("run", "scope", "profile", "bindings"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--parallel", type=int, required=True)
    cli.add_argument("--schedule-sha256", required=True)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan-only", action="store_true")
    mode.add_argument("--out", type=Path)
    cli.add_argument("--runs-sha256")
    cli.add_argument("--verify-owner", metavar="SHA256")
    args = cli.parse_args(argv)
    if args.plan_only and (args.runs_sha256 is not None or args.verify_owner is not None):
        cli.error("run receipt arguments require --out")
    if args.out is not None and not args.runs_sha256:
        cli.error("--out requires --runs-sha256")
    try:
        profile = ingest.read(args.profile)
        scope = ledger.check_inventory(args.scope, profile)
        inputs = ingest.read(args.run), scope, profile, ingest.read(args.bindings)
        if args.plan_only:
            plan = watch.full_plan(*inputs, args.parallel, args.schedule_sha256)
            ranges = layout(plan)
            data = dict(ranges, runs_sha256=shards.digest(ranges), executed=False)
        else:
            ledger.require(not args.out.resolve().is_relative_to(args.scope.resolve()), "private output required")
            result = rehearse(args.out, *inputs, parallel=args.parallel, trusted=args.schedule_sha256,
                              layout_sha256=args.runs_sha256, receipt=args.verify_owner)
            data = dict(state=result["state"], workers=len(profile), runs=len(result["receipts"]),
                        blocked=result["blocked"], verified=args.verify_owner is not None,
                        owner_receipt=shards.digest(result), runs_sha256=result["runs_sha256"])
    except KeyboardInterrupt:
        print("Run sequence interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError,
            subprocess.SubprocessError):
        print("Run sequence blocked.", file=sys.stderr)
        return 2
    print(ledger.encode(dict(data, paired=False, release=False, behavioral_passes=0)).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
