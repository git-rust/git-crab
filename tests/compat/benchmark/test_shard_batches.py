"""Exercise bounded offline batches with the same real child as the single-ledger path."""
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import ledger
import shard_batches as batches
import shard_owned as owned
import shard_watch as watch
import shards
import test_shard_owned as support


class Batches(unittest.TestCase):
    def setUp(self):
        self.tool = support.Owned()
        self.addCleanup(self.tool.doCleanups)
        self.tool.setUp()
        self.out = self.tool.out
        self.inputs = self.tool.inputs
        self.pin = self.tool.pin
        # Lower only the test slot limit so four real jobs span two batches.
        self.enterContext(patch.object(owned, "SLOT_LIMIT", 48))
        self.layout = owned.batch_budget(shards.schedule(*self.inputs))["slot_batches_sha256"]

    def run_batches(self, *, layout=None, receipt=None):
        return batches.rehearse(self.out, *self.inputs, parallel=3, trusted=self.pin,
                                layout=self.layout if layout is None else layout, receipt=receipt)

    def test_reopens_all_waves_without_an_f02_ledger(self):
        with self.assertRaises(ValueError):
            self.tool.execute()
        result = self.run_batches()
        self.assertEqual([row["slots"] for row in result["batches"]], [48, 16])
        self.assertEqual([row["jobs"] for row in result["batches"]], [3, 1])
        self.assertEqual((result["blocked"], len(result["jobs"])), (64, 4))
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse((self.tool.spool / "ledger").exists())
        with patch.object(owned, "launch", side_effect=AssertionError):
            self.assertEqual(self.run_batches(receipt=shards.digest(result)), result)
            with self.assertRaises(ValueError):
                self.tool.verify(result)

    def test_layout_change_never_dispatches(self):
        with patch.object(owned, "launch", side_effect=AssertionError):
            for stale in (None, "b"*64):
                with self.assertRaises(ValueError):
                    batches.rehearse(self.out, *self.inputs, parallel=3, trusted=self.pin, layout=stale)
        self.assertFalse(self.out.exists())

    def test_repinning_environment_also_requires_a_new_layout(self):
        self.inputs[0]["runtime"] = "changed"
        self.pin = shards.digest(shards.schedule(*self.inputs))
        with self.assertRaises(ValueError):
            self.run_batches()
        self.assertFalse(self.out.exists())

    def test_oversize_wave_and_deadline_cannot_be_split(self):
        for attempts, timeout in ((5, 2), (1, 86400)):
            self.inputs[3]["git"].update(attempts=attempts, timeout_s=timeout)
            self.pin = shards.digest(shards.schedule(*self.inputs))
            with self.assertRaises(ValueError):
                self.run_batches()
        self.assertFalse(self.out.exists())

    def test_corrupted_first_batch_stops_before_next_ticket(self):
        receive = watch.receive

        def corrupt(*args, **kw):
            receive(*args, **kw)
            if args[3]["wave"] == 2:
                (self.tool.spool / "incoming" / support.filename("prepare")).write_bytes(b"{}")

        with patch.object(watch, "receive", side_effect=corrupt), self.assertRaises(ValueError):
            self.run_batches()
        self.assertFalse((self.tool.spool / "wave-3.json").exists())
        self.assertEqual(self.tool.owner()["state"], "invalid")

    def test_reject_mutations_across_the_batch_boundary(self):
        pin = shards.digest(self.run_batches())
        with self.assertRaises(ValueError):
            self.run_batches(receipt="a"*64)
        for name in ("wave-1.json", "wave-3.json"):
            path = self.tool.spool / name
            raw = path.read_bytes()
            path.write_bytes(b"{}")
            with self.assertRaises(ValueError):
                self.run_batches(receipt=pin)
            path.write_bytes(raw)
        path = self.tool.spool / "incoming" / support.filename("prepare")
        path.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.run_batches(receipt=pin)

    def test_unexpected_file_cannot_be_hidden_in_a_completed_run(self):
        pin = shards.digest(self.run_batches())
        for folder in (self.out, self.out / "workers", self.tool.spool, self.tool.spool / "incoming"):
            extra = folder / "extra"
            extra.touch()
            with self.assertRaises(ValueError):
                self.run_batches(receipt=pin)
            extra.unlink()

    def test_wrong_handoff_is_rejected_even_with_the_same_contents(self):
        pin = shards.digest(self.run_batches())
        worker = self.out / "workers" / support.filename("readback")
        raw = worker.read_bytes()
        worker.unlink()
        worker.write_bytes(raw)
        with self.assertRaises(ValueError):
            self.run_batches(receipt=pin)

    def test_stale_worker_from_the_same_schedule_is_refused(self):
        first = self.run_batches()
        prior = self.tool.spool / "incoming" / support.filename("rest")
        self.out = self.tool.home / "next"
        second = self.run_batches()
        self.assertNotEqual(first["owner_sha256"], second["owner_sha256"])
        (self.out / "collection" / "incoming" / prior.name).write_bytes(prior.read_bytes())
        with self.assertRaises(ValueError):
            self.run_batches(receipt=shards.digest(second))

    def test_timeout_in_later_batch_does_not_restart_the_clock(self):
        ends = []
        receive = watch.receive

        def check_end(*args, **kw):
            ends.append(args[4])
            if len(ends) == 3:
                raise TimeoutError
            receive(*args, **kw)

        with patch.object(watch, "receive", side_effect=check_end), self.assertRaises(TimeoutError):
            self.run_batches()
        self.assertEqual(len(set(ends)), 1)
        self.assertEqual(self.tool.owner()["state"], "timeout")
        with self.assertRaises(ValueError):
            self.run_batches(receipt=shards.digest(self.tool.owner()))

    def test_interruption_reaps_launched_workers(self):
        children = []

        def cancel(controller, name, job):
            start(controller, name, job)
            children.append(controller.active[name])
            controller.cancel()

        start = owned.Controller.start
        with patch.object(owned.Controller, "start", cancel), self.assertRaises(KeyboardInterrupt):
            self.run_batches()
        self.assertTrue(children)
        self.assertTrue(all(child.returncode is not None for child in children))
        self.assertEqual(self.tool.owner()["state"], "interrupted")

    def test_cli_requires_the_pinned_layout_and_prints_only_totals_and_pins(self):
        with patch.object(owned, "SLOT_LIMIT", 100000):
            layout = owned.batch_budget(shards.schedule(*self.inputs))["slot_batches_sha256"]
        cmd = [sys.executable, "-B", str(Path(batches.__file__).resolve()), *self.tool.cli(), "--batch-sha256"]

        def cli(*args):
            result = subprocess.run([*cmd, *args], cwd=self.tool.home, env={}, capture_output=True, timeout=30)
            self.assertNotIn(str(self.tool.home).encode(), result.stdout + result.stderr)
            self.assertNotIn(b"prepare", result.stdout + result.stderr)
            return result

        self.assertEqual(cli(self.layout).returncode, 2)
        self.assertFalse(self.out.exists())
        first = cli(layout)
        self.assertEqual((first.returncode, first.stderr), (0, b""))
        report = ledger.decode(first.stdout)
        self.assertFalse(report["verified"])
        self.assertFalse(report["paired"])
        self.assertNotIn("ledger_sha256", report)
        again = cli(layout, "--verify-owner", report["owner_receipt"])
        self.assertEqual(ledger.decode(again.stdout), dict(report, verified=True))


if __name__ == "__main__":
    unittest.main()
