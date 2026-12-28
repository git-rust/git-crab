"""Controls for the paired DB Swap budget evaluator. No network or load."""
import copy
import unittest

import budgets
import samples

PAYLOADS = (
    {"id": 9, "username": "swapowner"},
    {"id": 23, "path_with_namespace": "swap-lab/sample", "visibility": "private"},
    [{"iid": 4, "project_id": 23}],
    [{"name": "main", "commit": {"id": "abc"}}],
)


def example(count=400, *, comparison="A", cost=None, fail=None, memory=10):
    plan = dict(version=budgets.VERSION, profile=samples.PROFILE, comparison=comparison,
                environment={k: budgets.digest(k) for k in budgets.ENVIRONMENT},
                builds={k: budgets.digest(k) for k in budgets.SIDES},
                trials=6, count=count, noise_ppm=0)
    lock = budgets.freeze(plan)
    trials = []
    now = 0

    def series(index, side):
        nonlocal now
        now += 1
        seq = -samples.CYCLE

        def fetch(path, trace):
            nonlocal now, seq
            i = seq
            seq += 1
            now += cost(index, i) if cost and side == "candidate" else 10**9
            if (index, side, i) == fail:
                raise TimeoutError
            trace["received_bytes"] = 20
            return 200, PAYLOADS[i % samples.CYCLE]

        def pss():
            return memory if side == "candidate" else 10

        target = budgets.PAIRS[comparison][budgets.SIDES.index(side)]
        return dict(plan_sha256=lock, side=side, trial=index + 1,
                    environment=dict(plan["environment"]), release=True, saturated=False,
                    build=plan["builds"][side],
                    performance=samples.collect(target, count, fetch, pss, clock=lambda: now))

    for t in range(plan["trials"]):
        for role in reversed(budgets.SIDES) if t % 2 else budgets.SIDES:
            trials.append(series(t, role))
    return dict(plan=plan, trials=trials, precommit=lock)


class Budget(unittest.TestCase):
    def test_equal_is_not_capacity_approval(self):
        result = budgets.evaluate(**example())
        self.assertTrue(result["serial_budget_met"])
        self.assertFalse(result["capacity_verified"])
        self.assertEqual(len(result["metrics"]), 18)
        self.assertEqual(result["metrics"]["rps"]["delta_median_ci95"], [0, 0])
        self.assertEqual(result["metrics"]["issues.p99_ns"]["pairs"], [["1000000000"] * 2] * 6)

    def test_one_ns_miss_despite_display_rounding(self):
        result = budgets.evaluate(**example(cost=lambda t, i: 10**9 + 1))
        self.assertFalse(result["serial_budget_met"])
        self.assertIn("miss.rps", result["blockers"])
        row = result["metrics"]["user.p95_ns"]
        self.assertEqual(row["worse_trials"], list(range(1, 7)))
        self.assertEqual(round(row["change_pct"], 2), 0)
        self.assertEqual(row["delta_median_ci95"], [1, 1])

    def test_improved_median_hides_worse_tail(self):
        result = budgets.evaluate(**example(cost=lambda t, i: 10**9 * 2 if i in (3, 7) else 10**8))
        self.assertIn("miss.branches.p99_ns", result["blockers"])
        self.assertNotIn("miss.all.p99_ns", result["blockers"])
        self.assertLess(result["metrics"]["branches.p50_ns"]["delta"], 0)

    def test_noise_and_strict_memory(self):
        result = budgets.evaluate(**example(cost=lambda t, i: 10**9 - t, memory=10.0000000001))
        self.assertIn("unstable.rps", result["blockers"])
        self.assertIn("miss.mean_mib", result["blockers"])
        self.assertIn("miss.peak_mib", result["blockers"])

    def test_sparse_tails_per_operation(self):
        result = budgets.evaluate(**example(100))
        self.assertEqual(result["blockers"], ["sparse.p99"])
        self.assertFalse(result["serial_budget_met"])

    def test_timeout_warmup_and_timed(self):
        for n in (-1, 2):
            result = budgets.evaluate(**example(8, fail=(1, "candidate", n)))
            self.assertIn("2.candidate.failed_or_incomplete", result["blockers"])
            self.assertEqual(result["metrics"], {})

    def test_missing_duplicate_reordered_and_overlapping(self):
        case = example(8)
        series = case["trials"]
        for invalid in [series[1:], series + series, series[::-1], series[:2] * 6]:
            with self.assertRaises(ValueError):
                budgets.evaluate(**{**case, "trials": invalid})
        series[-1]["performance"] = series[0]["performance"]
        with self.assertRaisesRegex(ValueError, "overlap"):
            budgets.evaluate(**case)

    def test_limits_client_builds_and_order(self):
        base = example(8)
        for k, v in (("build", "f" * 64), ("release", 1), ("trial", True), ("plan_sha256", None)):
            case = copy.deepcopy(base)
            case["trials"][0][k] = v
            with self.assertRaises(ValueError):
                budgets.evaluate(**case)
        for key in budgets.ENVIRONMENT:
            case = copy.deepcopy(base)
            case["trials"][4]["environment"].pop(key)
            with self.assertRaises(ValueError):
                budgets.evaluate(**case)

    def test_tampering_and_missing_saturation(self):
        case = example(8)
        case["trials"][0]["saturated"] = None
        self.assertIn("1.baseline.saturation_unresolved", budgets.evaluate(**case)["blockers"])
        case["trials"][0]["performance"]["summary"]["all_successful"] = 1
        with self.assertRaises(ValueError):
            budgets.evaluate(**case)
        case["plan"]["noise_ppm"] = 1
        with self.assertRaisesRegex(ValueError, "changed plan"):
            budgets.evaluate(**case)

    def test_direct_and_historical_legs(self):
        for name in budgets.PAIRS:
            case = example(8, comparison=name)
            self.assertEqual(budgets.evaluate(**case)["comparison"], name)
            case["trials"][0]["performance"]["raw"]["target"] = "unknown"
            with self.assertRaises(ValueError):
                budgets.evaluate(**case)

    def test_invalid_profiles(self):
        plan = example(4)["plan"]
        for key, value in (("trials", 5), ("trials", 7), ("count", True), ("noise_ppm", -1),
                           ("comparison", "B_vs_C"), ("profile", "converted")):
            with self.assertRaises(ValueError):
                budgets.freeze({**plan, key: value})
        self.assertEqual(budgets.interval(list(range(10))), [1, 8])


if __name__ == "__main__":
    unittest.main()
