"""Small deterministic P01 frames. No real /proc, processes, clocks or sockets."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import memory_trace as meter
import test_samples


PLAN = dict(roles=meter.ROLES, max_gap_ns=5_000_000)
MATCH = dict(**PLAN, target="ce", count=8)


def trial(points=None):
    raw = dict(profile=meter.PROFILE, clock="perf_counter_ns", hz=100, frames=[])
    for i in range(5):
        members = {}
        for j, role in enumerate(meter.ROLES):
            start = (points[i]["at_ns"] - 400 if points else 1000 * i) + 200 * j
            pss = (2 + 2 * (i == 1 + j * 2)) * meter.MIB
            if points and role == "app":
                pss = points[i]["mib"] * meter.MIB
            members[role] = dict(member=str(j) * 32, start_ns=start, end_ns=start + 100,
                                 pss_bytes=pss, rss_bytes=pss + meter.MIB,
                                 swap_bytes=4096, swap_pss_bytes=2048,
                                 cpu_ticks=10 + i, disk_read_bytes=1000 + i * 5, disk_write_bytes=i)
        raw["frames"].append(dict(slot=i, members=members))
    return dict(raw=raw, summary=meter.summarize(raw, **PLAN))


class Meter(unittest.TestCase):
    def test_peak_of_frame_sums_and_cumulative_deltas(self):
        s = meter.verify(trial(), **PLAN)
        self.assertEqual((s["samples"], s["max_gap_ns"], s["max_scan_ns"]), (5, 1000, 300))
        self.assertEqual(s["children_sum"], dict(
            mean_pss_bytes=24 * meter.MIB // 5, peak_pss_bytes=6 * meter.MIB,
            mean_rss_bytes=34 * meter.MIB // 5, peak_rss_bytes=8 * meter.MIB,
            mean_swap_bytes=8192, peak_swap_bytes=8192,
            mean_swap_pss_bytes=4096, peak_swap_pss_bytes=4096,
            cpu_ticks=8, cpu_ms=80, disk_read_bytes=40, disk_write_bytes=8))
        for service in s["services"].values():
            self.assertEqual(service["peak_pss_bytes"], 4 * meter.MIB)

    def test_independent_maxima_overstate_total(self):
        bundle = trial()
        bundle["summary"]["children_sum"]["peak_pss_bytes"] = 8 * meter.MIB
        with self.assertRaisesRegex(ValueError, "summary"):
            meter.verify(bundle, **PLAN)

    def test_rejects_lost_duplicated_or_reordered_slots(self):
        raw = trial()["raw"]
        for indices in ((0, 1, 2, 3), (0, 1, 1, 3, 4), (0, 2, 1, 3, 4), (0, 1, 2, 3, 4, 4)):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                meter.summarize(dict(raw, frames=[raw["frames"][i] for i in indices]), **PLAN)

    def test_missing_extra_or_duplicate_process(self):
        for role in ("missing", "extra", "duplicate"):
            raw = trial()["raw"]
            members = raw["frames"][0]["members"]
            if role == "missing":
                del members["worker"]
            elif role == "extra":
                members["client"] = members["app"]
            else:
                members["worker"]["member"] = members["app"]["member"]
            with self.subTest(case=role), self.assertRaises(ValueError):
                meter.summarize(raw, **PLAN)
        with self.assertRaises(ValueError):
            meter.summarize(trial()["raw"], roles=("app",), max_gap_ns=1000)

    def test_rejects_transient_counter_reset_restart_and_wrong_units(self):
        cases = dict(member="a" * 32, cpu_ticks=1, disk_read_bytes=0, disk_write_bytes=0,
                     pss_bytes=0, rss_bytes=1024, swap_bytes=1, swap_pss_bytes=8192)
        for key, value in cases.items():
            raw = trial()["raw"]
            raw["frames"][2]["members"]["app"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                meter.summarize(raw, **PLAN)

    def test_bad_clock_gap_and_bool(self):
        for key, value in (("start_ns", 2050), ("end_ns", 2200), ("cpu_ticks", False)):
            raw = trial()["raw"]
            raw["frames"][2]["members"]["worker"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                meter.summarize(raw, **PLAN)
        with self.assertRaisesRegex(ValueError, "gap"):
            meter.summarize(trial()["raw"], roles=meter.ROLES, max_gap_ns=999)
        for hz in (True, 0, 100.0):
            with self.assertRaises(ValueError):
                meter.summarize(dict(trial()["raw"], hz=hz), **PLAN)

    def test_reconciles_every_serial_boundary(self):
        perf = test_samples.Series().trial()
        bundle = trial(perf["raw"]["pss"])
        result = meter.reconcile(bundle, perf, **MATCH)
        self.assertEqual(result["services"]["app"]["peak_pss_bytes"], 22 * meter.MIB)
        for i in range(5):
            wrong = deepcopy(bundle)
            wrong["raw"]["frames"][i]["members"]["app"]["pss_bytes"] -= 1024
            wrong["summary"] = meter.summarize(wrong["raw"], **PLAN)
            with self.subTest(i=i), self.assertRaisesRegex(ValueError, "PSS differs"):
                meter.reconcile(wrong, perf, **MATCH)

    def test_app_only_and_failed_workload(self):
        for failure in (False, True):
            perf = test_samples.Series().trial(faults={i: TimeoutError() for i in range(8)} if failure else {})
            bundle = trial(perf["raw"]["pss"])
            for frame in bundle["raw"]["frames"]:
                del frame["members"]["worker"]
            plan = dict(PLAN, roles=("app",))
            bundle["summary"] = meter.summarize(bundle["raw"], **plan)
            options = dict(MATCH, **plan)
            if failure:
                with self.assertRaisesRegex(ValueError, "unsuccessful"):
                    meter.reconcile(bundle, perf, **options)
            else:
                summary = meter.reconcile(bundle, perf, **options)
                self.assertEqual(summary["children_sum"], summary["services"]["app"])

    def test_entire_scan_must_fit_the_slot(self):
        perf = test_samples.Series().trial()
        for i in (0, 2, 4):
            bundle = trial(perf["raw"]["pss"])
            bundle["raw"]["frames"][i]["members"]["worker"]["end_ns"] += 101
            bundle["summary"] = meter.summarize(bundle["raw"], **PLAN)
            with self.subTest(i=i), self.assertRaisesRegex(ValueError, "outside"):
                meter.reconcile(bundle, perf, **MATCH)
        perf["summary"]["window_ns"] += 1
        with self.assertRaisesRegex(ValueError, "summary"):
            meter.reconcile(trial(perf["raw"]["pss"]), perf, **MATCH)

    def test_synthetic_control_requires_disjoint_allocations(self):
        record = dict(driver_sha="a" * 40, driver_dirty=False, scope="synthetic-meter-only", trace=trial())
        meter.check_control(record)
        bundle = record["trace"]
        bundle["raw"]["frames"][1]["members"]["app"]["pss_bytes"] = 2 * meter.MIB
        bundle["summary"] = meter.summarize(bundle["raw"], **PLAN)
        with self.assertRaisesRegex(ValueError, "disjoint"):
            meter.check_control(record)

    def test_linux_units_missing_and_duplicate(self):
        keys = (b"Pss", b"Rss")
        good = b"Rss:  80 kB\nPss: 37 kB\nPss_Dirty: 0 kB\n"
        self.assertEqual(meter.counters(good, keys, (b"kB",)), [37, 80])
        for bad in (b"", good + good, good.replace(b"kB", b"B"), good.replace(b"37", b"-1")):
            with self.assertRaises(ValueError):
                meter.counters(bad, keys, (b"kB",))

    def test_stat_fields_parent_and_liveness(self):
        raw = b"157 (some ) process) S 15 " + b"0 " * 9 + b"10 8 " + b"0 " * 6 + b"987 999"
        self.assertEqual(meter.stat_fields(raw, 157, 15), (987, 18))
        for bad in (b"", raw.replace(b"157", b"1"), raw.replace(b"S 15", b"Z 15"),
                    raw.replace(b"S 15", b"S 75")):
            with self.assertRaises(ValueError):
                meter.stat_fields(bad, 157, 15)

    def test_probe_rejects_unowned_and_replaced_member_before_read(self):
        with self.assertRaises(ValueError):
            meter.Probe(123)
        with patch.object(meter, "identity", return_value=(("other", 9), 2)), self.assertRaisesRegex(
                ValueError, "changed before"):
            meter.read_child(object(), ("owned", 8), "a" * 32)


if __name__ == "__main__":
    unittest.main()
