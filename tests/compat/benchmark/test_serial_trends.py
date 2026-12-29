"""Cross-build direct DB Swap controls with synthetic four-GET measurements."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import budgets
import ledger
import samples
import serial_trends
import test_budgets
import test_direct_b_objects
import test_direct_c_objects


def sample(count=8, *, refused=None, slow=None):
    raw = test_direct_b_objects.fixture()
    other = test_direct_c_objects.ObjectEvidence()
    other.setUp()
    raw["runs"].update(other.archive["runs"])
    builds = {}
    captures = {}
    for i, side in enumerate(budgets.SIDES, start=1):
        raw.update(gitcrab=str(i) * 40, binary_sha256=str(i) * 64)
        if side == "candidate" and refused:
            raw["runs"][refused].update(started=False, cases={}, errors=["secret@canary.invalid"])
        captures[side] = ledger.encode(raw)
        builds[side] = dict(source=raw["gitcrab"], binary=raw["binary_sha256"],
                            swap_receipt=ledger.digest(captures[side]))
    plan = dict(version=1, builds=builds, trials=6, count=count, noise_ppm=0,
                environment={k: budgets.digest(k) for k in budgets.ENVIRONMENT})
    plans = serial_trends.plans(plan)
    results = {}
    for i, (leg, profile) in enumerate(plans.items()):
        if leg == refused:
            results[leg] = {"blocked": "startup_refused"}
            continue
        data = test_budgets.example(count=count, comparison=profile["comparison"],
                                    cost=(lambda t, n: 10**9 + 1) if leg == slow else None)
        results[leg] = data["trials"]
        for trial in results[leg]:
            side = trial["side"]
            trial.update(swap_receipt=builds[side]["swap_receipt"],
                         build=profile["builds"][side], plan_sha256=budgets.freeze(profile))
            raw = trial["performance"]["raw"]
            raw["window_start_ns"] += i * 10**15
            raw["window_end_ns"] += i * 10**15
            for req in raw["requests"]:
                for k in ("scheduled_ns", "start_ns", "end_ns"):
                    req[k] += i * 10**15
            for point in raw["pss"]:
                point["at_ns"] += i * 10**15
    return plan, captures, dict(lock=serial_trends.freeze(plan), results=results)


class DirectTrends(unittest.TestCase):
    def evaluate(self, plan, captures, series, **changes):
        kwargs = dict(lock=serial_trends.freeze(plan), receipt=ledger.digest(ledger.encode(series)))
        return serial_trends.review(plan, captures, ledger.encode(series), **(kwargs | changes))

    def test_equal_metrics_keep_the_receiver_and_source_separate(self):
        plan, captures, series = sample(400)
        report = self.evaluate(plan, captures, series)
        self.assertTrue(report["serial_budget_met"])
        self.assertFalse(report["capacity_verified"])
        self.assertFalse(report["release"])
        self.assertEqual(len(report["legs"]), 3)
        plans = serial_trends.plans(plan)
        self.assertEqual(set(plans["C"]["builds"].values()), {ledger.IMAGE_SHA256})
        self.assertEqual(set(plans["B"]["builds"].values()), {"1"*64, "2"*64})
        for leg in "ABC":
            self.assertEqual(report["legs"][leg]["metrics"]["user.p95_ns"]["delta"], 0)

    def test_one_nanosecond_miss_in_c_only(self):
        result = self.evaluate(*sample(400, slow="C"))
        self.assertFalse(result["serial_budget_met"])
        self.assertEqual([x["status"] for x in result["legs"].values()], ["met", "met", "not_met"])
        row = result["legs"]["C"]["metrics"]["user.p95_ns"]
        self.assertEqual(row["delta"], 1)
        self.assertGreater(row["change_pct"], 0)
        self.assertEqual(len(row["worse_trials"]), 6)

    def test_unavailable_transfer_keeps_other_legs(self):
        report = self.evaluate(*sample(refused="B"))
        self.assertFalse(report["serial_budget_met"])
        self.assertEqual(report["legs"]["B"]["status"], "blocked")
        self.assertTrue(report["legs"]["C"]["metrics"])
        self.assertNotIn("secret", json.dumps(report))

    def test_no_timings_when_receiver_refused(self):
        plan, captures, series = sample(refused="C")
        series["results"]["C"] = sample()[2]["results"]["C"]
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_reject_substituted_receipt_or_precommit(self):
        values = sample()
        for key in ("receipt", "lock"):
            with self.assertRaises(ValueError):
                self.evaluate(*values, **{key: "9" * 64})

    def test_reject_unrelated_binary_despite_matching_receipt(self):
        plan, captures, series = sample()
        plan["builds"]["baseline"]["binary"] = "9" * 64
        series["lock"] = serial_trends.freeze(plan)
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_reject_same_source_twice(self):
        plan, _, _ = sample()
        plan["builds"]["candidate"]["source"] = "1" * 40
        with self.assertRaises(ValueError):
            serial_trends.freeze(plan)

    def test_reject_substitution_of_a_for_direct_b(self):
        plan, captures, series = sample()
        series["results"]["B"] = series["results"]["A"]
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_reject_cross_leg_overlap_even_with_valid_durations(self):
        plan, captures, series = sample()
        for trial in series["results"]["C"]:
            raw = trial["performance"]["raw"]
            raw["window_start_ns"] -= 10**15
            raw["window_end_ns"] -= 10**15
            for row in raw["requests"]:
                for k in ("scheduled_ns", "start_ns", "end_ns"):
                    row[k] -= 10**15
            for row in raw["pss"]:
                row["at_ns"] -= 10**15
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_require_the_right_origin_for_each_ce_receiver(self):
        plan, captures, series = sample()
        series["results"]["C"][1]["swap_receipt"] = plan["builds"]["baseline"]["swap_receipt"]
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_different_sizes_with_same_total_are_incomparable(self):
        plan, captures, series = sample()
        performance = series["results"]["A"][0]["performance"]
        rows = performance["raw"]["requests"]
        rows[4]["received_bytes"] += 1
        rows[5]["received_bytes"] -= 1
        performance["summary"] = samples.summarize(performance["raw"], target="rust", count=8)
        result = self.evaluate(plan, captures, series)
        self.assertIn("different_response_sizes", result["legs"]["A"]["blockers"])

    def test_no_positive_verdict_for_unobserved_saturation(self):
        plan, captures, series = sample()
        series["results"]["B"][3]["saturated"] = None
        result = self.evaluate(plan, captures, series)
        self.assertIn("2.baseline.saturation_unresolved", result["legs"]["B"]["blockers"])

    def test_reject_unknown_blocker_instead_of_printing_private_data(self):
        plan, captures, series = sample()
        series["results"]["C"] = {"blocked": "secret@canary.invalid"}
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_reject_missing_direction(self):
        plan, captures, series = sample()
        del series["results"]["C"]
        with self.assertRaises(ValueError):
            self.evaluate(plan, captures, series)

    def test_sparse_series_and_cli_receipt(self):
        plan, captures, series = sample()
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = []
        for key, raw in dict(captures, plan=ledger.encode(plan), series=ledger.encode(series)).items():
            (home / key).write_bytes(raw)
            args.extend(["--" + key, str(home / key)])
        out = home / "report"
        args.extend(["--lock", series["lock"], "--out", str(out), "--receipt", ledger.digest(ledger.encode(series))])
        with contextlib.redirect_stdout(io.StringIO()):
            status = serial_trends.main(args)
        self.assertEqual(status, 1)
        data = ledger.decode((out / "summary.json").read_bytes())
        self.assertIn("sparse.p99", data["legs"]["C"]["blockers"])
        self.assertIn("user.p95_ns", (out / "performance.csv").read_text())
        args[-1] = "0" * 64
        args[args.index(str(out))] = str(home / "invalid")
        with contextlib.redirect_stdout(io.StringIO()):
            status = serial_trends.main(args)
        self.assertEqual(status, 2)
        self.assertFalse((home / "invalid").exists())


if __name__ == "__main__":
    unittest.main()
