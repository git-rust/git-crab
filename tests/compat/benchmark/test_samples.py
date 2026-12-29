"""Deterministic four-GET sampling checks. No sockets or subprocesses."""
from copy import deepcopy
import http.client
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import samples

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "db_swap"))
import bench  # noqa: E402
import client  # noqa: E402


PAYLOADS = (
    {"id": 9, "username": "swapowner"},
    {"id": 23, "visibility": "private", "path_with_namespace": "swap-lab/sample"},
    [{"project_id": 23, "iid": 4}],
    [{"name": "main", "commit": {"id": "abc"}}],
)


class Series(unittest.TestCase):
    def trial(self, n=8, *, faults=None, costs=None, target="ce"):
        calls = 0
        now = 0

        def fetch(path, trace):
            nonlocal calls, now
            i = calls - 4
            calls += 1
            self.assertEqual(path, list(samples.GETS.values())[i % 4])
            now += (costs or {}).get(i, 1) * 1_000_000
            value = (faults or {}).get(i, (200, PAYLOADS[i % 4]))
            if isinstance(value, Exception):
                raise value
            trace["received_bytes"] = 20
            return value

        def pss():
            nonlocal now
            now += 1_000_000
            return 10 + calls

        return samples.collect(target, n, fetch, pss, clock=lambda: now)

    def test_exact_wall_denominator_and_bounded_pss(self):
        run = self.trial()
        result = samples.verify(run, target="ce", count=8)
        self.assertTrue(result["all_successful"])
        self.assertEqual(result["window_ns"], 12_000_000)
        self.assertEqual(result["pss"]["mean_mib"], 18)
        self.assertEqual(result["pss"]["peak_mib"], 22)
        for group in result["operations"].values():
            self.assertEqual(group["attempts"], 2)
            self.assertEqual(group["latency_ns"], dict(p50=1_000_000, p95=1_000_000, p99=1_000_000))
            self.assertAlmostEqual(group["successful_rps"], 2 / .012)
            self.assertAlmostEqual(group["successful_bytes_per_s"], 40 / .012)
        self.assertEqual(result["operations"]["user"]["delay_ns"]["p50"], 1_000_000)
        self.assertEqual(len(run["raw"]["requests"]), 12)

    def test_one_slow_tail_disappears_in_mixed_p95(self):
        run = self.trial(n=40, costs={39: 100})
        result = samples.verify(run, target="ce", count=40)
        self.assertEqual(result["operations"]["branches"]["latency_ns"]["p95"], 100_000_000)
        self.assertEqual(result["operations"]["user"]["latency_ns"]["p95"], 1_000_000)
        self.assertEqual(result["all"]["latency_ns"]["p95"], 1_000_000)

    def test_failures_stay_in_the_window_and_out_of_successes(self):
        faults = {0: TimeoutError("private"), 1: ConnectionResetError("private"),
                  2: (503, {}), 3: (200, [])}
        data = self.trial(faults=faults)
        self.assertNotIn("private", json.dumps(data))
        result = samples.verify(data, target="ce", count=8)
        self.assertFalse(result["all_successful"])
        group = result["all"]
        self.assertEqual(group["successes"], 4)
        self.assertEqual(group["failures"], 4)
        self.assertEqual(group["timeouts"], 1)
        self.assertEqual(group["transport_errors"], 1)
        self.assertEqual(group["http_errors"], 1)
        self.assertEqual(group["semantic_errors"], 1)
        self.assertAlmostEqual(group["successful_rps"], 4 / .012)
        self.assertAlmostEqual(group["offered_rps"], 8 / .012)

    def test_warmups_do_not_inflate_measured_counts(self):
        run = self.trial(faults={-1: http.client.IncompleteRead(b"")}, costs={-1: 100})
        result = samples.verify(run, target="ce", count=8)
        self.assertEqual(result["warmup_failures"], 1)
        self.assertEqual(result["all"]["attempts"], 8)
        self.assertEqual(result["window_ns"], 12_000_000)
        self.assertFalse(result["all_successful"])

    def test_missing_memory_sample_never_becomes_zero_or_a_valid_mean(self):
        trial = self.trial()
        trial["raw"]["pss"][2]["mib"] = None
        summary = samples.summarize(trial["raw"], target="ce", count=8)
        self.assertFalse(summary["all_successful"])
        self.assertEqual(summary["pss"]["count"], 4)
        self.assertIsNone(summary["pss"]["mean_mib"])
        self.assertIsNone(summary["pss"]["peak_mib"])
        with self.assertRaises(ValueError):
            samples.verify(trial, target="ce", count=8)

    def test_wrong_owner_project_and_issue_are_not_successes(self):
        run = self.trial(faults={0: (200, {"id": 7, "username": "other"}),
                                 1: (200, {**PAYLOADS[1], "visibility": "public"}),
                                 2: (200, [{"iid": 4, "project_id": 22}]),
                                 3: (200, [{"name": "other"}])})
        self.assertEqual(run["summary"]["all"]["semantic_errors"], 4)

    def test_reject_missing_duplicate_or_overlapping_rows(self):
        run = self.trial()
        for change in (
            lambda raw: raw["requests"].pop(),
            lambda raw: raw["requests"].append(raw["requests"][-1]),
            lambda raw: raw["requests"].pop(0),
            lambda raw: raw["requests"][5].update(start_ns=raw["requests"][4]["start_ns"]),
            lambda raw: raw["requests"][6].update(operation="user"),
            lambda raw: raw["requests"][6].update(attempt=True),
            lambda raw: raw["requests"][6].update(end_ns=raw["requests"][6]["start_ns"]),
            lambda raw: raw["requests"][4].update(scheduled_ns=-1),
            lambda raw: raw.update(window_end_ns=raw["window_end_ns"] - 1),
            lambda raw: raw.update(window_start_ns=0),
            lambda raw: raw.update(concurrency=True),
            lambda raw: raw["requests"][4].update(received_bytes=-1),
            lambda raw: raw["requests"][4].update(semantic_ok=1),
            lambda raw: raw["requests"][4].update(http_status=500),
            lambda raw: raw["pss"].pop(),
            lambda raw: raw["pss"][2].update(at_ns=0),
            lambda raw: raw["pss"][1].update(mib=float("inf")),
        ):
            raw = deepcopy(run["raw"])
            change(raw)
            with self.assertRaises(ValueError):
                samples.summarize(raw, target="ce", count=8)

    def test_reject_empty_incomplete_or_relabelled_trials(self):
        for count in (0, 3, 5, True, 4.0):
            with self.assertRaises(ValueError):
                self.trial(n=count)
        run = self.trial()
        for target, count in (("ce", 4), ("rust", 8), ("other", 8)):
            with self.assertRaises(ValueError):
                samples.verify(run, target=target, count=count)
        run["summary"]["operations"]["issues"]["latency_ns"]["p95"] = 1
        with self.assertRaises(ValueError):
            samples.verify(run, target="ce", count=8)

    def test_real_client_records_wire_bytes_and_keeps_old_totals(self):
        target = dict(phase="replay", target="B", cases={}, errors=[], started=True)
        session = client.Client("http://127.0.0.1:1", dict(owner="secret", reader="r", temporary="t"), 22, target)
        bodies = [json.dumps(p, indent=3).encode() + b"\n" for p in PAYLOADS]
        with patch("client.http.client.HTTPConnection") as connector:
            response = connector.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = bodies * 2
            response.getheader.side_effect = lambda name, default=None: default
            session.measure(4, lambda: 10.0)
            self.assertEqual(connector.call_count, 8)
            self.assertEqual(connector.return_value.close.call_count, 8)
        series = target["performance"]
        self.assertTrue(samples.verify(series, target="B", count=4)["all_successful"])
        self.assertTrue(target["cases"]["perf.success"]["ok"])
        self.assertEqual(target["metrics"]["samples"], 4)
        self.assertEqual(target["metrics"]["failures"], 0)
        self.assertEqual(target["metrics"]["peak_mib"], 10)
        self.assertNotIn("secret", json.dumps(target))
        self.assertNotIn("swapowner", json.dumps(target))
        rows = series["raw"]["requests"][4:]
        self.assertEqual([row["received_bytes"] for row in rows], list(map(len, bodies)))
        ms = [(row["end_ns"] - row["start_ns"]) / 1e6 for row in rows]
        self.assertEqual(target["latency_ms"], [round(value, 4) for value in ms])
        self.assertEqual(target["metrics"]["rps"], round(4000/sum(ms), 2))
        self.assertTrue(samples.verify_run(target, target="B", count=4)["all_successful"])

    def test_standalone_does_not_claim_a_paired_trial(self):
        target = dict(phase="seed", cases={}, errors=[])
        session = client.Client("http://127.0.0.1:1", dict(owner="a", reader="r", temporary="t"), 22, target)
        with patch("client.request", return_value=(200, {}, {})):
            session.measure(4, None)
        self.assertNotIn("performance", target)
        self.assertEqual(target["metrics"]["samples"], 4)

    def test_no_credit_for_invalid_response_or_missing_probe(self):
        target = dict(phase="seed", target="rust", cases={}, errors=[], started=True)
        session = client.Client("http://127.0.0.1:1", dict(owner="a", reader="r", temporary="t"), 22, target)
        with patch("client.http.client.HTTPConnection") as connector:
            response = connector.return_value.getresponse.return_value
            response.status = 200
            response.getheader.side_effect = lambda name, default=None: default
            response.read.return_value = b"{}"
            session.measure(4, None)
        self.assertFalse(target["cases"]["perf.success"]["ok"])
        self.assertEqual(target["metrics"]["failures"], 0)
        summary = samples.verify(target["performance"], target="rust", count=4)
        self.assertEqual(summary["all"]["semantic_errors"], 4)
        self.assertEqual(summary["all"]["successful_rps"], 0)
        self.assertFalse(summary["pss"]["complete"])
        self.assertEqual(samples.verify_run(target, target="rust", count=4), summary)

    def test_reconstruct_both_rates_and_mixed_metrics_from_one_trial(self):
        trial = self.trial()
        run = dict(target="ce", phase="seed", started=True, performance=trial, latency_ms=[1.0]*8,
                   metrics=dict(samples=8, failures=0, rps=1000.0, p50_ms=1.0, p95_ms=1.0, p99_ms=1.0,
                                scope=samples.PSS_SCOPE, mean_mib=18, peak_mib=22),
                   cases={"perf.success": dict(kind="check", ok=True)})
        result = samples.verify_run(run, target="ce", count=8)
        self.assertAlmostEqual(result["all"]["successful_rps"], 8/.012)
        for field in run["metrics"]:
            changed = run["metrics"] | {field: "wrong" if field == "scope" else run["metrics"][field]+1}
            with self.subTest(field=field), self.assertRaises(ValueError):
                samples.verify_run(dict(run, metrics=changed), target="ce", count=8)
        for change in (dict(latency_ms=[1.0]*7), dict(latency_ms=[True]*8), dict(target="rust"),
                       dict(started=False), dict(phase="replay"), dict(cases={}),
                       dict(cases={"perf.success": dict(kind="check", ok=1)})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                samples.verify_run(run | change, target="ce", count=8)

    def test_unmeasured_legs_cannot_supply_a_series_or_claim_success(self):
        record = dict(started=False, phase="replay", metrics={}, cases={})
        self.assertIsNone(samples.verify_run(record, target="B", count=8))
        record.update(started=True, cases={"perf.success": dict(kind="skip", ok=False, reason="no fixture")})
        self.assertIsNone(samples.verify_run(record, target="B", count=8))
        for change in (dict(metrics={"samples": 8}), dict(latency_ms=[]),
                       dict(cases={"perf.success": dict(kind="check", ok=True)})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                samples.verify_run(record | change, target="B", count=8)

    def test_mismatched_target_fails_before_request(self):
        record = dict(phase="seed", target="B", cases={}, errors=[])
        session = client.Client("http://127.0.0.1:1", dict(owner="a", reader="r", temporary="t"), 22, record)
        with patch("client.request") as fetch, self.assertRaisesRegex(ValueError, "target"):
            session.measure(4, None)
        fetch.assert_not_called()

    def test_trial_target_and_raw_requests_are_private_to_results(self):
        with (tempfile.TemporaryDirectory() as work,
              patch("bench.subprocess.check_output", side_effect=["a"*40, ""]),
              patch.object(bench.smoke, "BINARY", __file__), patch("bench.upstream.root", return_value=None)):
            out = Path(work)/"private"
            data = bench.evidence(out)
            self.assertEqual({k: (v["target"], v["phase"]) for k, v in data["runs"].items()},
                             {k: (k, phase) for k, phase in samples.PHASE.items()})
            run = data["runs"]["ce"]
            run["started"] = True
            run["performance"] = self.trial()
            bench.save(data, out)
            saved = json.loads((out/"results.json").read_text())["runs"]["ce"]["performance"]
            self.assertTrue(samples.verify(saved, target="ce", count=8)["all_successful"])
            self.assertNotIn("performance", json.loads((out/"diff.json").read_text())["runs"]["ce"])
            self.assertNotIn("scheduled_ns", (out/"compat_report.md").read_text())
