"""Synthetic E8 client schedules only. No clients or measured servers run."""
from copy import deepcopy
import unittest

import capacity_profile as profile
import ledger
import test_capacity


def series(stage):
    timed = stage == "load"
    api, repeats, registry = (80, 20, 100) if timed else (8, 2, 2)
    rows = []
    for clients in (1, 4):
        rows.extend(dict(op=f"api.history.c{clients}", ms=10, wall_ms=api*10//clients, ok=True)
                    for _ in range(api))
    for sequence, count in (
            (["ci.pipeline"], repeats),
            (["git.https.clone", "git.https.push", "git.ssh.clone", "git.ssh.push"], repeats),
            (["registry.generic.publish", "registry.generic.download",
              "registry.oci.push", "registry.oci.pull"], registry),
            (["ui.issue.denied", "ui.issue.open", "ui.issue.close", "ui.issue.reopen"], repeats)):
        rows.extend(dict(op=op, ms=8 if op == "ci.pipeline" else 10, ok=True)
                    for op in sequence * count)
    return rows


def example():
    report, observations = deepcopy(test_capacity.fixture())
    report["passed"] = True
    report["environment"]["clients"].update(curl="fixture", ssh="fixture")
    source = deepcopy(test_capacity.client_input(report))
    for label in "AB":
        for side in ("ce", "forge"):
            for stage in ("warm", "load"):
                raw = source["rounds"][label]["raw"][side]
                clients = [r for r in series(stage) if r["op"].split(".")[0] in ("git", "api", "ui")]
                captured = [dict(r, ok=True) for r in raw[stage] if r["op"] != "git.https.clone"]
                raw[stage] = clients + captured
                for op, row in report["rounds"][label][stage][side].items():
                    ms = 8 if op == "ci.pipeline" else 10
                    row.update(p50_ms=ms, p95_ms=ms, p99_ms=ms)
                    if op == "api.history.c4":
                        row.update(active_ms=row["n"] * 10 // 4, ops_per_second=400)
    return source, report, observations


def freeze(source, report, observations):
    raw = ledger.encode(source)
    record = ledger.encode(dict(observations, input_sha256=ledger.digest(raw)))
    encoded = ledger.encode(report)
    return dict(source=raw, report=encoded, observations=record, mode="converted",
                observations_sha=ledger.digest(record), report_sha=ledger.digest(encoded))


class Profile(unittest.TestCase):
    def test_analysis_preserves_verified_intervals_and_no_unproven_limit(self):
        source, report, record = example()
        result = profile.evaluate(**freeze(source, report, record))
        observed = result["analysis"]
        self.assertIsNone(observed["limiting_resource"])
        self.assertEqual(observed["pressure"], [])
        self.assertEqual(observed["limits"], report["environment"]["limits"])
        self.assertEqual(observed["api_minimum_overlap"]["B"]["forge"],
                         {"api.history.c1": 1, "api.history.c4": 4})
        self.assertEqual(observed["recovery"], dict(
            target_ms=1200, downtime="met", target_margin_ms=0, initial_copy_ms=2000,
            freeze_and_storage_ms=300, dump_and_direct_ms=120, conversion_ms=80,
            conversion_and_restart_ms=500, transfer_lower_bound_ms=1000,
            fence_to_reads_ms=1000, fence_to_writes_ms=1200, reads_to_writes_ms=200,
            verified_acknowledgments={"ce_to_forge": 1, "forge_to_ce": 1}, rollback_ms=700,
        ))
        self.assertNotIn(b"f"*64, ledger.encode(observed))

    def test_tied_pressure_preserves_scope_counts_and_untimed_oom(self):
        source, report, record = example()
        obs = record["rounds"]["A"]["idle"]
        obs["cgroup"].update(cpu_throttled=2, memory_high=3, io_full_us=19)
        obs["first_ms"].update(memory_high=1.5, cpu_throttled=1.5, io_full_us=2)
        load = record["rounds"]["B"]["load"]
        load["database"]["forge"]["peak_active"] = load["database"]["forge"]["max_connections"]
        load["cgroup"]["oom_kill"] = 1
        load["first_ms"]["forge.db_full"] = 0
        result = profile.evaluate(**freeze(source, report, record))
        self.assertIn("B.load.oom", result["misses"])
        observed = result["analysis"]
        self.assertIsNone(observed["limiting_resource"])
        self.assertEqual([(r["round"], r["window"], r["scope"], r["signal"], r["offset_ms"], r["value"])
                          for r in observed["pressure"]], [
            ("A", "idle", "shared", "cpu_throttled", 1.5, 2),
            ("A", "idle", "shared", "memory_high", 1.5, 3),
            ("A", "idle", "shared", "io_full_us", 2, 19),
            ("B", "load", "forge", "db_full", 0, 40),
            ("B", "load", "shared", "oom_kill", None, 1),
        ])
        self.assertEqual(observed["pressure"][3]["max_connections"], 40)
        self.assertIs(observed["pressure"][3]["includes_observer"], False)

    def test_missing_recovery_target_still_visible_alongside_other_failures(self):
        source, report, record = example()
        record["target_ms"] = None
        record["rounds"]["A"]["idle"]["database"]["ce"]["deadlocks"] = 1
        result = profile.evaluate(**freeze(source, report, record))
        self.assertIn("missing_recovery_target", result["misses"])
        self.assertIn("A.idle.ce.deadlocks", result["misses"])
        self.assertIsNone(result["analysis"]["recovery"]["target_margin_ms"])
        self.assertEqual(result["analysis"]["pressure"][0]["scope"], "ce")

    def test_recovery_miss_and_rejected_ack_or_checkpoint_drift(self):
        source, report, record = example()
        record["target_ms"] = 1199
        result = profile.evaluate(**freeze(source, report, record))
        self.assertEqual(result["analysis"]["recovery"]["target_margin_ms"], -1)
        self.assertIn("recovery.target_ms", result["misses"])
        for phase in ("recovered", "rolled_back"):
            altered = deepcopy(record)
            altered["acknowledgments"]["forge_to_ce"][phase] = ["1"*64]
            with self.subTest(phase=phase), self.assertRaisesRegex(ValueError, "acknowledgment"):
                profile.evaluate(**freeze(source, report, altered))
        report["recovery"]["interval"]["fence_to_reads_ms"] -= 1
        with self.assertRaisesRegex(ValueError, "recovery interval"):
            profile.evaluate(**freeze(source, report, record))

    def test_pinned_workload(self):
        for stage, count in (("warm", 42), ("load", 740)):
            groups = profile.group(series(stage), stage)
            self.assertEqual(len(groups), 15)
            self.assertEqual(sum(map(len, groups.values())), count)

    def test_full_control_does_not_certify_capacity(self):
        result = profile.evaluate(**freeze(*example()))
        self.assertEqual(result["misses"], [])
        self.assertFalse(result["client_identity_verified"])
        self.assertFalse(result["capacity_verified"])
        self.assertFalse(result["performance_approved"])
        self.assertEqual(result["sparse"]["api.history.c4"], ["p99"])
        self.assertEqual(result["sparse"]["registry.oci.pull"], [])
        for stage in ("A", "B"):
            row = result["rounds"][stage]["load"]["forge"]["api.history.c4"]
            self.assertEqual(row["serial_busy_ns"], [200_000_000] * 4)
            self.assertEqual(row["minimum_overlap"], 4)
            self.assertEqual(row["successful_rps_ratio"], "400")

    def test_family_file_order_independent(self):
        raw = series("load")
        self.assertEqual(profile.group(raw[160:] + raw[:160], "load"), profile.group(raw, "load"))

    def test_same_operation_counts_but_wrong_order(self):
        for first in ("api.history.c4", "git.https.push", "ui.issue.reopen", "registry.oci.pull"):
            rows = series("warm")
            i = next(i for i, row in enumerate(rows) if row["op"] == first)
            rows[i-1], rows[i] = rows[i], rows[i-1]
            with self.subTest(op=first), self.assertRaisesRegex(ValueError, "client order"):
                profile.group(rows, "warm")

    def test_dropped_or_failed_client(self):
        for change in (None, dict(timeout=True), dict(timeout=0), dict(ok=False), dict(ok=1),
                       dict(ms=0), dict(ms=True), dict(op="missing")):
            rows = series("load")
            if change is None:
                del rows[80:100]
            else:
                rows[81].update(change)
            with self.assertRaises(ValueError):
                profile.group(rows, "load")

    def test_client_exceeds_wall_by_one_nanosecond(self):
        source, report, record = example()
        rows = source["rounds"]["B"]["raw"]["forge"]["load"]
        rows[80]["ms"] += 0.000001
        rows[100]["ms"] -= 0.000001
        with self.assertRaisesRegex(ValueError, "serial client"):
            profile.evaluate(**freeze(source, report, record))

    def test_one_nanosecond_p95_regression_despite_faster_median(self):
        source, report, record = example()
        rows = source["rounds"]["B"]["raw"]["forge"]["load"]
        for i in range(80):
            rows[i]["ms"] = 9 if i < 75 else 10.000001
        stats = report["rounds"]["B"]["load"]["forge"]["api.history.c1"]
        stats.update(p50_ms=9, p95_ms=10.000001, p99_ms=10.000001)
        result = profile.evaluate(**freeze(source, report, record))
        self.assertEqual(result["misses"], ["B.api.history.c1.p95_ms"])
        self.assertEqual(result["rounds"]["B"]["delta"]["api.history.c1"]["p95_ns"], 1)

    def test_lower_rate_despite_equal_latencies(self):
        source, report, record = example()
        for row in source["rounds"]["A"]["raw"]["forge"]["load"][80:160]:
            row["wall_ms"] = 200.000001
        report["rounds"]["A"]["load"]["forge"]["api.history.c4"].update(
            active_ms=200.000001, ops_per_second=80000/200.000001)
        result = profile.evaluate(**freeze(source, report, record))
        self.assertEqual(result["misses"], ["A.api.history.c4.ops_per_second"])

    def test_edited_values(self):
        for key in ("p50_ms", "p95_ms", "p99_ms", "active_ms", "ops_per_second"):
            source, report, record = example()
            stats = report["rounds"]["A"]["warm"]["ce"]["api.history.c4"]
            stats[key] += 0.000001
            with self.subTest(metric=key), self.assertRaises(ValueError):
                profile.evaluate(**freeze(source, report, record))

    def test_mixed_clock_or_invalid_precision(self):
        for value in (True, 0, 0.0000002, 10.0000001, float("inf")):
            with self.assertRaises(ValueError):
                profile.nanoseconds(value)
        source, report, record = example()
        source["rounds"]["A"]["raw"]["ce"]["warm"][8]["wall_ms"] = 30
        with self.assertRaisesRegex(ValueError, "mixed client windows"):
            profile.evaluate(**freeze(source, report, record))

    def test_skipped_and_mixed_rounds(self):
        source, report, record = example()
        with self.assertRaises(ValueError):
            profile.evaluate(**dict(freeze(source, report, record), mode="direct"))
        report["budgets"]["B"]["skipped"] = True
        with self.assertRaisesRegex(ValueError, "missing round"):
            profile.evaluate(**freeze(source, report, record))

    def test_pin_mismatch(self):
        case = freeze(*example())
        for key in ("source", "report", "observations"):
            with self.assertRaises(ValueError):
                profile.evaluate(**dict(case, **{key: case[key] + b" "}))

    def test_missing_client_and_retyped_concurrency(self):
        for changed in ("client", "concurrency"):
            source, report, record = example()
            for doc in (source, report):
                if changed == "client":
                    del doc["environment"]["clients"]["curl"]
                else:
                    doc["environment"]["profile"]["concurrency"]["api"] = [True, 4]
            with self.assertRaises(ValueError):
                profile.evaluate(**freeze(source, report, record))

    def test_saturated_host_is_not_accepted(self):
        source, report, record = example()
        observation = record["rounds"]["B"]["load"]
        observation["cgroup"]["cpu_throttled"] = 1
        observation["first_ms"]["cpu_throttled"] = 1000
        record["input_sha256"] = ledger.digest(ledger.encode(source))
        previous = profile.capacity.assess_input(source, report, record, record["input_sha256"])
        self.assertEqual(previous["status"], "within_profile")
        result = profile.evaluate(**freeze(source, report, record))
        self.assertIn("saturation_observed", result["misses"])
        self.assertEqual(result["first_saturation"]["signal"], "cpu_throttled")

    def test_different_host_limits(self):
        source, report, record = example()
        record["rounds"]["A"]["load"]["limits"]["forge"]["cpu_max"] = "200000 100000"
        with self.assertRaisesRegex(ValueError, "unmatched cgroups"):
            profile.evaluate(**freeze(source, report, record))
