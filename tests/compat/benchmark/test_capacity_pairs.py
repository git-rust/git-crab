"""Offline P02 controls. Every slot contains a synthetic E8 exchange or an explicit failure."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from fractions import Fraction
from functools import partial
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capacity_pairs as pairs
import capacity_profile
import ledger
import test_capacity_profile as fixtures


BEFORE = dict(revision="1" * 40, sha256="2" * 64)
AFTER = dict(revision="3" * 40, sha256="4" * 64)
ORIGIN = 1_800_000_000_000_000


def exchange(slot, build):
    factory = partial(fixtures.test_capacity.fixture, run_id=f"e7{slot:08x}")
    with patch.object(fixtures.test_capacity, "fixture", factory):
        source, report, observations = fixtures.example()
    observations["candidate"].update(revision=build["revision"], binary_sha256=build["sha256"])
    for doc in (source, report):
        env = doc["environment"]
        env["driver_revision"] = "a" * 40
        env["forge"].update(build, postgres="PostgreSQL 17")
        for stage in ("checkpoint", "resume"):
            doc["exchange"][stage]["attempt"] = f"{slot:032x}"
    for label in "AB":
        for side in ("ce", "forge"):
            for stage in ("warm", "load"):
                for row in source["rounds"][label]["raw"][side][stage]:
                    if "start_us" in row:
                        row["start_us"] += slot * 1_000_000_000
    return source, report, observations


def write_slot(folder, trial, docs):
    if isinstance(docs, str):
        failure = dict(reason=docs, **(BEFORE if trial["build"] == "before" else AFTER))
        files = {"failure.json": ledger.encode(failure),
                 "attempt.bin": b"private-attempt-" + ledger.encode(trial)}
    else:
        data = fixtures.freeze(*docs)
        files = {name + ".json": data[key] for name, key in
                 (("input", "source"), ("report", "report"), ("observations", "observations"))}
    for path in folder.iterdir():
        path.unlink()
    for name, raw in files.items():
        (folder / name).write_bytes(raw)
    trial["files"] = {name: ledger.digest(raw) for name, raw in files.items()}


def shifted_tail(source, report):
    raw = source["rounds"]["B"]["raw"]["forge"]["load"]
    for i in range(80):
        raw[i]["ms"] = 9 if i < 75 else 10.000001
    report["rounds"]["B"]["load"]["forge"]["api.history.c1"].update(
        p50_ms=9, p95_ms=10.000001, p99_ms=10.000001)


class Pairs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.series = cls.home / "series"
        cls.series.mkdir()
        cls.trials = []
        for slot, name in enumerate(("before", "after", "after", "before") * 3, 1):
            start = ORIGIN + slot * 1_000_000_000 - 60_000_000
            trial = dict(pair=(slot + 1) // 2, build=name, start_us=start, end_us=start + 660_000_000)
            docs = exchange(slot, BEFORE if name == "before" else AFTER)
            if slot == 1:
                cls.plan = dict(profile_sha256=capacity_profile.PROFILE_SHA, mode="converted", pairs=6,
                                before=BEFORE, after=AFTER, context_sha256=pairs.context(docs[1], docs[2]),
                                noise_ppm=0)
            folder = cls.series / f"{slot:03}"
            folder.mkdir()
            write_slot(folder, trial, docs)
            cls.trials.append(trial)
        cls.lock = pairs.freeze(cls.plan)
        (cls.home / "plan.json").write_bytes(ledger.encode(cls.plan))

    def setUp(self):
        self.rows = deepcopy(self.trials)

    def index(self):
        raw = ledger.encode(dict(lock=self.lock, trials=self.rows))
        (self.series / "index.json").write_bytes(raw)
        return ledger.digest(raw)

    def replay(self):
        return pairs.replay(self.plan, self.series, lock=self.lock, receipt=self.index())

    def replace(self, slot, docs):
        folder = self.series / f"{slot:03}"
        build = self.plan[self.rows[slot - 1]["build"]]
        self.addCleanup(write_slot, folder, self.trials[slot - 1], exchange(slot, build))
        write_slot(folder, self.rows[slot - 1], docs)

    def test_equal_with_sparse_tail_and_no_capacity_credit(self):
        report = self.replay()
        self.assertEqual(report["status"], "consistent")
        self.assertEqual(report["blockers"], [])
        self.assertEqual(len(report["trials"]), 12)
        for key in ("performance_approved", "capacity_verified", "client_identity_verified", "release"):
            self.assertIs(report[key], False)
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertEqual(report["usable_api_concurrency"], [1, 4])
        self.assertIsNone(report["maximum_api_concurrency"])
        self.assertIsNone(report["limiting_resource"])
        self.assertEqual(report["pressure_slots"], [])
        self.assertEqual(report["recovery_bounds_ms"]["before"]["fence_to_writes"], [1200, 1200])
        self.assertEqual(report["recovery_bounds_ms"]["after"]["rollback"], [700, 700])
        self.assertEqual(report["sparse"]["api.history.c1"], ["p99"])
        self.assertEqual(report["sparse"]["registry.oci.pull"], [])
        for view in ("ce_before", "ce_after", "before_after"):
            metrics = report["comparisons"][view]
            self.assertEqual(len(metrics), 2 * (15 * 4 + 1 + 6))
            self.assertTrue(metrics["A.api.history.c4.p99_ms"]["inconclusive"])
            self.assertFalse(metrics["A.api.history.c4.p95_ms"]["inconclusive"])
            self.assertEqual(metrics["B.ci.queue.p95_ms"]["pairs"], [["2", "2"]] * 6)
            self.assertEqual(metrics["B.load.mean_pss_bytes"]["delta_median_ci95"], [0, 0])

    def test_precommit_covers_every_setting(self):
        for key, value in (("mode", "direct"), ("noise_ppm", 1), ("pairs", 8), ("context_sha256", "9" * 64)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                pairs.replay({**self.plan, key: value}, self.series, lock=self.lock, receipt=self.index())
        for change in (dict(pairs=5), dict(pairs=7), dict(pairs=102), dict(noise_ppm=True),
                       dict(profile_sha256="b" * 64), dict(after=BEFORE), dict(stop="best_of")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pairs.freeze({**self.plan, **change})

    def test_missing_extra_or_reordered_slots(self):
        for rows in (self.trials[:-1], self.trials + self.trials[:1], self.trials[1:] + self.trials[:1],
                     [self.trials[0]] * 12):
            self.rows = rows
            with self.assertRaises(ValueError):
                self.replay()

    def test_stale_index_and_substituted_file(self):
        receipt = self.index()
        self.rows[0]["files"]["input.json"] = "a" * 64
        self.index()
        with self.assertRaises(ValueError):
            pairs.replay(self.plan, self.series, lock=self.lock, receipt=receipt)
        with self.assertRaises(ValueError):
            self.replay()

    def test_missing_wrong_or_overlapping_timeline(self):
        for field, value in (("start_us", True), ("start_us", ORIGIN + 1_000_000_001),
                              ("end_us", ORIGIN + 1_300_000_000), ("end_us", ORIGIN + 2_000_000_000)):
            self.rows = deepcopy(self.trials)
            self.rows[0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.replay()

    def test_wrong_build_and_host(self):
        self.replace(1, exchange(1, AFTER))
        with self.assertRaises(ValueError):
            self.replay()
        docs = exchange(1, BEFORE)
        docs[2]["host"]["network"] = "another-host"
        self.replace(1, docs)
        with self.assertRaises(ValueError):
            self.replay()

    def test_edited_non_api_summary(self):
        docs = exchange(1, BEFORE)
        docs[1]["rounds"]["A"]["load"]["forge"]["git.https.clone"]["p99_ms"] = 11
        self.replace(1, docs)
        with self.assertRaises(ValueError):
            self.replay()

    def test_no_best_of_and_no_rounding(self):
        docs = exchange(2, AFTER)
        shifted_tail(*docs[:2])
        self.replace(2, docs)
        report = self.replay()
        self.assertEqual(report["status"], "inconclusive")
        self.assertIsNone(report["usable_api_concurrency"])
        row = report["comparisons"]["before_after"]["B.api.history.c1.p95_ms"]
        self.assertEqual(row["worse_trials"], [1])
        self.assertTrue(row["unstable"])
        self.assertEqual(row["delta_median_ci95"], [0, 0.000001])
        self.assertEqual(row["delta"], "0")
        self.assertEqual(len(row["pairs"]), 6)
        self.assertIn("miss.before_after.B.api.history.c1.p95_ms", report["blockers"])

    def test_recorded_failure_retains_all_attempts_without_subset_statistics(self):
        self.replace(1, "timeout")
        result = self.replay()
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["trials"][0]["blockers"], ["timeout"])
        self.assertEqual(len(result["trials"]), 12)
        self.assertEqual(result["comparisons"], {})
        self.assertIsNone(result["trials"][0]["analysis"])
        self.assertIsNone(result["usable_api_concurrency"])
        self.assertIsNone(result["recovery_bounds_ms"])
        self.assertEqual(result["trials"][1]["analysis"]["recovery"]["rollback_ms"], 700)
        self.assertNotIn(b"private-attempt", ledger.encode(result))
        out = self.home / "blocked"
        with redirect_stdout(io.StringIO()):
            code = pairs.main(["review", "--plan", str(self.home / "plan.json"), "--lock", self.lock,
                               "--series", str(self.series), "--receipt", self.index(), "--out", str(out)])
        self.assertEqual(code, 1)
        self.assertEqual(ledger.decode(out.read_bytes()), result)

    def test_incomplete_failure_evidence(self):
        self.replace(1, "aborted")
        (self.series / "001/attempt.bin").write_bytes(b"")
        self.rows[0]["files"]["attempt.bin"] = ledger.digest(b"")
        with self.assertRaisesRegex(ValueError, "empty"):
            self.replay()

    def test_no_hidden_retry_or_mixed_transfer(self):
        retry = self.series / "013"
        retry.mkdir()
        try:
            with self.assertRaises(ValueError):
                self.replay()
        finally:
            retry.rmdir()
        docs = exchange(1, BEFORE)
        docs[1]["transfer_modes"] = dict.fromkeys(docs[1]["transfer_modes"], "direct")
        self.replace(1, docs)
        with self.assertRaises(ValueError):
            self.replay()

    def test_direct_transfer_requires_its_own_precommitment(self):
        for slot, trial in enumerate(self.rows, 1):
            docs = exchange(slot, self.plan[trial["build"]])
            docs[1]["transfer_modes"] = dict.fromkeys(docs[1]["transfer_modes"], "direct")
            self.replace(slot, docs)
        self.plan = dict(self.plan, mode="direct")
        lock = pairs.freeze(self.plan)
        self.assertNotEqual(lock, self.lock)
        self.lock = lock
        report = self.replay()
        self.assertEqual(report["status"], "consistent")
        self.assertEqual(report["plan"]["mode"], "direct")
        self.assertFalse(report["capacity_verified"])

    def test_exact_noise_boundary_cannot_waive_a_regression(self):
        observations = [(Fraction(10), Fraction(10))] * 5 + [(Fraction(10), Fraction(101, 10))]
        row = pairs.metric(observations, 10_000, rate=False)
        self.assertFalse(row["unstable"])
        self.assertEqual(row["worse_trials"], [6])
        self.assertEqual(row["relative_ranges"], ["0", "1/100"])
        self.assertTrue(pairs.metric(observations, 9_999, rate=False)["unstable"])

    def test_context_cli(self):
        folder = self.series / "001"
        with redirect_stdout(io.StringIO()) as stdout:
            code = pairs.main(["context", "--report", str(folder / "report.json"),
                               "--observations", str(folder / "observations.json")])
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue().strip(), self.plan["context_sha256"])

    def test_changed_client_in_both_source_and_report(self):
        docs = exchange(1, BEFORE)
        for doc in docs[:2]:
            doc["environment"]["clients"]["curl"] = "changed"
        self.replace(1, docs)
        with self.assertRaisesRegex(ValueError, "environment"):
            self.replay()

    def test_checkpoint_reuse(self):
        docs = exchange(1, BEFORE)
        for doc in docs[:2]:
            for stage in ("checkpoint", "resume"):
                doc["exchange"][stage]["attempt"] = f"{2:032x}"
        self.replace(1, docs)
        with self.assertRaisesRegex(ValueError, "reused"):
            self.replay()

    def test_registry_timeline_must_leave_time_for_idle(self):
        docs = exchange(1, BEFORE)
        for side in ("ce", "forge"):
            for row in docs[0]["rounds"]["A"]["raw"][side]["warm"]:
                if "start_us" in row:
                    row["start_us"] += 100_000_000
        self.replace(1, docs)
        with self.assertRaisesRegex(ValueError, "idle"):
            self.replay()

    def vary_api(self, build, side, ms, wall):
        for slot, trial in enumerate(self.rows, 1):
            if trial["build"] == build:
                docs = exchange(slot, self.plan[build])
                for row in docs[0]["rounds"]["A"]["raw"][side]["load"][:80]:
                    row.update(ms=ms, wall_ms=wall)
                docs[1]["rounds"]["A"]["load"][side]["api.history.c1"].update(
                    active_ms=wall, ops_per_second=80000 / wall, p50_ms=ms, p95_ms=ms, p99_ms=ms)
                self.replace(slot, docs)

    def test_reference_shift_between_two_stable_groups(self):
        self.vary_api("after", "ce", 11, 880)
        report = self.replay()
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("inconclusive.reference.A.api.history.c1.p95_ms", report["blockers"])
        self.assertTrue(report["comparisons"]["before_after"]["A.api.history.c1.p95_ms"]["inconclusive"])

    def test_regression_even_when_both_builds_meet_ce_threshold(self):
        self.vary_api("before", "forge", 9, 800)
        report = self.replay()
        self.assertEqual(report["status"], "regressed")
        self.assertIsNone(report["usable_api_concurrency"])
        self.assertEqual(report["blockers"], ["miss.before_after.A.api.history.c1.p95_ms"])
        row = report["comparisons"]["before_after"]["A.api.history.c1.p95_ms"]
        self.assertEqual(row["worse_trials"], list(range(1, 7)))
        self.assertEqual(row["delta_median_ci95"], [1, 1])

    def test_saturation_is_inconclusive(self):
        docs = exchange(1, BEFORE)
        obs = docs[2]["rounds"]["A"]["load"]
        obs["cgroup"]["cpu_throttled"] = 1
        obs["first_ms"]["cpu_throttled"] = 1000
        self.replace(1, docs)
        result = self.replay()
        self.assertEqual(result["status"], "inconclusive")
        self.assertIn("saturation_observed", result["trials"][0]["blockers"])
        self.assertEqual(result["pressure_slots"], [1])
        self.assertIsNone(result["limiting_resource"])
        self.assertIsNone(result["usable_api_concurrency"])
        self.assertEqual(result["trials"][0]["analysis"]["pressure"][0]["scope"], "shared")
        self.assertTrue(result["comparisons"]["ce_before"]["A.load.cpu_ms"]["inconclusive"])

    def test_one_unconfirmed_four_client_window_excludes_c4_without_inventing_c3(self):
        source, report, observations = exchange(2, AFTER)
        rows = source["rounds"]["B"]["raw"]["forge"]["load"]
        for row in rows[80:120]:
            row["ms"] = 5
        report["rounds"]["B"]["load"]["forge"]["api.history.c4"]["p50_ms"] = 5
        self.replace(2, (source, report, observations))
        result = self.replay()
        self.assertEqual(result["status"], "consistent")
        lower = result["trials"][1]["analysis"]["api_minimum_overlap"]["B"]["forge"]
        self.assertEqual(lower["api.history.c4"], 3)
        self.assertEqual(result["usable_api_concurrency"], [1])
        self.assertIsNone(result["maximum_api_concurrency"])

    def test_recovery_bounds_keep_outliers_under_their_actual_build(self):
        source, report, observations = exchange(3, AFTER)
        observations["rollback_ms"] = 750
        for doc in (source, report):
            doc["exchange"]["resume"]["writes_verified_ms"] = 4301
        report["recovery"]["interval"]["fence_to_writes_ms"] = 1201
        self.replace(3, (source, report, observations))
        result = self.replay()
        self.assertIsNone(result["usable_api_concurrency"])
        self.assertIn("slot.3.recovery.target_ms", result["blockers"])
        self.assertEqual(result["recovery_bounds_ms"]["before"]["rollback"], [700, 700])
        self.assertEqual(result["recovery_bounds_ms"]["after"]["rollback"], [700, 750])
        self.assertEqual(result["recovery_bounds_ms"]["after"]["fence_to_writes"], [1200, 1201])

    def test_changed_database_budget_in_both_windows_is_still_a_mismatch(self):
        docs = exchange(1, BEFORE)
        for window in ("idle", "load"):
            docs[2]["rounds"]["B"][window]["database"]["forge"]["max_connections"] += 1
        self.replace(1, docs)
        with self.assertRaisesRegex(ValueError, "environment"):
            self.replay()

    def test_dropped_client_rejects_complete_looking_exchange_and_resealed_index(self):
        docs = exchange(1, BEFORE)
        del docs[0]["rounds"]["B"]["raw"]["forge"]["load"][80:100]
        self.replace(1, docs)
        with self.assertRaisesRegex(ValueError, "incomplete workload"):
            self.replay()

    def test_locked_slot_must_cover_the_fence_as_well_as_both_rounds(self):
        source, report, observations = exchange(1, BEFORE)
        for doc in (source, report):
            doc["exchange"]["resume"]["writes_verified_ms"] = 503100
        report["recovery"]["interval"]["fence_to_writes_ms"] = 500000
        self.replace(1, (source, report, observations))
        with self.assertRaisesRegex(ValueError, "short exchange"):
            self.replay()

    def test_queue_regression_of_one_microsecond_survives_equal_median(self):
        source, report, observations = exchange(2, AFTER)
        rows = [r for r in source["rounds"]["B"]["raw"]["forge"]["load"] if r["op"] == "ci.pipeline"]
        for row in rows[-2:]:
            row.update(queue_ms=2.001, consumer_queue_ms=1.002)
        report["rounds"]["B"]["load"]["forge"]["ci.pipeline"]["queue_ms"].update(
            p95_ms=2.001, p99_ms=2.001)
        self.replace(2, (source, report, observations))
        result = self.replay()
        self.assertIn("slot.2.B.ci.queue.p95_ms", result["blockers"])
        self.assertIn("miss.before_after.B.ci.queue.p95_ms", result["blockers"])
        metric = result["comparisons"]["before_after"]["B.ci.queue.p95_ms"]
        self.assertEqual(metric["pairs"][0], ["2", "2001/1000"])
        self.assertEqual(metric["delta"], "0")
        self.assertIsNone(result["usable_api_concurrency"])

    def test_zero_baseline_and_strict_throughput(self):
        row = pairs.metric([(Fraction(0), Fraction(1))] * 6, 0, rate=False)
        self.assertIsNone(row["change_pct"])
        self.assertEqual(row["worse_trials"], list(range(1, 7)))
        row = pairs.metric([(Fraction(10), Fraction(9))] * 6, 1_000_000, rate=True)
        self.assertEqual(row["worse_trials"], list(range(1, 7)))
        self.assertFalse(row["unstable"])

    def test_cli_and_no_overwrite(self):
        out = self.home / "result"
        plan = self.home / "plan.json"
        args = ["review", "--plan", str(plan), "--lock", self.lock, "--series", str(self.series),
                "--receipt", self.index(), "--out", str(out)]
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(pairs.main(["freeze", "--plan", str(plan)]), 0)
            self.assertEqual(stdout.getvalue().strip(), self.lock)
            self.assertEqual(pairs.main(args), 0)
            self.assertEqual(pairs.main(args), 2)
        text = out.read_text()
        for value in ("e700000001", "loopback", "PostgreSQL 17"):
            self.assertNotIn(value, text)


if __name__ == "__main__":
    unittest.main()
