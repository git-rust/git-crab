import json
import unittest
from copy import deepcopy

import report


PAIRED = ["cgroup", "clients", "smoke", "paired", "completed"]


def paired():
    from test_capacity import fixture
    data, _ = fixture()
    data.update(passed=True, direct_passed=False, failures=[])
    return data


class Report(unittest.TestCase):
    def test_only_public_metrics(self):
        item = {"n": 20, "p95_ms": 4.5, "token": "private", "errors": True, "p50_ms": "private",
                "p99_ms": -2, "ops_per_second": float("inf")}
        load = {"ci.pipeline": item, "private": {"n": 1}}
        raw = {"rounds": {"A": {"load": {"ce": load, "forge": {}}, "state": "private"}, "B": None},
               "failures": ["private"], "passed": False, "recovery": {"interval": {"fence_to_writes_ms": 530}}}
        result = report.observations(raw)
        self.assertEqual(result, {"A": {"ce": {"ci.pipeline": {"n": 20, "p95_ms": 4.5}}, "forge": {}},
                                  "passed": False, "interval": {"fence_to_writes_ms": 530}})

    def test_failed_or_incomplete_pair_cannot_pass(self):
        steps = ["cgroup", "clients", "smoke", "paired"]
        result = report.summarize("performance", steps, True, b'{"passed":false}')
        self.assertFalse(result["workload_passed"])
        for stages, raw in [(steps, None), (steps + ["completed"], None),
                            (PAIRED, json.dumps({"passed": True, "rounds": {
                                "A": None, "B": {"load": {"ce": {}, "forge": {}}}}})),
                            (steps + ["completed"], json.dumps({"passed": True, "rounds": {"B": None}}))]:
            with self.assertRaises(ValueError):
                report.summarize("performance", stages, False, raw)

    def test_complete_pair_keeps_only_public_counters(self):
        source = paired()
        source["rounds"]["A"]["load"]["ce"]["ci.pipeline"]["queue_ms"]["token"] = "private"
        source["rounds"]["B"]["resources"]["load"]["forge"]["total"]["path"] = "private"
        out = report.summarize("performance", PAIRED, False, json.dumps(source))
        self.assertTrue(out["workload_passed"])
        self.assertNotIn("private", json.dumps(out))
        self.assertEqual(out["checks"]["paired"], "passed")
        for label in "AB":
            self.assertEqual(out["e8"]["budgets"][label], "passed")
            for side in ("ce", "forge"):
                result = out["e8"][label]
                self.assertEqual(sum(row["n"] for row in result[side].values()), 740)
                self.assertEqual(result[side]["ci.pipeline"]["queue_ms"], {"p50_ms": 2, "p95_ms": 2, "p99_ms": 2})
                for window in ("idle", "load"):
                    raw = source["rounds"][label]["resources"][window][side]
                    self.assertEqual(result["resources"][window][side],
                                     {k: raw["total"][k] for k in report.capacity.COUNTERS})

    def test_zero_exit_requires_an_intact_pair(self):
        original = paired()
        for path, value in [
                ("rounds.A", None), ("rounds.B.load.forge", {}), ("rounds.A.warm.ce", {}),
                ("rounds.B.load.ce.ci.pipeline.n", 19), ("rounds.A.load.forge.git.ssh.push.errors", False),
                ("rounds.A.load.ce.ci.pipeline.queue_ms.p95_ms", "private"),
                ("rounds.B.resources.idle.forge.total.cpu_ms", -1),
                ("rounds.A.resources.load.ce.total.mean_pss_bytes", 2**53),
                ("budgets.B.skipped", True), ("budgets.A.misses", ["private"]),
                ("exchange.resume.attempt", None), ("failures", ["private"])]:
            row = source = deepcopy(original)
            # Operation names contain dots.
            keys = path.replace("ci.pipeline", "ci_pipeline").replace("git.ssh.push", "git_ssh_push").split(".")
            for key in keys[:-1]:
                row = row[key.replace("_", ".") if key in ("ci_pipeline", "git_ssh_push") else key]
            row[keys[-1]] = value
            with self.subTest(path), self.assertRaises(ValueError):
                report.summarize("performance", PAIRED, False, json.dumps(source))

    def test_partial_pair_keeps_the_failure_without_private_fields(self):
        source = paired()
        source.update(passed=False, failures=["private"])
        source["budgets"]["B"] = {"passed": False, "skipped": True}
        source["rounds"]["B"] = None
        source["rounds"]["A"]["resources"]["load"]["ce"]["total"].update(
            disk_write_bytes="private", tcp_rx_bytes=False, cpu_ms=1.5)
        out = report.summarize("performance", PAIRED[:-1], True, json.dumps(source))
        self.assertEqual(out["checks"]["paired"], "failed")
        self.assertEqual(out["e8"]["budgets"]["B"], "skipped")
        self.assertNotIn("private", json.dumps(out))
        self.assertNotIn("B", out["e8"])
        totals = out["e8"]["A"]["resources"]["load"]["ce"]
        self.assertTrue({"disk_write_bytes", "tcp_rx_bytes", "cpu_ms"}.isdisjoint(totals))

    def test_reject_stage_injection_or_skipped_work(self):
        for stages in [[], ["::warning::test"], ["cgroup", "completed"]]:
            with self.assertRaises(ValueError):
                report.summarize("smoke", stages, True, None)
        short = ["cgroup", "clients", "smoke", "completed"]
        self.assertTrue(report.summarize("smoke", short, False, None)["workload_passed"])
        with self.assertRaises(ValueError):
            report.summarize("full", short, False, None)
