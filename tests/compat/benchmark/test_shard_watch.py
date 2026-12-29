"""Bounded private handoff from a frozen schedule to real shard files."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import publication
import shard_watch as watch
import shards
import test_shards


class DeliveryWatch(unittest.TestCase):
    def setUp(self):
        self.args, _, original = test_shards.fixture()
        self.assertEqual(self.args[2].pop()["case_id"], "perf")
        self.args[3].pop("perf")
        self.args[0]["profile_sha256"] = shards.digest(self.args[2])
        self.plan = shards.schedule(*self.args)
        self.trusted = shards.digest(self.plan)
        self.batches = {}
        for item in original:
            key = item["case_id"]
            if key != "perf":
                item["batch"]["run_sha256"] = self.plan["run_sha256"]
                self.batches[key] = shards.envelope(self.plan, key, item["batch"])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "capture"
        self.clock = 0
        self.enterContext(patch.object(watch, "now", side_effect=lambda: self.clock))

    def path(self, key):
        return self.out / "incoming" / (publication.alias(key) + ".json")

    def submit(self, key):
        self.path(key).write_bytes(ledger.encode(self.batches[key]))

    def healthy(self, poll):
        self.clock += 100_000_000
        tickets = sorted(self.out.glob("wave-*.json"))
        order = ledger.decode(tickets[-1].read_bytes())
        self.assertEqual(order["schedule_sha256"], self.trusted)
        self.assertEqual(order["jobs"], self.plan["waves"][len(tickets)-1])
        for job in reversed(order["jobs"]):
            self.submit(job["case_id"])

    def run_watch(self, worker=None):
        with patch.object(watch.time, "sleep", side_effect=worker or self.healthy):
            return watch.collect(self.out, *self.args, parallel=3, trusted=self.trusted)

    def status(self):
        return ledger.decode((self.out / "status.json").read_bytes())

    def test_three_waves_and_receipt(self):
        result = self.run_watch()
        self.assertEqual(result, self.status())
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["state"], "collected")
        self.assertEqual(len(result["deliveries"]), 4)
        run, _, _, rows = ledger.verify(self.out / "ledger", result["receipt"])
        self.assertEqual(run, self.args[0])
        self.assertEqual(len(rows), 64)
        with self.assertRaises(FileExistsError):
            self.run_watch()
        self.assertEqual(self.status(), result)

    def test_focused_or_changed_pin_cannot_open_spool(self):
        self.trusted = shards.digest(shards.schedule(*self.args, selectors=["git"]))
        with self.assertRaises(ValueError):
            self.run_watch()
        self.assertFalse(self.out.exists())

    def test_no_capacity_dispatch(self):
        args, plan, _ = test_shards.fixture()
        with self.assertRaisesRegex(ValueError, "capacity"):
            watch.collect(self.out, *args, parallel=3, trusted=shards.digest(plan))
        self.assertFalse(self.out.exists())

    def test_early_or_unexpected_delivery(self):
        with self.assertRaises(ValueError):
            self.run_watch(lambda _: self.submit("readback"))
        self.assertEqual(self.status()["state"], "invalid")
        self.assertFalse((self.out / "wave-2.json").exists())

    def test_changed_delivery_cannot_be_sealed(self):
        def worker(poll):
            self.healthy(poll)
            if self.path("rest").exists():
                path = self.path("prepare")
                path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.run_watch(worker)
        self.assertFalse((self.out / "ledger/receipt.json").exists())

    def test_missing_record_stops_before_dependent_wave(self):
        self.batches["rest"]["batch"]["records"].pop()
        with self.assertRaises(ValueError):
            self.run_watch()
        self.assertFalse((self.out / "wave-3.json").exists())
        self.assertTrue(self.path("rest").is_file())

    def test_timeout_partial_delivery_and_no_retry(self):
        def worker(poll):
            if not self.path("prepare").exists():
                self.submit("prepare")
            elif not self.path("rest").exists():
                self.submit("rest")
            else:
                self.clock += 60_000_000_000
        with self.assertRaises(TimeoutError):
            self.run_watch(worker)
        result = self.status()
        self.assertEqual(result["state"], "timeout")
        self.assertEqual(result["pending"], [publication.alias("git")])
        self.assertEqual(len(result["deliveries"]), 2)
        self.assertFalse((self.out / "wave-3.json").exists())

    def test_shorter_job_cannot_borrow_its_neighbors_budget(self):
        self.args[3]["git"]["timeout_s"] = 1
        self.plan = shards.schedule(*self.args)
        self.trusted = shards.digest(self.plan)
        for item in self.batches.values():
            item["schedule_sha256"] = self.trusted

        def delayed(poll):
            if self.path("prepare").exists():
                self.clock += 1_000_000_000
            self.healthy(poll)

        with self.assertRaises(TimeoutError):
            self.run_watch(delayed)
        self.assertEqual(self.status()["wave"], 2)
        self.assertNotIn(self.path("git").name, self.status()["deliveries"])

    def test_reject_previous_schedule_even_for_correct_run(self):
        self.batches["git"]["schedule_sha256"] = "9"*64
        with self.assertRaises(ValueError):
            self.run_watch()
        self.assertEqual(self.status()["wave"], 2)
        self.assertFalse((self.out / "ledger").exists())

    def test_late_delivery_not_accepted(self):
        def late(poll):
            self.clock += 60_000_000_000
            self.submit("prepare")
        with self.assertRaises(TimeoutError):
            self.run_watch(late)
        self.assertEqual(self.status()["deliveries"], {})

    def test_interrupted_keeps_received_envelopes(self):
        def worker(poll):
            if self.path("prepare").exists():
                raise KeyboardInterrupt
            self.submit("prepare")
        with self.assertRaises(KeyboardInterrupt):
            self.run_watch(worker)
        self.assertEqual(self.status()["state"], "interrupted")
        self.assertEqual(len(self.status()["deliveries"]), 1)
        self.assertTrue(self.path("prepare").is_file())
        self.assertFalse((self.out / "ledger").exists())

    def test_no_indirect_delivery(self):
        other = self.root / "other"
        other.write_bytes(ledger.encode(self.batches["prepare"]))
        with self.assertRaises(ValueError):
            self.run_watch(lambda _: self.path("prepare").symlink_to(other))
        self.assertTrue(other.is_file())
