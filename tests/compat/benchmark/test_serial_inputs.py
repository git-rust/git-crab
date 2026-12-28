"""Offline cross-version window, fixture and body-byte controls."""
import unittest

import ledger
import memory_trace
import samples
import samples_local
import serial_inputs
import test_samples_local


def shift(record, delta):
    raw = record["performance"]["raw"]
    raw["window_start_ns"] += delta
    raw["window_end_ns"] += delta
    for request in raw["requests"]:
        for key in ("scheduled_ns", "start_ns", "end_ns"):
            request[key] += delta
    for point in raw["pss"]:
        point["at_ns"] += delta
    for frame in record["memory"]["raw"]["frames"]:
        app = frame["members"]["app"]
        app["start_ns"] += delta
        app["end_ns"] += delta


def pins(record):
    return ledger.digest(ledger.encode(record)), record["source_sha_declared"], record["binary_sha256"]


def resize(record, changes):
    raw = record["performance"]["raw"]
    for index, value in changes.items():
        raw["requests"][index]["received_bytes"] = value
    record["performance"]["summary"] = samples.summarize(raw, target="rust", count=8)


class Inputs(unittest.TestCase):
    def setUp(self):
        self.before = test_samples_local.example()
        self.after = test_samples_local.example()
        self.after.update(binary_sha256="e"*64, source_sha_declared="f"*40)
        shift(self.after, self.before["performance"]["raw"]["pss"][-1]["at_ns"] + 1)

    def compare(self):
        return serial_inputs.compare(ledger.encode(self.before), ledger.encode(self.after),
                                     baseline=pins(self.before), candidate=pins(self.after))

    def test_exact_observed_inputs_still_lack_a_performance_plan(self):
        report = self.compare()
        self.assertTrue(report["observed_inputs_match"])
        self.assertFalse(report["paired"])
        self.assertFalse(report["serial_budget_met"])
        self.assertFalse(report["capacity_verified"])
        self.assertEqual(report["input_differences"], [])
        self.assertEqual(report["body_bytes_by_cycle"]["project"]["baseline"], [20, 20, 20])
        for item in ("unpaired_single_trials", "sparse.p95", "sparse.p99", "payload_equivalence_unverified"):
            self.assertIn(item, report["performance_blockers"])

    def test_changed_fixture_with_equal_sizes_and_successful_requests(self):
        self.after.update(fixture_sha256="b"*64, cycle_sha256=["b"*64]*3)
        report = self.compare()
        self.assertFalse(report["observed_inputs_match"])
        self.assertEqual(report["input_differences"], ["different.fixture_sha256"])
        self.assertNotIn(self.after["fixture_sha256"], str(report))

    def test_changed_sizes_with_equal_total_bytes(self):
        resize(self.after, {i: 21 if i % 4 == 0 else 19 for i in (0, 1, 4, 5, 8, 9)})
        report = self.compare()
        self.assertEqual(report["input_differences"], ["different.body_bytes.user", "different.body_bytes.project"])
        self.assertIn("different.body_bytes.user", report["performance_blockers"])

    def test_cycle_order_and_independent_drift(self):
        resize(self.before, {7: 30, 11: 10})
        resize(self.after, {7: 10, 11: 30})
        self.assertEqual(self.compare()["input_differences"],
                         ["different.body_bytes.branches", "variable.body_bytes.branches"])
        resize(self.after, {7: 30, 11: 10})
        self.assertEqual(self.compare()["input_differences"], ["variable.body_bytes.branches"])

    def test_warmup_only_difference(self):
        resize(self.after, {2: 21})
        report = self.compare()
        self.assertIn("different.body_bytes.issues", report["input_differences"])
        self.assertEqual(report["body_bytes_by_cycle"]["issues"]["candidate"], [21, 20, 20])

    def test_terminal_probe_overlap_even_when_requests_are_disjoint(self):
        shift(self.after, -1)
        self.assertGreater(self.after["performance"]["raw"]["requests"][0]["scheduled_ns"],
                           self.before["performance"]["raw"]["window_end_ns"])
        self.assertEqual(self.compare()["input_differences"], ["clock_order_unresolved"])

    def test_driver_database_and_counter_scale(self):
        self.after.update(postgres=170011, driver_sha="a"*40)
        self.after["memory"]["raw"]["hz"] = 200
        self.after["memory"]["summary"] = memory_trace.summarize(
            self.after["memory"]["raw"], **samples_local.PLAN)
        self.assertEqual(self.compare()["input_differences"],
                         ["different.driver_sha", "different.postgres", "different.clock_ticks"])

    def test_bad_pins_duplicate_and_tampered_measurements(self):
        before, after = ledger.encode(self.before), ledger.encode(self.after)
        a, b = pins(self.before), pins(self.after)
        for expected in (a, (b[0], a[1], b[2]), (b[0], b[1], a[2])):
            with self.assertRaises(ValueError):
                serial_inputs.compare(before, after, baseline=a, candidate=expected)
        with self.assertRaisesRegex(ValueError, "distinct builds"):
            serial_inputs.compare(before, before, baseline=a, candidate=a)
        self.after["performance"]["raw"]["window_end_ns"] += 1
        with self.assertRaisesRegex(ValueError, "truncated"):
            self.compare()


if __name__ == "__main__":
    unittest.main()
