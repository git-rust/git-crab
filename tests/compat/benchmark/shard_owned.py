"""R02 offline exercise of a complete schedule with supervised, non-networked children."""
import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import os
from pathlib import Path
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time

import fixtures
import ingest
import ledger
import publication
import shard_blocked
import shard_watch as watch
import shards

SLOT_LIMIT = 100_000
JOB_LIMIT = 4096


def lease_digest(trusted, origins):
    """The trusted supervisor keeps administrator material out of the pin and every child."""
    ledger.hexadecimal(trusted)
    ledger.require(type(origins) is tuple and len(origins) == 2, "need two leases")
    fixtures.validate_pair(origins)
    return shards.digest(dict(schedule_sha256=trusted, leases=[asdict(o.lease) for o in origins]))


def size(job):
    return len(job["legs"]) * job["attempts"] * len(job["steps"]) * len(ledger.SIDES)


def budget(plan):
    """Count the pinned workload without expanding trials, starting workers or naming cases."""
    limits = dict(jobs=JOB_LIMIT, slots=SLOT_LIMIT, per_job=4096, deadline_s=86400)
    waves = plan["waves"]
    counts = [[size(job) for job in wave] for wave in waves]
    required = dict(jobs=sum(map(len, counts)), slots=sum(map(sum, counts)),
                    per_job=max(map(max, counts)), deadline_s=plan["deadline_s"])
    excess = {k: value - limits[k] for k, value in required.items() if value > limits[k]}
    return dict(required=required, limits=limits, excess=excess, waves=len(waves),
                peak_workers=max(map(len, waves)), peak_slots=max(map(sum, counts)))


def worker_bytes(run_id, job):
    """Logical JSON bytes for one fixed offline worker, including its trailing newline."""
    legs, steps, attempts = job["legs"], job["steps"], job["attempts"]
    # Size just one pair with blank labels, one-digit attempts and fixed-width digests.
    template = dict(job, legs=[""], steps=[""], attempts=1)
    pin = "0"*64
    envelope = shard_blocked.blocked(dict(job=template, run_id=run_id, run_sha256=pin,
                                          schedule_sha256=pin, owner_sha256=pin))
    pair = envelope["batch"]["records"]
    envelope["batch"]["records"] = []
    # Each record's encoded newline accounts for a comma except after the last record.
    pair_bytes = sum(len(ledger.encode(row)) for row in pair)
    combinations = len(legs)*len(steps)
    # The validated leg and step tokens need no JSON escapes.
    labels = len(steps)*sum(map(len, legs)) + len(legs)*sum(map(len, steps))
    extra_digits, boundary = 0, 10
    while boundary <= attempts:
        extra_digits += attempts - boundary + 1
        boundary *= 10
    return (len(ledger.encode(envelope)) - 1 + pair_bytes*combinations*attempts
            + len(pair)*(labels*attempts + combinations*extra_digits))


def wave_demand(plan):
    """Describe each sequential wave without exposing job identities or expanding trials."""
    rows = []
    for i, wave in enumerate(plan["waves"], 1):
        rows.append(dict(wave=i, workers=len(wave), slots=sum(map(size, wave)),
                         leg_attempts=sum(len(job["legs"])*job["attempts"] for job in wave),
                         deadline_s=max(job["timeout_s"] for job in wave),
                         worker_seconds=sum(job["timeout_s"] for job in wave),
                         worker_bytes=sum(worker_bytes(plan["run_id"], job) for job in wave)))
    return dict(wave_demand=rows, leg_attempts=sum(row["leg_attempts"] for row in rows),
                peak_leg_attempts=max(row["leg_attempts"] for row in rows),
                worker_seconds=sum(row["worker_seconds"] for row in rows),
                worker_bytes=sum(row["worker_bytes"] for row in rows),
                peak_wave_bytes=max(row["worker_bytes"] for row in rows))


def batch_budget(plan):
    """Partition a pinned full schedule at wave barriers without resetting any other limit."""
    estimate = budget(plan)
    limit = estimate["limits"]["slots"]
    batches = []
    if estimate["excess"].keys() <= {"slots"} and estimate["peak_slots"] <= limit:
        for row in wave_demand(plan)["wave_demand"]:
            if not batches or batches[-1]["slots"] + row["slots"] > limit:
                batches.append(dict(first_wave=row["wave"], jobs=0, slots=0, leg_attempts=0,
                                    deadline_s=0, worker_seconds=0, worker_bytes=0))
            batch = batches[-1]
            batch["last_wave"] = row["wave"]
            batch["jobs"] += row["workers"]
            for field in ("slots", "leg_attempts", "deadline_s", "worker_seconds", "worker_bytes"):
                batch[field] += row[field]
    pin = shards.digest(dict(schedule_sha256=shards.digest(plan), slot_batches=batches)) if batches else None
    return dict(estimate, slot_batches=batches, slot_batches_sha256=pin)


def launch(root, request, output):
    # No inherited environment, worker-supplied executable, input-derived argv or shell.
    command = [sys.executable, "-I", "-S", "-B", str(Path(shard_blocked.__file__).resolve())]
    with tempfile.TemporaryFile(dir=root) as source, output.open("xb") as target:
        source.write(ledger.encode(request))
        source.seek(0)
        return subprocess.Popen(command, cwd=root, env={"LC_ALL": "C", "TZ": "UTC"}, start_new_session=True,
                                stdin=source, stdout=target, stderr=subprocess.DEVNULL)


def worker_request(plan, trusted, owner, job):
    return dict(job=job, run_id=plan["run_id"], run_sha256=plan["run_sha256"],
                schedule_sha256=trusted, owner_sha256=owner)


def handoff(worker, incoming):
    """Pin the two names of the same local file at delivery, before the next wave."""
    source, target = worker.lstat(), incoming.lstat()
    ledger.require(stat.S_ISREG(source.st_mode) and source.st_nlink == target.st_nlink == 2
                   and os.path.samestat(source, target), "detached worker output")
    return shards.digest([source.st_dev, source.st_ino, source.st_size, source.st_mtime_ns, source.st_ctime_ns])


class Controller:
    def __init__(self, root, plan, trusted, origins, pin):
        self.root, self.plan, self.trusted = root, plan, trusted
        self.origins, self.pin = origins, pin
        self.owner = shards.digest(dict(schedule_sha256=trusted, lease_sha256=pin, nonce=secrets.token_hex(32)))
        self.cancelled = False
        self.wave = 0
        self.active = {}
        self.storage = None
        self.jobs = {}
        self.digests = {}
        self.guard()

    def cancel(self, *_):
        # Defer raising until the newly created child is registered for cleanup.
        self.cancelled = True

    def guard(self):
        if self.cancelled:
            raise KeyboardInterrupt
        if self.storage is not None:
            entry = self.root.lstat()
            ledger.require((entry.st_dev, entry.st_ino) == self.storage, "worker directory changed")
        if self.origins is None:
            ledger.require(self.pin is None, "no live lease")
            return
        ledger.require(lease_digest(self.trusted, self.origins) == self.pin, "unbound lease")
        for origin in self.origins:
            current = origin.verify()
            ledger.require(isinstance(current, fixtures.Lease) and fixtures.positive(current.admin_id)
                           and current == origin.lease, "changed lease")

    def start(self, name, job):
        self.guard()
        ledger.require(name not in self.jobs, "repeat launch")
        request = worker_request(self.plan, self.trusted, self.owner, job)
        self.active[name] = launch(self.root, request, self.root/name)
        self.jobs[name] = dict(wave=self.wave, slots=size(job), exit=None, forced=False)

    def poll(self, folder, index, wave, expires):
        self.guard()
        expected = watch.ticket(self.trusted, index, self.plan["waves"][index-1])
        ledger.require(ledger.read_file(folder.parent, f"wave-{index}.json") == ledger.encode(expected),
                       "unexpected ticket")
        if self.wave != index:
            ledger.require(ledger.encode(wave) == ledger.encode(expected["jobs"]), "changed dispatch")
            ledger.require(index == self.wave + 1 and not self.active, "unfinished wave")
            self.wave = index
            for job in wave:
                name = publication.alias(job["case_id"])+".json"
                if watch.now() >= min(expires.values()):
                    raise TimeoutError
                self.start(name, job)
        for name, child in list(self.active.items()):
            if watch.now() >= expires[name]:
                raise TimeoutError
            code = child.poll()
            if code is None:
                continue
            self.jobs[name]["exit"] = code
            del self.active[name]
            ledger.require(code == 0, "offline worker failed")
            raw = ledger.read_file(self.root, name)
            item = ledger.decode(raw)
            # The collector separately checks every slot, driver, run, envelope and deadline.
            for record in item["batch"]["records"]:
                ledger.require(record["event"]["state"] == "blocked" and record["observation"] ==
                               dict(stage="offline_rehearsal", owner_sha256=self.owner), "foreign observation")
            self.guard()
            self.digests[name] = ledger.digest(raw)
            os.link(self.root/name, folder/name)
            self.jobs[name]["handoff_sha256"] = handoff(self.root/name, folder/name)

    def accept(self, name, digest):
        self.guard()
        ledger.require(self.digests.get(name) == digest, "unowned delivery")

    def stop(self):
        # The fixed interpreter never forks. Signal only our unreaped child handles.
        for child in self.active.values():
            child.terminate()
        deadline = time.monotonic() + 1
        for name, child in self.active.items():
            try:
                code = child.wait(timeout=max(0, deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                self.jobs[name]["forced"] = True
                child.kill()
                code = child.wait(timeout=5)
            self.jobs[name]["exit"] = code
        self.active.clear()


def rehearsal_plan(out, run, scope, profile, bindings, parallel, trusted):
    plan = watch.schedule(out/"collection", run, scope, profile, bindings, parallel, trusted)
    ledger.require(not budget(plan)["excess"], "rehearsal exceeds local budget")
    return plan


def completed(out, plan, status, owner, lease_sha256):
    """Rebuild the receipt from the frozen jobs and a verified collection."""
    ledger.hexadecimal(owner)
    workers, incoming = out/"workers", out/"collection"/"incoming"
    ledger.require(not workers.is_symlink() and not incoming.is_symlink()
                   and {p.name for p in workers.iterdir()} == status["deliveries"].keys(), "changed worker set")
    jobs = {}
    trusted = status["schedule_sha256"]
    for index, wave in enumerate(plan["waves"], 1):
        for job in wave:
            name = publication.alias(job["case_id"])+".json"
            request = worker_request(plan, trusted, owner, job)
            # watch.verify already hashed the linked file. Reproduce its exact blocked payload.
            ledger.require(shards.digest(shard_blocked.blocked(request)) == status["deliveries"][name],
                           "different worker output")
            jobs[name] = dict(wave=index, slots=size(job), exit=0, forced=False,
                              handoff_sha256=handoff(workers/name, incoming/name))
    return dict(state="rehearsed", schedule_sha256=trusted, owner_sha256=owner, lease_sha256=lease_sha256,
                jobs=jobs, blocked=sum(job["slots"] for job in jobs.values()), status_sha256=shards.digest(status),
                ledger_sha256=status["receipt"], release=False, behavioral_passes=0)


def verify(out, run, scope, profile, bindings, *, parallel, trusted, owner_receipt, lease_sha256=None):
    """Reopen an immutable local rehearsal without workers or live lease callbacks."""
    ledger.hexadecimal(owner_receipt)
    if lease_sha256 is not None:
        ledger.hexadecimal(lease_sha256)
    plan = rehearsal_plan(out, run, scope, profile, bindings, parallel, trusted)
    ledger.require(not out.is_symlink() and {p.name for p in out.iterdir()} == {"workers", "collection", "owner.json"},
                   "unexpected rehearsal contents")
    raw = ledger.read_file(out, "owner.json")
    ledger.require(ledger.digest(raw) == owner_receipt, "different owner receipt")
    saved = ledger.decode(raw)
    ledger.require(saved["state"] == "rehearsed" and saved["lease_sha256"] == lease_sha256, "unconfirmed rehearsal")
    status = watch.verify(out/"collection", run, scope, profile, bindings, parallel=parallel, trusted=trusted,
                          status_sha256=saved["status_sha256"])
    expected = completed(out, plan, status, saved["owner_sha256"], lease_sha256)
    ledger.require(raw == ledger.encode(expected) == ledger.read_file(out, "owner.json"), "changed owner evidence")
    return expected


@contextmanager
def supervise(out, plan, trusted, origins=None, lease_sha256=None):
    controller = Controller(out/"workers", plan, trusted, origins, lease_sha256)
    out.mkdir(mode=0o700)
    receipt = dict(state="invalid", schedule_sha256=trusted, lease_sha256=lease_sha256,
                   owner_sha256=controller.owner, jobs=controller.jobs, release=False, behavioral_passes=0)
    with ExitStack() as stack:
        for sig in (signal.SIGTERM, signal.SIGINT):
            stack.callback(signal.signal, sig, signal.signal(sig, controller.cancel))
        try:
            controller.root.mkdir(mode=0o700)
            entry = controller.root.lstat()
            controller.storage = entry.st_dev, entry.st_ino
            yield controller, receipt
        except KeyboardInterrupt:
            receipt["state"] = "interrupted"
            raise
        except TimeoutError:
            receipt["state"] = "timeout"
            raise
        finally:
            controller.stop()
            watch.publish(out, "owner.json", receipt)


def exercise(out, run, scope, profile, bindings, *, parallel, trusted, origins=None, lease_sha256=None):
    spool = out/"collection"
    plan = rehearsal_plan(out, run, scope, profile, bindings, parallel, trusted)
    with supervise(out, plan, trusted, origins, lease_sha256) as (controller, receipt):
        status = watch.collect(spool, run, scope, profile, bindings, parallel=parallel,
                               trusted=trusted, controller=controller)
        ledger.require(not controller.active and controller.digests == status["deliveries"]
                       and controller.jobs.keys() == controller.digests.keys(), "incomplete local ownership")
        checked = watch.verify(spool, run, scope, profile, bindings, parallel=parallel, trusted=trusted,
                               status_sha256=shards.digest(status))
        expected = completed(out, plan, checked, controller.owner, lease_sha256)
        ledger.require(ledger.encode(controller.jobs) == ledger.encode(expected["jobs"]), "changed worker handoff")
        controller.guard()
        receipt.update(expected)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("run", "scope", "profile", "bindings"):
        parser.add_argument("--"+name, type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--budget-only", action="store_true", help="check the pinned schedule without starting workers")
    mode.add_argument("--wave-demand", action="store_true", help="include per-wave demand in the offline estimate")
    mode.add_argument("--slot-batches", action="store_true", help="plan consecutive whole waves under the slot limit")
    parser.add_argument("--parallel", type=int, required=True)
    parser.add_argument("--schedule-sha256", required=True)
    parser.add_argument("--verify-owner", metavar="SHA256", help="reopen --out with the saved owner receipt")
    args = parser.parse_args(argv)
    if args.verify_owner is not None and args.out is None:
        parser.error("--verify-owner requires --out")
    try:
        if args.out is not None:
            ledger.require(not args.out.resolve().is_relative_to(args.scope.resolve()), "private output required")
        profile = ingest.read(args.profile)
        scope = ledger.check_inventory(args.scope, profile)
        inputs = ingest.read(args.run), scope, profile, ingest.read(args.bindings)
        if args.out is None:
            plan = watch.full_plan(*inputs, args.parallel, args.schedule_sha256)
            estimate = batch_budget(plan) if args.slot_batches else budget(plan)
            if args.wave_demand:
                estimate.update(wave_demand(plan))
            print(ledger.encode(dict(estimate, schedule_sha256=args.schedule_sha256, scope_approved=scope["approved"],
                                     executed=False, paired=False, release=False, behavioral_passes=0)).decode().strip())
            return 1 if estimate["excess"] else 0
        if args.verify_owner is None:
            result = exercise(args.out, *inputs, parallel=args.parallel, trusted=args.schedule_sha256)
        else:
            result = verify(args.out, *inputs, parallel=args.parallel, trusted=args.schedule_sha256,
                            owner_receipt=args.verify_owner)
    except KeyboardInterrupt:
        print("Offline rehearsal interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError,
            subprocess.SubprocessError, fixtures.FixtureError):
        print("Offline rehearsal blocked.", file=sys.stderr)
        return 2
    print(ledger.encode(dict(state=result["state"], workers=len(result["jobs"]), blocked=result["blocked"],
                             verified=args.verify_owner is not None,
                             owner_receipt=shards.digest(result), status_sha256=result["status_sha256"],
                             ledger_sha256=result["ledger_sha256"], paired=False,
                             release=False, behavioral_passes=0)).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
