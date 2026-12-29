"""Cross-check the optional P02 series in the joined evidence bundle."""

import csv
from fractions import Fraction
import unittest

import capacity_pairs
import ledger
import test_capacity_pairs as slots
import test_joined_report


class JoinedCapacity(unittest.TestCase):
    def setUp(self):
        self.bundle = test_joined_report.JoinedReport()
        self.bundle.setUp()
        self.addCleanup(self.bundle.doCleanups)
        self.args = self.bundle.args
        self.out = self.bundle.out
        self.series = self.bundle.home / "capacity-series"
        self.plan = self.bundle.home / "capacity-plan.json"

    def prepare(self, *, mode="converted", serial=True, fault=None, source=None, binary=None):
        self.bundle.prepare(serial=serial)
        before = slots.AFTER
        after = dict(revision=source or self.args["source"], sha256=binary or self.args["binary"])
        self.series.mkdir()
        trials = []
        for slot, name in enumerate(("before", "after", "after", "before") * 3, 1):
            start = slots.ORIGIN + slot * 1_000_000_000 - 60_000_000
            trial = dict(pair=(slot + 1) // 2, build=name, start_us=start, end_us=start + 660_000_000)
            docs = slots.exchange(slot, before if name == "before" else after)
            raw, report, observations = docs
            report["transfer_modes"] = dict.fromkeys(report["transfer_modes"], mode)
            observations["host"]["network"] = "private-network.invalid"
            if slot == 1:
                plan = dict(profile_sha256=capacity_pairs.profile.PROFILE_SHA, mode=mode, pairs=6,
                            before=before, after=after, context_sha256=capacity_pairs.context(report, observations),
                            noise_ppm=0)
                lock = capacity_pairs.freeze(plan)
                self.plan.write_bytes(ledger.encode(plan))
            if slot == 2 and fault == "tail":
                slots.shifted_tail(raw, report)
            if name == "after" and fault == "cpu":
                for document in (raw, report):
                    measured = document["rounds"]["B"]["resources"]["load"]["forge"]
                    measured["services"]["forge"]["cpu_ms"] += 10
                    measured["total"]["cpu_ms"] += 10
            folder = self.series / f"{slot:03}"
            folder.mkdir()
            if fault == "timeout" and slot == 1:
                files = {"failure.json": ledger.encode(dict(before, reason="timeout")),
                         "attempt.bin": b"private-attempt"}
                for filename, raw in files.items():
                    (folder / filename).write_bytes(raw)
                trial["files"] = {key: ledger.digest(value) for key, value in files.items()}
            else:
                slots.write_slot(folder, trial, docs)
            trials.append(trial)
        index = ledger.encode(dict(lock=lock, trials=trials))
        (self.series / "index.json").write_bytes(index)
        self.args.update(capacity_plan=self.plan, capacity_series=self.series, capacity_lock=lock,
                         capacity_receipt=ledger.digest(index))

    def rows(self, name):
        with (self.out / "capacity" / name).open(newline="") as stream:
            return list(csv.DictReader(stream))

    def test_exact_metrics_and_independent_recovery_intervals(self):
        self.prepare()
        self.bundle.recovery()
        data = self.bundle.command(expected=0)
        self.assertEqual(self.bundle.command("verify", 0), data)
        self.assertEqual(data["version"], 3)
        info = data["capacity"]
        self.assertEqual(info["status"], "consistent")
        self.assertEqual(info["plan"]["mode"], "converted")
        self.assertEqual(info["receipt"], self.args["capacity_receipt"])
        self.assertEqual(info["behavioral_passes"], 0)
        for flag in ("release", "capacity_verified", "performance_approved", "recovery_verified"):
            self.assertFalse(info[flag])
        self.assertEqual(data["http"]["full"]["N"], 3)
        self.assertEqual(data["recovery"]["status"], "met")
        self.assertFalse(data["direct_verified"])
        self.assertIn("capacity", data["pending"])
        self.assertIn("converted", (self.out / "compat_report.md").read_text())
        self.assertTrue(all(r["downtime_ns"] == "unverified" for r in
                            csv.DictReader((self.out / "transfer.csv").read_text().splitlines())))
        metrics = self.rows("metrics.csv")
        self.assertEqual(len(metrics), 3 * 134)
        for key in ("ce_before", "ce_after", "before_after"):
            view = {r["metric"]: r for r in metrics if r["comparison"] == key}
            self.assertEqual(len(view), 134)
            self.assertEqual(view["A.api.history.c4.p99_ms"]["inconclusive"], "True")
            self.assertEqual(view["B.load.mean_pss_bytes"]["delta"], "0")
            self.assertEqual(view["A.idle.cpu_ms"]["delta"], "0")
        attempts = self.rows("attempts.csv")
        self.assertEqual(len(attempts), 12)
        self.assertEqual({r["fence_to_writes_ms"] for r in attempts}, {"1200"})
        self.assertEqual({r["rollback_ms"] for r in attempts}, {"700"})
        self.assertEqual(len(self.rows("pairs.csv")), 3 * 134 * 6)
        for path, digest in data["artifacts"].items():
            self.assertEqual(ledger.digest((self.out / path).read_bytes()), digest)

    def test_direct_series_does_not_replace_a_missing_serial_budget(self):
        self.prepare(mode="direct", serial=False)
        data = self.bundle.command()
        self.assertEqual(data["capacity"]["plan"]["mode"], "direct")
        self.assertIsNone(data["serial_budget_met"])
        self.assertFalse(data["supported_subset_current"])

    def test_one_nanosecond_loss_survives_equal_median(self):
        self.prepare(fault="tail")
        data = self.bundle.command()
        self.assertEqual(self.bundle.command("verify", 1), data)
        self.assertTrue(data["serial_budget_met"])
        self.assertTrue(data["http"]["decisions"]["compatibility"])
        self.assertIn("miss.before_after.B.api.history.c1.p95_ms", data["capacity"]["blockers"])

        def relevant(row):
            return row["comparison"] == "before_after" and row["metric"] == "B.api.history.c1.p95_ms"

        metric, = filter(relevant, self.rows("metrics.csv"))
        self.assertEqual(metric["delta"], "0")
        pair, = [r for r in filter(relevant, self.rows("pairs.csv")) if r["worse"] == "True"]
        self.assertEqual(pair["pair"], "1")
        self.assertEqual(Fraction(pair["candidate"]) - Fraction(pair["baseline"]), Fraction(1, 10**6))

    def test_cpu_regression_stays_on_the_correct_build_and_round(self):
        self.prepare(fault="cpu")
        self.bundle.recovery()
        data = self.bundle.command()
        self.assertEqual(data["recovery"]["status"], "met")
        self.assertEqual(data["capacity"]["status"], "inconclusive")
        rows = [r for r in self.rows("metrics.csv") if r["delta"] != "0"]
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["comparison"] for r in rows}, {"ce_after", "before_after"})
        for row in rows:
            self.assertEqual((row["metric"], row["baseline"], row["candidate"], row["delta"]),
                             ("B.load.cpu_ms", "120", "130", "10"))
            self.assertEqual(row["worse_trials"], "6")
            self.assertEqual(row["change_pct"], "25/3")

    def test_failed_attempt_cannot_vanish_or_expose_raw_details(self):
        self.prepare(fault="timeout")
        data = self.bundle.command()
        self.assertEqual(data["capacity"]["status"], "inconclusive")
        self.assertIsNone(data["capacity"]["recovery_bounds_ms"])
        self.assertEqual(self.rows("metrics.csv"), [])
        self.assertEqual(self.rows("pairs.csv"), [])
        rows = self.rows("attempts.csv")
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0]["blockers"], "timeout")
        self.assertEqual(rows[0]["fence_to_reads_ms"], "")
        self.assertEqual(rows[1]["fence_to_writes_ms"], "1200")
        for path in self.out.rglob("*"):
            if path.is_file():
                for marker in (b"private-attempt", b"private-network.invalid", b"e700000002"):
                    self.assertNotIn(marker, path.read_bytes())

    def test_all_four_inputs_are_required(self):
        self.prepare()
        for key in ("capacity_plan", "capacity_lock", "capacity_receipt", "capacity_series"):
            with self.subTest(key=key):
                original = self.args.pop(key)
                self.bundle.command(expected=2)
                self.assertFalse(self.out.exists())
                self.args[key] = original

    def test_matching_source_cannot_cover_different_binary(self):
        self.prepare(binary="f" * 64)
        self.bundle.command(expected=2)
        self.assertFalse(self.out.exists())

    def test_matching_binary_cannot_cover_different_source(self):
        self.prepare(source="f" * 40)
        self.bundle.command(expected=2)
        self.assertFalse(self.out.exists())

    def test_wrong_receipt_and_rehashed_incomplete_schedule(self):
        self.prepare()
        lock = self.args["capacity_lock"]
        self.args["capacity_lock"] = "8" * 64
        self.bundle.command(expected=2)
        self.args["capacity_lock"] = lock
        self.args["capacity_receipt"] = "9" * 64
        self.bundle.command(expected=2)
        path = self.series / "index.json"
        index = ledger.decode(path.read_bytes())
        index["trials"].pop()
        raw = ledger.encode(index)
        path.write_bytes(raw)
        self.args["capacity_receipt"] = ledger.digest(raw)
        self.bundle.command(expected=2)
        self.assertFalse(self.out.exists())

    def test_rehashed_trial_cannot_hide_a_mismatched_environment(self):
        self.prepare()
        file = self.series / "012" / "observations.json"
        data = ledger.decode(file.read_bytes())
        data["host"]["network"] = "different-network.invalid"
        file.write_bytes(ledger.encode(data))
        path = self.series / "index.json"
        index = ledger.decode(path.read_bytes())
        index["trials"][-1]["files"][file.name] = ledger.digest(file.read_bytes())
        path.write_bytes(ledger.encode(index))
        self.args["capacity_receipt"] = ledger.digest(path.read_bytes())
        self.bundle.command(expected=2)
        self.assertFalse(self.out.exists())

    def test_private_export_cannot_overwrite_the_series(self):
        self.prepare()
        self.args["out"] = self.series / "export"
        self.bundle.command(expected=2)
        self.assertFalse(self.args["out"].exists())

    def test_replay_rejects_replaced_files_and_omitted_module(self):
        self.prepare()
        self.bundle.command(expected=0)
        for name in ("metrics.csv", "pairs.csv", "attempts.csv"):
            path = self.out / "capacity" / name
            raw = path.read_bytes()
            path.write_bytes(raw + b"\n")
            self.bundle.command("verify", 2)
            path.write_bytes(raw)
        for key in tuple(self.args):
            if key.startswith("capacity_"):
                del self.args[key]
        self.bundle.command("verify", 2)
