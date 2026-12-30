"""R02 real child, lease, spool and cancellation controls. No endpoints are contacted."""
from dataclasses import replace
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import fixtures
import ledger
import publication
import shard_owned as owned
import shard_watch as watch
import shards
import test_shards


HERE = Path(__file__).resolve()
START = owned.launch


def suspend(root, request, output):
    if request["job"]["case_id"] != "git":
        return START(root, request, output)
    with output.open("xb") as target:
        return subprocess.Popen([sys.executable, "-B", str(HERE), "stall"], env={}, cwd=root,
                                stdin=subprocess.DEVNULL, stdout=target, stderr=subprocess.DEVNULL,
                                start_new_session=True)


def filename(case):
    return publication.alias(case)+".json"


class Owned(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home/"evidence"
        self.scope = self.home/"inventory"
        self.scope.mkdir()
        self.inputs, _, _ = test_shards.fixture()
        _, _, profile, bindings = self.inputs
        bindings.pop(profile.pop()["case_id"])
        self.freeze()
        self.spool = self.out/"collection"
        self.resources = {}
        self.origins = (self.origin("left", 20105), self.origin("right", 20106))

    def freeze(self):
        run, scope, profile, bindings = self.inputs
        inventory = ledger.encode(dict(kind="fixture", id=1, exclusion=None, scenario_ids=list(bindings),
                                       required_legs=["A", "B"]))
        scope.update(counts={"fixture": 1}, plan_sha256=ledger.digest(inventory))
        run.update(scope_sha256=shards.digest(scope), profile_sha256=shards.digest(profile),
                   plan_sha256=scope["plan_sha256"])
        (self.scope/"inventory.jsonl").write_bytes(inventory)
        (self.scope/"scope.lock.json").write_bytes(ledger.encode(scope))
        self.pin = shards.digest(shards.schedule(*self.inputs))

    def origin(self, key, port):
        lease = fixtures.Lease(f"http://127.0.0.1:{port}", 1, key, key+"-db", key+"-store")
        self.resources[key] = lease
        return fixtures.Origin(lease, lambda: replace(self.resources[key]), "private-canary-"+key)

    def cli(self):
        args = ["--scope", str(self.scope), "--out", str(self.out), "--parallel", "3", "--schedule-sha256", self.pin]
        for name, value in zip(("run", "profile", "bindings"), (self.inputs[0], *self.inputs[2:]), strict=True):
            path = self.home/name
            path.write_bytes(ledger.encode(value))
            args.extend(["--"+name, str(path)])
        return args

    def execute(self, **kw):
        return owned.exercise(self.out, *self.inputs, parallel=3, trusted=self.pin, **kw)

    def owner(self):
        return ledger.decode(ledger.read_file(self.out, "owner.json"))

    def verify(self, receipt, **kw):
        with patch.object(owned, "launch", side_effect=AssertionError):
            return owned.verify(self.out, *self.inputs, parallel=3, trusted=self.pin,
                                owner_receipt=shards.digest(receipt), **kw)

    def test_exact_frozen_slots_retained_as_blocked_after_process_exit(self):
        expected = owned.lease_digest(self.pin, self.origins)
        result = self.execute(origins=self.origins, lease_sha256=expected)
        self.assertEqual(self.owner(), result)
        self.assertEqual(result["lease_sha256"], expected)
        self.assertEqual(self.verify(result, lease_sha256=expected), result)
        for wrong in (None, "a"*64):
            with self.assertRaises(ValueError):
                self.verify(result, lease_sha256=wrong)
        self.assertEqual(result["blocked"], 64)
        self.assertIs(result["release"], False)
        self.assertEqual([result["jobs"][filename(k)]["wave"] for k in ("prepare", "git", "rest", "readback")],
                         [1, 2, 2, 3])
        self.assertEqual([j["exit"] for j in result["jobs"].values()], [0]*4)
        status = watch.verify(self.spool, *self.inputs, parallel=3, trusted=self.pin,
                              status_sha256=result["status_sha256"])
        self.assertEqual(status["receipt"], result["ledger_sha256"])
        events = ledger.verify(self.spool/"ledger", status["receipt"])[3]
        self.assertEqual({e["attempt"] for e, _ in events}, {1, 2})
        self.assertEqual({e["state"] for e, _ in events}, {"blocked"})
        self.assertEqual({r["owner_sha256"] for _, r in events}, {result["owner_sha256"]})
        for path in self.out.rglob("*"):
            if path.is_file():
                for canary in (b"127.0.0.1", b"private-canary", b"left-db", b"right-store"):
                    self.assertNotIn(canary, path.read_bytes())

    def test_no_lease_downgrade_or_reordered_origins(self):
        pin = owned.lease_digest(self.pin, self.origins)
        with patch.object(owned, "launch") as start:
            for pair, key in ((None, pin), (self.origins, None), (self.origins[::-1], pin),
                              (self.origins, owned.lease_digest("a"*64, self.origins))):
                with self.assertRaises(ValueError):
                    self.execute(origins=pair, lease_sha256=key)
            start.assert_not_called()
        self.assertIs(self.out.exists(), False)

    def test_no_shared_storage_or_boolean_identity(self):
        left, right = self.origins
        for changes in (dict(database=left.lease.database), dict(repositories=left.lease.repositories),
                        dict(admin_id=True), dict(base="https://invalid.example")):
            with self.subTest(changes=changes), self.assertRaises(fixtures.FixtureError):
                owned.lease_digest(self.pin, (left, replace(right, lease=replace(right.lease, **changes))))

    def test_ownership_change_between_launch_and_delivery_reaps_child(self):
        launched = []

        def change(*args):
            child = START(*args)
            launched.append(child)
            self.resources["right"] = replace(self.resources["right"], database="other")
            return child

        with patch.object(owned, "launch", side_effect=change), self.assertRaises(ValueError):
            self.execute(origins=self.origins, lease_sha256=owned.lease_digest(self.pin, self.origins))
        child, = launched
        self.assertIsNotNone(child.returncode)
        self.assertEqual(self.owner()["jobs"][filename("prepare")]["exit"], child.returncode)
        self.assertEqual(list((self.spool/"incoming").iterdir()), [])
        self.assertIs((self.spool/"wave-2.json").exists(), False)

    def test_lease_change_during_seal_blocks_publication(self):
        confirm = watch.confirm_ledger

        def changed(*args):
            confirm(*args)
            self.resources["left"] = replace(self.resources["left"], admin_id=True)

        with patch.object(watch, "confirm_ledger", side_effect=changed), self.assertRaises(ValueError):
            self.execute(origins=self.origins, lease_sha256=owned.lease_digest(self.pin, self.origins))
        self.assertEqual(self.owner()["state"], "invalid")
        self.assertIs((self.spool/"ledger").exists(), False)

    def test_capacity_stale_pin_and_oversized_schedules_never_spawn(self):
        args, plan, _ = test_shards.fixture()
        with patch.object(owned, "launch") as start:
            with self.assertRaises(ValueError):
                owned.exercise(self.out, *args, parallel=3, trusted=shards.digest(plan))
            self.inputs[3]["prepare"]["attempts"] = 1000000
            with self.assertRaises(ValueError):
                self.execute()
            self.pin = shards.digest(shards.schedule(*self.inputs))
            with self.assertRaises(ValueError):
                self.execute()
            start.assert_not_called()

    def inspect_budget(self, mode="--budget-only"):
        args = self.cli()
        pos = args.index("--out")
        args[pos:pos + 2] = [mode]
        result = subprocess.run([sys.executable, "-B", str(Path(owned.__file__).resolve()), *args],
                                cwd=self.home, env={}, capture_output=True, timeout=30)
        self.assertFalse(self.out.exists())
        self.assertNotIn(str(self.home).encode(), result.stdout + result.stderr)
        self.assertNotIn(b"prepare", result.stdout + result.stderr)
        return result

    def test_budget_does_not_issue_a_receipt_or_start_work(self):
        result = self.inspect_budget()
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(result.stdout, self.inspect_budget().stdout)
        budget = ledger.decode(result.stdout)
        self.assertEqual(budget["required"], dict(jobs=4, slots=64, per_job=16, deadline_s=180))
        self.assertEqual(budget["excess"], {})
        self.assertEqual((budget["waves"], budget["peak_slots"], budget["peak_workers"]), (3, 32, 2))
        self.assertEqual(budget["schedule_sha256"], self.pin)
        self.assertEqual(budget["behavioral_passes"], 0)
        for field in ("executed", "paired", "release"):
            self.assertIs(budget[field], False)
        self.assertNotIn("owner_receipt", budget)
        self.assertNotIn("ledger_sha256", budget)
        self.assertEqual(self.execute()["blocked"], budget["required"]["slots"])

    def test_budget_limits_report_all_overruns_without_truncating_attempts(self):
        self.inputs[3]["prepare"].update(attempts=1000000, timeout_s=86400)
        self.pin = shards.digest(shards.schedule(*self.inputs))
        result = self.inspect_budget()
        self.assertEqual((result.returncode, result.stderr), (1, b""))
        budget = ledger.decode(result.stdout)
        self.assertEqual(budget["excess"], dict(slots=8000048-100000, per_job=8000000-4096, deadline_s=120))
        self.assertEqual(budget["peak_slots"], 8000000)
        with patch.object(owned, "launch") as start, self.assertRaises(ValueError):
            self.execute()
        start.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_budget_rejects_stale_pins_and_capacity(self):
        self.inputs[3]["prepare"]["timeout_s"] += 1
        for mode in ("--budget-only", "--wave-demand", "--slot-batches"):
            result = self.inspect_budget(mode)
            self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.inputs[2][0]["driver"] = "capacity"
        self.inputs[0]["profile_sha256"] = shards.digest(self.inputs[2])
        self.pin = shards.digest(shards.schedule(*self.inputs))
        for mode in ("--budget-only", "--wave-demand", "--slot-batches"):
            result = self.inspect_budget(mode)
            self.assertEqual((result.returncode, result.stdout), (2, b""))

    def large_schedule(self):
        """Eight slots per attempt, with a dependency across the 100,000-slot boundary."""
        _, _, profile, bindings = self.inputs
        template = bindings["prepare"]
        bindings.clear()
        profile[:] = [dict(profile[0], case_id=f"job-{i:02}") for i in range(35)]
        for i, case in enumerate(profile):
            needs = [] if i == 0 else ["job-00" if i <= 24 else "job-24"]
            attempts = {24: 212, 34: 418}.get(i, 512)
            bindings[case["case_id"]] = dict(template, needs=needs, attempts=attempts)
        self.freeze()

    def test_slot_batches_cover_the_original_schedule_once_without_authorizing_work(self):
        self.large_schedule()
        result = self.inspect_budget("--slot-batches")
        self.assertEqual((result.returncode, result.stderr), (1, b""))
        self.assertEqual(result.stdout, self.inspect_budget("--slot-batches").stdout)
        self.assertNotIn(b"job-00", result.stdout)
        self.assertNotIn(self.inputs[0]["run_id"].encode(), result.stdout)
        report = ledger.decode(result.stdout)
        batches = report.pop("slot_batches")
        pin = report.pop("slot_batches_sha256")
        self.assertEqual(report, ledger.decode(self.inspect_budget().stdout))
        self.assertEqual(report["excess"], {"slots": 40208})
        self.assertEqual(pin, shards.digest(dict(schedule_sha256=self.pin, slot_batches=batches)))
        self.assertEqual([(b["first_wave"], b["last_wave"], b["jobs"], b["slots"]) for b in batches],
                         [(1, 9, 25, 100000), (10, 13, 10, 40208)])
        rows = ledger.decode(self.inspect_budget("--wave-demand").stdout)["wave_demand"]
        for batch in batches:
            waves = rows[batch["first_wave"]-1:batch["last_wave"]]
            for field in ("slots", "leg_attempts", "deadline_s", "worker_seconds", "worker_bytes"):
                self.assertEqual(batch[field], sum(w[field] for w in waves))
        with patch.object(owned, "launch", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "exceeds local budget"):
                self.execute()
            self.pin = pin
            with self.assertRaisesRegex(ValueError, "changed schedule"):
                self.execute()
        self.assertFalse(self.out.exists())

    def test_slot_batches_move_a_whole_wave_when_one_retry_exceeds_the_cap(self):
        self.large_schedule()
        self.inputs[3]["job-24"]["attempts"] += 1
        self.freeze()
        report = ledger.decode(self.inspect_budget("--slot-batches").stdout)
        self.assertEqual(report["excess"], {"slots": 40216})
        self.assertEqual([(b["first_wave"], b["last_wave"], b["slots"]) for b in report["slot_batches"]],
                         [(1, 8, 90112), (9, 13, 50104)])

    def test_slot_batches_cannot_waive_the_per_job_or_total_deadline_limits(self):
        self.large_schedule()
        for field, change in (("deadline_s", dict(timeout_s=86400)), ("per_job", dict(attempts=513))):
            with self.subTest(field=field), patch.dict(self.inputs[3]["job-00"], change):
                self.freeze()
                result = self.inspect_budget("--slot-batches")
                self.assertEqual(result.returncode, 1)
                report = ledger.decode(result.stdout)
                self.assertEqual(report["excess"].keys(), {field, "slots"})
                self.assertLess(report["peak_slots"], report["limits"]["slots"])
                self.assertEqual(report["slot_batches"], [])
                self.assertIsNone(report["slot_batches_sha256"])

    def test_slot_batches_reject_a_single_wave_above_the_cap(self):
        self.large_schedule()
        for binding in self.inputs[3].values():
            binding["needs"] = []
        plan = shards.schedule(*self.inputs, parallel=64)
        report = owned.batch_budget(plan)
        self.assertEqual(report["peak_slots"], 140208)
        self.assertEqual(report["excess"], {"slots": 40208})
        self.assertEqual(report["slot_batches"], [])
        self.assertIsNone(report["slot_batches_sha256"])

    def test_slot_batches_pin_the_environment_even_if_totals_match(self):
        initial = self.inspect_budget("--slot-batches")
        self.assertEqual(initial.returncode, 0)
        first = ledger.decode(initial.stdout)
        self.assertEqual(len(first["slot_batches"]), 1)
        self.inputs[0]["machine_sha256"] = "9"*64
        self.freeze()
        second = ledger.decode(self.inspect_budget("--slot-batches").stdout)
        self.assertEqual(first["slot_batches"], second["slot_batches"])
        self.assertNotEqual(first["slot_batches_sha256"], second["slot_batches_sha256"])

    def test_wave_demand_matches_worker_files_and_independent_deadlines(self):
        self.inputs[3]["git"].update(attempts=10, timeout_s=5)
        self.inputs[3]["rest"].update(attempts=1, timeout_s=25)
        self.pin = shards.digest(shards.schedule(*self.inputs))
        result = self.inspect_budget("--wave-demand")
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(result.stdout, self.inspect_budget("--wave-demand").stdout)
        report = ledger.decode(result.stdout)
        budget = ledger.decode(self.inspect_budget().stdout)
        self.assertNotIn("wave_demand", budget)
        self.assertEqual({key: report[key] for key in budget}, budget)
        self.assertNotIn(self.inputs[0]["run_id"].encode(), result.stdout)
        rows = report["wave_demand"]
        self.assertEqual([row["wave"] for row in rows], [1, 2, 3])
        self.assertEqual([row["workers"] for row in rows], [1, 2, 1])
        self.assertEqual([row["leg_attempts"] for row in rows], [4, 22, 4])
        self.assertEqual([row["slots"] for row in rows], [16, 88, 16])
        self.assertEqual([row["deadline_s"] for row in rows], [60, 25, 60])
        self.assertEqual([row["worker_seconds"] for row in rows], [60, 30, 60])
        self.assertEqual(report["required"]["deadline_s"], 145)
        self.assertEqual((report["leg_attempts"], report["peak_leg_attempts"], report["worker_seconds"]), (30, 22, 150))
        receipt = self.execute()
        sizes = [0] * 3
        for name, job in receipt["jobs"].items():
            sizes[job["wave"] - 1] += (self.out/"workers"/name).stat().st_size
        self.assertEqual([row["worker_bytes"] for row in rows], sizes)
        self.assertEqual((report["worker_bytes"], report["peak_wave_bytes"]), (sum(sizes), max(sizes)))

    def test_worker_bytes_include_decimal_attempt_widths_and_variable_labels(self):
        job = shards.schedule(*self.inputs)["waves"][0][0]
        job.update(legs=list(ledger.LEGS), steps=["x", "r"*128], driver="browser")
        request = dict(job=job, run_id="run.test-1", run_sha256="a"*64, schedule_sha256="b"*64, owner_sha256="c"*64)
        for attempts in (1, 9, 10, 11, 99, 100, 101):
            with self.subTest(attempts=attempts):
                job["attempts"] = attempts
                actual = ledger.encode(owned.shard_blocked.blocked(request))
                self.assertEqual(owned.worker_bytes(request["run_id"], job), len(actual))

    def test_parallelism_only_moves_work_between_waves(self):
        serial = owned.wave_demand(shards.schedule(*self.inputs, parallel=1))
        parallel = owned.wave_demand(shards.schedule(*self.inputs, parallel=2))
        for key in ("leg_attempts", "worker_seconds", "worker_bytes"):
            self.assertEqual(serial[key], parallel[key])
        self.assertEqual([len(report["wave_demand"]) for report in (serial, parallel)], [4, 3])
        self.assertEqual((serial["peak_leg_attempts"], parallel["peak_leg_attempts"]), (4, 8))
        self.assertLess(serial["peak_wave_bytes"], parallel["peak_wave_bytes"])

    def test_large_wave_does_not_expand_attempts_or_bypass_caps(self):
        attempts = 10**12
        self.inputs[3]["prepare"]["attempts"] = attempts
        plan = shards.schedule(*self.inputs)
        self.pin = shards.digest(plan)
        blocked = owned.shard_blocked.blocked

        def bounded(request):
            self.assertEqual(owned.size(request["job"]), 2)
            return blocked(request)

        with patch.object(owned.shard_blocked, "blocked", side_effect=bounded):
            estimate = owned.wave_demand(plan)
        self.assertEqual(estimate["leg_attempts"], attempts*2 + 12)
        self.assertEqual(estimate["peak_leg_attempts"], attempts*2)
        self.assertEqual(estimate["worker_seconds"], 240)
        result = self.inspect_budget("--wave-demand")
        self.assertEqual((result.returncode, result.stderr), (1, b""))
        report = ledger.decode(result.stdout)
        self.assertEqual(report["excess"], dict(slots=attempts*8+48-100000, per_job=attempts*8-4096))
        self.assertEqual(report["wave_demand"], estimate["wave_demand"])
        self.assertEqual(report["behavioral_passes"], 0)
        for field in ("executed", "paired", "release"):
            self.assertIs(report[field], False)

    def test_budget_is_inclusive_at_each_local_limit(self):
        plan = shards.schedule(*self.inputs)
        job = plan["waves"][0][0] | dict(steps=["read"], legs=["A"], attempts=1)
        wave = [job] * 4096
        plan.update(waves=[wave], deadline_s=86400)
        self.assertEqual(owned.budget(plan)["excess"], {})
        plan["waves"].append([job])
        self.assertEqual(owned.budget(plan)["excess"], {"jobs": 1})
        self.assertEqual(owned.batch_budget(plan)["slot_batches"], [])
        large = job | dict(attempts=2048)
        plan["waves"] = [[large] * 24, [job | dict(attempts=848)]]
        self.assertEqual(owned.budget(plan)["required"]["slots"], 100000)
        self.assertEqual(owned.budget(plan)["excess"], {})
        plan["waves"][-1].append(job)
        self.assertEqual(owned.budget(plan)["excess"], {"slots": 2})

    def test_synthetic_command_and_changed_ticket_block_launch(self):
        self.inputs[3]["prepare"]["command"] = ["unexpected"]

        def corrupt(base, name, record):
            payload = dict(record, jobs=[]) if name.startswith("wave-") else record
            publish(base, name, payload)

        publish = watch.publish
        with patch.object(owned, "launch") as launch:
            with self.assertRaises(ValueError):
                self.execute()
            del self.inputs[3]["prepare"]["command"]
            with patch.object(watch, "publish", side_effect=corrupt), self.assertRaises(ValueError):
                self.execute()
            launch.assert_not_called()
        self.assertEqual(self.owner()["jobs"], {})

    def test_nonzero_exit_cannot_deliver_a_completed_file(self):
        def failed(root, request, output):
            worker = START(root, request, output)
            self.assertEqual(worker.wait(timeout=10), 0)
            return subprocess.Popen([sys.executable, "-B", str(HERE), "abort"], cwd=root, env={},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        with patch.object(owned, "launch", side_effect=failed), self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(self.owner()["jobs"][filename("prepare")]["exit"], 7)
        self.assertEqual(list((self.spool/"incoming").iterdir()), [])

    def test_replaced_storage_after_a_wave_prevents_next_launch(self):
        storage = self.home/"storage"
        storage.mkdir()
        original = self.origins[1]

        def current():
            return replace(original.lease, repositories=str(storage.stat().st_ino))

        origins = (self.origins[0], fixtures.Origin(current(), current, original.admin))
        barrier = watch.barrier

        def replace_storage(*args):
            barrier(*args)
            storage.rename(self.home/"old")
            storage.mkdir()

        with patch.object(watch, "barrier", side_effect=replace_storage), self.assertRaises(ValueError):
            self.execute(origins=origins, lease_sha256=owned.lease_digest(self.pin, origins))
        self.assertEqual(list(self.owner()["jobs"]), [filename("prepare")])
        self.assertIs((self.spool/"wave-2.json").exists(), False)

    def test_cli_writes_an_offline_receipt_without_service_identity(self):
        args = [sys.executable, "-B", str(Path(owned.__file__).resolve()), *self.cli()]
        result = subprocess.run(args, cwd=self.home, env={}, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        data = ledger.decode(result.stdout)
        self.assertEqual(data["owner_receipt"], shards.digest(self.owner()))
        self.assertEqual((data["workers"], data["blocked"], data["behavioral_passes"]), (4, 64, 0))
        self.assertIsNone(self.owner()["lease_sha256"])
        self.assertIs(data["paired"], False)
        self.assertIs(data["verified"], False)
        self.assertNotIn(str(self.home).encode(), result.stdout)
        self.assertNotIn(b"prepare", result.stdout)
        check = subprocess.run([*args, "--verify-owner", data["owner_receipt"]], cwd=self.home, env={},
                               capture_output=True, timeout=30)
        self.assertEqual((check.returncode, check.stderr), (0, b""))
        self.assertEqual(ledger.decode(check.stdout), dict(data, verified=True))

    def test_lost_worker_after_acceptance_cannot_earn_an_owner_receipt(self):
        class Removed(owned.Controller):
            def accept(self, name, digest):
                super().accept(name, digest)
                if name == filename("prepare"):
                    (self.root / name).unlink()

        with patch.object(owned, "Controller", Removed), self.assertRaises((OSError, ValueError)):
            self.execute()
        self.assertEqual(self.owner()["state"], "invalid")
        self.assertEqual(ledger.decode(ledger.read_file(self.spool, "status.json"))["state"], "collected")
        self.assertTrue((self.spool/"incoming"/filename("prepare")).is_file())

    def test_copying_one_or_both_worker_links_does_not_preserve_the_handoff(self):
        receipt = self.execute()
        name = filename("git")
        original = self.out/"workers"/name
        incoming = self.spool/"incoming"/name
        data = original.read_bytes()
        original.unlink()
        original.write_bytes(data)
        with self.assertRaises(ValueError):
            self.verify(receipt)
        incoming.unlink()
        incoming.hardlink_to(original)
        status = watch.verify(self.spool, *self.inputs, parallel=3, trusted=self.pin,
                              status_sha256=receipt["status_sha256"])
        self.assertEqual(status["state"], "collected")
        with self.assertRaises(ValueError):
            self.verify(receipt)

    def test_extra_or_indirect_worker_files_are_rejected(self):
        receipt = self.execute()
        root = self.out/"workers"
        extra = root/"unclaimed"
        extra.touch()
        with self.assertRaises(ValueError):
            self.verify(receipt)
        extra.unlink()
        detached = root.rename(self.home/"detached")
        root.symlink_to(detached)
        with self.assertRaises(ValueError):
            self.verify(receipt)

    def test_rehashed_owner_still_needs_exact_slots_exit_and_blocked_payloads(self):
        receipt = self.execute()
        name = filename("prepare")
        for fields in (dict(exit=False), dict(forced=0), dict(wave=True), dict(slots=15)):
            jobs = dict(receipt["jobs"])
            jobs[name] = dict(jobs[name], **fields)
            altered = dict(receipt, jobs=jobs)
            (self.out/"owner.json").write_bytes(ledger.encode(altered))
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.verify(altered)
        for fields in (dict(ledger_sha256="e"*64), dict(owner_sha256="d"*64),
                       dict(blocked=63), dict(release=0), dict(state="interrupted")):
            altered = dict(receipt, **fields)
            (self.out/"owner.json").write_bytes(ledger.encode(altered))
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.verify(altered)

    def test_old_success_cannot_verify_a_second_rehearsal_on_the_same_schedule(self):
        earlier = self.execute()
        self.out = self.home/"another"
        current = self.execute()
        self.assertEqual(self.verify(current), current)
        with self.assertRaises(ValueError):
            self.verify(earlier)
        (self.out/"owner.json").write_bytes(ledger.encode(earlier))
        with self.assertRaises(ValueError):
            self.verify(earlier)

    def test_previous_success_cannot_supply_a_new_attempt(self):
        first = self.execute()
        old = self.out/"workers"/filename("prepare")
        self.out = self.home/"other"

        def stale(root, request, output):
            child = START(root, request, output)
            self.assertEqual(child.wait(timeout=10), 0)
            output.write_bytes(old.read_bytes())
            return child

        with patch.object(owned, "launch", side_effect=stale), self.assertRaises(ValueError):
            self.execute()
        self.assertNotEqual(first["owner_sha256"], self.owner()["owner_sha256"])
        self.assertIs((self.out/"collection/ledger").exists(), False)

    def test_child_cannot_create_an_observed_pass(self):
        def altered(root, request, output):
            child = START(root, request, output)
            self.assertEqual(child.wait(timeout=10), 0)
            record = ledger.decode(output.read_bytes())
            record["batch"]["records"][0]["event"]["state"] = "observed"
            output.write_bytes(ledger.encode(record))
            return child

        with patch.object(owned, "launch", side_effect=altered), self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(list((self.spool/"incoming").iterdir()), [])

    def test_partial_child_is_killed_after_timeout_without_replaying_its_sibling(self):
        self.inputs[3]["git"]["timeout_s"] = 2
        self.pin = shards.digest(shards.schedule(*self.inputs))
        with patch.object(owned, "launch", side_effect=suspend), self.assertRaises(TimeoutError):
            self.execute()
        self.check_stopped("timeout")

    def check_stopped(self, reason):
        result = self.owner()
        self.assertEqual(result["state"], reason)
        self.assertNotIn("ledger_sha256", result)
        self.assertEqual(result["jobs"][filename("git")]["exit"], -signal.SIGKILL)
        self.assertIs(result["jobs"][filename("git")]["forced"], True)
        self.assertEqual(set(result["jobs"]), {filename(k) for k in ("prepare", "git", "rest")})
        self.assertEqual(ledger.read_file(self.out/"workers", filename("git")), b'{"partial":')
        status = ledger.decode(ledger.read_file(self.spool, "status.json"))
        self.assertEqual(status["state"], reason)
        self.assertEqual(set(status["deliveries"]), {filename("prepare"), filename("rest")})
        self.assertEqual(len(status["unaccepted"]), 2)
        self.assertIs((self.spool/"wave-3.json").exists(), False)
        self.assertIs((self.spool/"ledger").exists(), False)

    def test_real_interrupt_during_partial_write_preserves_previous_work(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig):
                self.out = self.home/sig.name
                self.spool = self.out/"collection"
                command = [sys.executable, "-B", str(HERE), "supervise", *self.cli()]
                with subprocess.Popen(command, cwd=self.home, env={}, start_new_session=True,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    deadline = time.monotonic()+15
                    partial = self.out/"workers"/filename("git")
                    while proc.poll() is None and time.monotonic() < deadline:
                        if partial.exists() and partial.stat().st_size and (self.out/"accepted").exists():
                            proc.send_signal(sig)
                            break
                        time.sleep(.025)
                    stdout, stderr = proc.communicate(timeout=10)
                self.assertEqual((proc.returncode, stdout, stderr), (130, b"", b"Offline rehearsal interrupted.\n"))
                self.check_stopped("interrupted")


if __name__ == "__main__":
    if sys.argv[1:2] == ["abort"]:
        raise SystemExit(7)
    if sys.argv[1:2] == ["stall"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sys.stdout.write('{"partial":')
        sys.stdout.flush()
        time.sleep(20)
        raise SystemExit(4)
    if sys.argv[1:2] == ["supervise"]:
        class ObservedController(owned.Controller):
            def poll(self, *args):
                # The collector accepted the sibling between linking it and this next poll.
                if filename("rest") in self.digests:
                    (self.root.parent/"accepted").touch()
                super().poll(*args)

        with (patch.object(owned, "launch", side_effect=suspend),
              patch.object(owned, "Controller", ObservedController)):
            raise SystemExit(owned.main(sys.argv[2:]))
    unittest.main()
