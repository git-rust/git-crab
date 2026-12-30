"""Independent owner receipts for consecutive runs of a full offline plan."""
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import ledger
import shard_owned as owned
import shard_runs as runs
import shard_watch as watch
import shards
import test_shard_owned as support


class Runs(unittest.TestCase):
    def setUp(self):
        self.tool = support.Owned()
        self.addCleanup(self.tool.doCleanups)
        self.tool.setUp()
        self.out = self.tool.out
        self.inputs = self.tool.inputs
        self.plan = shards.schedule(*self.inputs)
        self.pin = self.tool.pin
        self.enterContext(patch.object(owned, "JOB_LIMIT", 2))
        self.layout = runs.layout(self.plan)
        self.digest = shards.digest(self.layout)

    def exercise(self, receipt=None):
        return runs.rehearse(self.out, *self.inputs, parallel=3, trusted=self.pin,
                             layout_sha256=self.digest, receipt=receipt)

    def test_reopen_three_runs_with_dependencies_and_one_receipt(self):
        self.assertEqual([row["jobs"] for row in self.layout["runs"]], [1, 2, 1])
        self.assertEqual([row["first_wave"] for row in self.layout["runs"]], [1, 2, 3])
        self.assertFalse(owned.batch_budget(self.plan)["slot_batches"])
        with self.assertRaises(ValueError):
            self.tool.execute()
        result = self.exercise()
        self.assertEqual((result["blocked"], result["behavioral_passes"], result["release"]), (64, 0, False))
        self.assertEqual(len(set(result["receipts"])), 3)
        for index, name in enumerate(("prepare", "git", "readback"), 1):
            folder = self.out / f"run-{index}"
            self.assertTrue((folder / "workers" / support.filename(name)).exists())
            self.assertFalse((folder / "collection" / "ledger").exists())
        with patch.object(owned, "launch", side_effect=AssertionError):
            self.assertEqual(self.exercise(shards.digest(result)), result)

    def test_exact_limit_and_one_more(self):
        job = self.plan["waves"][0][0]
        waves = [[dict(job, case_id=f"case-{i+j}") for j in range(32)] for i in range(0, 4096, 32)]
        with patch.object(owned, "JOB_LIMIT", 4096):
            for extra, sizes in (([], [4096]), ([[job]], [4096, 1])):
                plan = dict(self.plan, waves=waves+extra, deadline_s=(128+len(extra))*job["timeout_s"])
                self.assertEqual([r["jobs"] for r in runs.layout(plan)["runs"]], sizes)
                self.assertEqual(bool(owned.batch_budget(plan)["slot_batches"]), not extra)

    def test_slot_budget_also_splits_on_whole_waves(self):
        with patch.object(owned, "JOB_LIMIT", 4096), patch.object(owned, "SLOT_LIMIT", 32):
            self.assertEqual([r["slots"] for r in runs.layout(self.plan)["runs"]], [16, 32, 16])

    def test_unfit_wave_and_unfit_job_never_launch(self):
        for field, limit in (("JOB_LIMIT", 1), ("SLOT_LIMIT", 31)):
            with patch.object(owned, field, limit), self.assertRaises(ValueError):
                self.exercise()
        self.inputs[3]["git"]["attempts"] = 513
        self.pin = shards.digest(shards.schedule(*self.inputs))
        with self.assertRaisesRegex(ValueError, "budget"):
            self.exercise()
        self.assertFalse(self.out.exists())

    def test_deadline_is_not_reset_by_a_new_run(self):
        self.inputs[3]["git"]["timeout_s"] = 86400
        self.pin = shards.digest(shards.schedule(*self.inputs))
        with self.assertRaisesRegex(ValueError, "budget"):
            self.exercise()
        self.assertFalse(self.out.exists())

    def test_timeout_stops_before_next_run(self):
        clock = [0]
        receive = watch.receive

        def expire(*args, **kwargs):
            receive(*args, **kwargs)
            clock[0] = watch.SECOND * self.plan["deadline_s"]

        with patch.object(watch, "now", side_effect=lambda: clock[0]), patch.object(watch, "receive", side_effect=expire):
            with self.assertRaises(TimeoutError):
                self.exercise()
        self.assertFalse((self.out / "run-2").exists())
        self.assertFalse((self.out / "runs.json").exists())

    def test_changed_schedule_and_rebound_layout_fail_before_dispatch(self):
        self.inputs[0]["runtime"] = "another"
        with self.assertRaises(ValueError):
            self.exercise()
        self.pin = shards.digest(shards.schedule(*self.inputs))
        with self.assertRaises(ValueError):
            self.exercise()
        self.assertFalse(self.out.exists())

    def test_final_read_rejects_a_changed_earlier_run(self):
        receive = watch.receive

        def corrupt(*args, **kwargs):
            receive(*args, **kwargs)
            if args[2][0]["case_id"] == "readback":
                (self.out / "run-1" / "workers" / support.filename("prepare")).write_bytes(b"{}")

        with patch.object(watch, "receive", side_effect=corrupt), self.assertRaises(ValueError):
            self.exercise()
        self.assertFalse((self.out / "runs.json").exists())

    def test_receipt_order_extras_and_missing_owners(self):
        item = self.exercise()
        with patch.object(owned, "launch", side_effect=AssertionError):
            (self.out / "extra").touch()
            with self.assertRaises(ValueError):
                self.exercise(shards.digest(item))
            (self.out / "extra").unlink()
            for receipts in (item["receipts"][::-1], item["receipts"][:-1], [None]*3):
                edited = dict(item, receipts=receipts)
                (self.out / "runs.json").write_bytes(ledger.encode(edited))
                with self.assertRaises(ValueError):
                    self.exercise(shards.digest(edited))

    def test_earlier_attempt_cannot_replace_a_whole_run(self):
        first = self.exercise()
        other = self.out
        self.out = self.tool.home / "again"
        second = self.exercise()
        (self.out / "run-1").rename(self.tool.home / "displaced")
        (other / "run-1").rename(self.out / "run-1")
        second["receipts"][0] = first["receipts"][0]
        (self.out / "runs.json").write_bytes(ledger.encode(second))
        with self.assertRaises(ValueError):
            self.exercise(shards.digest(second))

    def test_elapsed_time_is_charged_to_later_runs(self):
        clock = [0]
        ends = []
        receive = watch.receive

        def delay(*args, **kwargs):
            ends.append(args[4])
            receive(*args, **kwargs)

        publish = watch.publish

        def slow_receipt(directory, name, data):
            publish(directory, name, data)
            if name == "owner.json" and directory.name == "run-1":
                clock[0] = (self.plan["deadline_s"]-1)*watch.SECOND

        with patch.object(watch, "now", side_effect=lambda: clock[0]), patch.object(watch, "receive", side_effect=delay), \
                patch.object(watch, "publish", side_effect=slow_receipt):
            self.exercise()
        self.assertEqual(ends, [60*watch.SECOND, 180*watch.SECOND, 180*watch.SECOND])

    def test_interruption_in_second_run_reaps_child_without_global_success(self):
        children = []
        start = owned.Controller.start

        def cancel(controller, name, job):
            start(controller, name, job)
            if job["case_id"] == "git":
                children.append(controller.active[name])
                controller.cancel()

        with patch.object(owned.Controller, "start", cancel), self.assertRaises(KeyboardInterrupt):
            self.exercise()
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertEqual(ledger.decode(ledger.read_file(self.out / "run-2", "owner.json"))["state"], "interrupted")
        self.assertFalse((self.out / "run-3").exists())
        self.assertFalse((self.out / "runs.json").exists())

    def test_dedicated_work_is_rejected_before_partition(self):
        self.inputs[2][0]["driver"] = "capacity"
        self.tool.freeze()
        self.pin = self.tool.pin
        with self.assertRaisesRegex(ValueError, "dedicated"):
            self.exercise()
        self.assertFalse(self.out.exists())

    def test_command_pins_layout_and_keeps_names_private(self):
        args = self.tool.cli()
        args.remove(str(self.out))
        args.remove("--out")

        def cli(*extra):
            result = subprocess.run([sys.executable, "-B", str(Path(runs.__file__).resolve()), *args, *extra],
                                    cwd=self.tool.home, env={}, capture_output=True, timeout=30)
            for value in (str(self.out).encode(), b"prepare", b"readback"):
                self.assertNotIn(value, result.stdout+result.stderr)
            return result

        budget = cli("--plan-only")
        self.assertEqual(budget.returncode, 0)
        pin = ledger.decode(budget.stdout)["runs_sha256"]
        self.assertFalse(self.out.exists())
        execute = ("--out", str(self.out), "--runs-sha256", pin)
        self.assertEqual(cli(*execute[:-1], "a"*64).returncode, 2)
        result = ledger.decode(cli(*execute).stdout)
        self.assertFalse(result["verified"])
        again = cli(*execute, "--verify-owner", result["owner_receipt"])
        self.assertEqual(ledger.decode(again.stdout), dict(result, verified=True))


if __name__ == "__main__":
    unittest.main()
