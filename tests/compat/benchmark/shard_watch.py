"""R02 private wave handoff. Only a complete, pinned schedule may produce a ledger."""
import argparse
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import time

import ingest
import ledger
import publication
import shards

now = time.monotonic_ns
SECOND = 1_000_000_000


def publish(out, name, record):
    with tempfile.NamedTemporaryFile(dir=out) as tmp:
        tmp.write(ledger.encode(record))
        tmp.flush()
        os.link(tmp.name, out / name)


def ticket(trusted, index, wave):
    return dict(schedule_sha256=trusted, wave=index, jobs=wave)


def barrier(folder, issued, accepted, checked):
    """Recheck the files behind the completed waves before dispatching more work."""
    out = folder.parent
    ledger.require(not out.is_symlink() and not folder.is_symlink(), "indirect spool")
    ledger.require({p.name for p in out.glob("wave-*.json")} == issued.keys(), "changed ticket set")
    ledger.require({p.name for p in folder.iterdir()} == accepted.keys(), "changed delivery set")
    for directory, pins in ((out, issued), (folder, accepted)):
        for name, expected in pins.items():
            path = directory / name
            info = path.lstat()
            ledger.require(stat.S_ISREG(info.st_mode), "indirect wave file")
            # Avoid rereading all prior batches at every barrier. Final sealing
            # still rereads every byte independently of these filesystem hints.
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if checked.get(path) != stamp:
                ledger.require(ledger.digest(ledger.read_file(directory, name)) == expected, "changed wave file")
                checked[path] = stamp


def receive(folder, plan, wave, status, end, *, run, cases, controller=None):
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
            ticket(status["schedule_sha256"], status["wave"], wave))
    while jobs:
        ledger.require(folder.is_dir() and not folder.is_symlink(), "changed incoming directory")
        if controller is not None:
            controller.poll(folder, status["wave"], wave, expires)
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
            # Validate just this case before its dependents can receive a ticket.
            profile = [cases[job["case_id"]]]
            ledger.validate_payloads(profile, ingest.collect(run, profile, [item["batch"]]))
            digest = ledger.digest(raw)
            if controller is not None:
                controller.accept(name, digest)
            if now() >= expires[name]:
                raise TimeoutError
            accepted[name] = digest
            del jobs[name]
            status["pending"].remove(name[:-5])
        if jobs:
            remaining = min(expires[name] for name in jobs) - now()
            if remaining <= 0:
                raise TimeoutError
            time.sleep(min(100_000_000, remaining) / SECOND)


def full_plan(run, scope, profile, bindings, parallel, trusted):
    plan = shards.schedule(run, scope, profile, bindings, parallel=parallel)
    ledger.require(plan["full"] and plan["waves"] and shards.digest(plan) == trusted, "changed schedule")
    ledger.require(not any(job["dedicated"] for wave in plan["waves"] for job in wave),
                   "capacity requires a dedicated runner")
    return plan


def schedule(out, run, scope, profile, bindings, parallel, trusted):
    ledger.require(not out.resolve().is_relative_to(ledger.ROOT), "private output required")
    return full_plan(run, scope, profile, bindings, parallel, trusted)


def tickets(out, plan, trusted):
    issued = {}
    for i, wave in enumerate(plan["waves"], 1):
        name = f"wave-{i}.json"
        expected = ledger.encode(ticket(trusted, i, wave))
        ledger.require(ledger.read_file(out, name) == expected, "changed wave ticket")
        issued[name] = ledger.digest(expected)
    return issued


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


def confirm_ledger(directory, receipt, run, scope, profile, batches):
    measured = ledger.verify(directory, receipt)
    ledger.require(ledger.encode(measured[:3]) == ledger.encode([run, scope, profile]), "different ledger inputs")
    check_ledger(directory, run, profile, batches)


def confirm_spool(out, issued, accepted, names):
    # The ledger may take longer than the worker handoff. Reopen every input without cached stamps.
    barrier(out / "incoming", issued, accepted, {})
    ledger.require({p.name for p in out.iterdir()} == names, "changed spool contents")


def verify(out, run, scope, profile, bindings, *, parallel, trusted, status_sha256):
    """Reopen a stopped collector's private spool using a separately saved status pin."""
    plan = schedule(out, run, scope, profile, bindings, parallel, trusted)
    ledger.hexadecimal(status_sha256)
    ledger.require(out.is_dir() and not out.is_symlink(), "missing or indirect spool")
    count = len(plan["waves"])
    names = {"incoming", "ledger", "status.json"} | {f"wave-{i}.json" for i in range(1, count+1)}
    ledger.require({path.name for path in out.iterdir()} == names, "unexpected spool contents")
    raw = ledger.read_file(out, "status.json")
    ledger.require(ledger.digest(raw) == status_sha256, "different collector status")
    receipt = ledger.decode(raw)["receipt"]
    issued = tickets(out, plan, trusted)
    missing, batches, hashes = deliveries(out / "incoming", plan, trusted)
    expected = dict(state="collected", schedule_sha256=trusted, wave=count, pending=[], deliveries=hashes,
                    receipt=receipt, release=False, behavioral_passes=0)
    ledger.require(not missing and raw == ledger.encode(expected), "inconsistent collection status")
    confirm_ledger(out / "ledger", receipt, run, scope, profile, batches)
    confirm_spool(out, issued, hashes, names)
    ledger.require(ledger.read_file(out, "status.json") == raw, "changed collector status")
    return expected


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


def collect(out, run, scope, profile, bindings, *, parallel, trusted, controller=None):
    plan = schedule(out, run, scope, profile, bindings, parallel, trusted)
    cases = {case["case_id"]: case for case in profile}
    out.mkdir(mode=0o700)
    folder = out / "incoming"
    status = dict(state="invalid", schedule_sha256=trusted, wave=0, pending=[], deliveries={},
                  release=False, behavioral_passes=0)
    try:
        folder.mkdir(mode=0o700)
        issued, checked = {}, {}
        end = now() + plan["deadline_s"] * SECOND
        for index, wave in enumerate(plan["waves"], 1):
            if controller is not None:
                controller.guard()
            status["wave"] = index
            receive(folder, plan, wave, status, end, run=run, cases=cases, controller=controller)
            issued[f"wave-{index}.json"] = ledger.digest(ledger.encode(ticket(trusted, index, wave)))
            barrier(folder, issued, status["deliveries"], checked)
            if now() >= end:
                raise TimeoutError
        if controller is not None:
            controller.guard()
        tickets(out, plan, trusted)
        missing, batches, hashes = deliveries(folder, plan, trusted)
        ledger.require(not missing and hashes == status["deliveries"], "changed delivery")
        with tempfile.TemporaryDirectory(dir=out) as name:
            stage = Path(name)
            directory = stage / "ledger"
            receipt = ledger.seal(directory, run, scope, profile, ingest.collect(run, profile, batches))
            confirm_ledger(directory, receipt, run, scope, profile, batches)
            confirm_spool(out, issued, hashes, issued.keys() | {"incoming", stage.name})
            ledger.require(not stage.is_symlink(), "indirect staging directory")
            if controller is not None:
                controller.guard()
            directory.rename(out / "ledger")
        status.update(state="collected", receipt=receipt)
    except TimeoutError:
        status["state"] = "timeout"
        raise
    except KeyboardInterrupt:
        status["state"] = "interrupted"
        raise
    finally:
        if status["state"] != "collected":
            missing = {key for key in bindings if publication.alias(key) + ".json" not in status["deliveries"]}
            status["unaccepted"] = diagnostics(plan, bindings, missing)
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
    cli.add_argument("--verify-status", help="verify a private collection against its separately saved status SHA-256")
    args = cli.parse_args(argv)
    try:
        ledger.require(not args.out.resolve().is_relative_to(args.scope.resolve()), "output inside inventory")
        profile = ingest.read(args.profile)
        scope = ledger.check_inventory(args.scope, profile)
        inputs = args.out, ingest.read(args.run), scope, profile, ingest.read(args.bindings)
        if args.verify_status is None:
            result = collect(*inputs, parallel=args.parallel, trusted=args.schedule_sha256)
        else:
            result = verify(*inputs, parallel=args.parallel, trusted=args.schedule_sha256,
                            status_sha256=args.verify_status)
    except KeyboardInterrupt:
        print("Verification interrupted." if args.verify_status is not None else
              "Collection interrupted. Stop the owned workers.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        print("Collection blocked. Check the private schedule and deliveries.", file=sys.stderr)
        return 2
    print(ledger.encode(dict(waves=result["wave"], deliveries=len(result["deliveries"]),
                             receipt=result["receipt"], release=False, status_sha256=ledger.digest(ledger.encode(result)),
                             verified=args.verify_status is not None)).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main())
