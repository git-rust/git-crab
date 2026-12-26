"""Offline controls. Neither an exchange nor a measured server result."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capacity as c


def sampled_services(side):
    names = ["runner", "proxy", "registry", "tcp"]
    names.extend(["ce-postgresql", "ce-gitaly", "ce-puma", "ce-sidekiq", "ce-nginx",
                  "ce-sshd", "omnibus", "ssh-forward"] if side == "ce" else ["forge", "postgres"])
    size = 120 // len(names)
    services = {name: dict.fromkeys(c.COUNTERS, size) for name in names}
    for values in services.values():
        values.update(mean_pss_bytes=size * 1024, peak_pss_bytes=size * 1024)
    return {"elapsed_ms": 60010, "samples": 61, "clock_ticks_per_second": 100, "services": services,
            "total": {key: sum(row[key] for row in services.values()) for key in c.COUNTERS}}


def fixture():
    limits = {"cpu_max": "400000 100000", "memory_max": "8589934592", "cpus": "0-3", "shared": True}
    clients = dict.fromkeys(("git", "lfs", "node", "chromium", "playwright"), "fixture-1")
    clients.update(runner="19.6.0", registry="v4.43.0-gitlab", qa={"revision": c.CE, "mode": "upstream_qa",
                   "seed": 20261, "ruby": "3.4", "bundler": "2.6", "chromedriver": "144"})
    env = {"limits": limits, "clients": clients, "profile": c.PROFILE["environment"].copy(),
           "forge": {"revision": "b" * 40, "sha256": "c" * 64, "require_ce_assets": True},
           "ce": {"revision": c.CE, "image": c.IMAGE, "version": "19.6.2"}}
    candidate = {"run_id": "e7aa123456", "revision": "b" * 40, "binary_sha256": "c" * 64}
    report = {"run_id": candidate["run_id"], "environment": env, "error": "", "passed": False,
              "transfer_modes": dict.fromkeys(c.DIRECTIONS, "converted"),
              "recovery": {"interval": {"fence_to_reads_ms": 1000, "fence_to_writes_ms": 1200},
                           "verified_manifest_sql_sha256": {k: str(i) * 64 for i, k in enumerate(c.DIRECTIONS, 1)}},
              "exchange": {"checkpoint": {"freeze_and_storage_ms": 300}}, "rounds": {}, "budgets": {}}
    record = c.template()
    record.update(input_sha256="e" * 64, candidate=candidate, target_ms=1200)
    record["host"].update(cpu_model="synthetic", ram_bytes=16 * 1024**3, storage="synthetic NVMe", network="loopback")
    record.update(initial_copy_ms=2000, rollback_ms=700)
    for name in c.DIRECTIONS:
        record["acknowledgments"][name] = {key: ["f" * 64] for key in ("accepted", "recovered", "rolled_back")}
    for label in "AB":
        report["budgets"][label] = {"passed": True, "misses": []}
        data = report["rounds"][label] = {"warm": {}, "load": {}, "resources": {}}
        for window in c.WINDOWS:
            observation = record["rounds"][label][window]
            observation["limits"] = {side: limits.copy() for side in c.SIDES}
            observation["cgroup"] = dict.fromkeys(c.CGROUP, 0)
            observation["first_ms"] = {}
            observation["samples"] = 61
            data["resources"][window] = {}
            for side in c.SIDES:
                observation["database"][side] = dict.fromkeys(c.DATABASE, 0)
                observation["database"][side].update(max_connections=40, peak_active=3, samples=60)
                data["resources"][window][side] = sampled_services(side)
        for side in c.SIDES:
            for stage in ("warm", "load"):
                stats = data[stage][side] = {}
                for op, count in c.counts(stage).items():
                    stats[op] = {"n": count, "errors": 0, "timeouts": 0, "ops_per_second": 100,
                                 "p50_ms": 8, "p95_ms": 11, "p99_ms": 14}
                    if op == "ci.pipeline":
                        stats[op]["queue_ms"] = {"p95_ms": 2}
    return report, record


class Capacity(unittest.TestCase):
    def setUp(self):
        self.report, self.record = fixture()

    def evaluate(self):
        return c.assess(self.report, self.record, "e" * 64)

    @patch("capacity.subprocess.run")
    def test_recomputes_frozen_input_and_refuses_replaced_bytes_or_report(self, runner):
        with tempfile.TemporaryDirectory() as output:
            root = Path(output)
            source, observations = root / "input.json", root / "supplemental.json"
            executable = root / "trusted-e8"
            executable.touch()
            raw = json.dumps({key: self.report[key] for key in ("run_id", "environment")}).encode()
            source.write_bytes(raw)
            self.record["input_sha256"] = hashlib.sha256(raw).hexdigest()
            observations.write_text(json.dumps(self.record))
            runner.return_value.returncode = 1  # Other E8 requirements can still be open.
            runner.return_value.stdout = json.dumps(self.report)
            self.assertEqual(c.evaluate(source, observations, executable)["status"], "within_profile")
            self.assertEqual(runner.call_args.args[0][0], executable)
            self.assertNotEqual(runner.call_args.args[0][1], source)
            source.write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "digest"):
                c.evaluate(source, observations, executable)
            runner.assert_called_once()
            source.write_bytes(raw)
            runner.return_value.stdout = json.dumps(self.report | {"run_id": "unrelated"})
            with self.assertRaisesRegex(ValueError, "unrelated"):
                c.evaluate(source, observations, executable)

    def test_duplicate_keys_cannot_overwrite_oom(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            json.loads('{"oom":1,"oom":0}', object_pairs_hook=c.unique)

    def test_equal_per_operation_and_window_boundaries(self):
        result = self.evaluate()
        self.assertEqual(result["status"], "within_profile")
        self.assertFalse(result["e8_passed"])
        self.assertEqual(len(result["operations"]), 30)
        self.assertIsNone(result["first_saturation"])
        self.assertEqual(result["recovery"]["downtime"], "met")

    def test_one_slower_operation_is_not_hidden_by_faster_peers_or_first_round(self):
        load = self.report["rounds"]["B"]["load"]["forge"]
        load["git.https.clone"]["p95_ms"] = 11.00001
        load["git.ssh.clone"]["p95_ms"] = 8
        load["ci.pipeline"]["queue_ms"]["p95_ms"] = 2.001
        load["api.history.c4"]["ops_per_second"] = 99.999
        resources = self.report["rounds"]["A"]["resources"]["idle"]["forge"]
        resources["total"]["cpu_ms"] += 10
        resources["services"]["forge"]["cpu_ms"] += 10
        result = self.evaluate()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(set(result["misses"]), {"B.git.https.clone.p95_ms", "B.ci.queue.p95_ms",
                                                "B.api.history.c4.ops_per_second", "A.idle.cpu_ms"})

    def test_missing_processes_and_underreported_totals_are_invalid(self):
        for side in c.SIDES:
            pair = self.report["rounds"]["B"]["resources"]["load"]
            for name in sampled_services(side)["services"]:
                services = pair[side]["services"]
                services["unrelated"] = services.pop(name)
                with self.subTest(side=side, absent=name), self.assertRaises(ValueError):
                    self.evaluate()
                services[name] = services.pop("unrelated")
            for key in c.COUNTERS:
                pair[side]["total"][key] -= 1
                with self.subTest(side=side, understated=key), self.assertRaises(ValueError):
                    self.evaluate()
                pair[side] = sampled_services(side)
            pair[side]["services"]["runner"].update(mean_pss_bytes=0, peak_pss_bytes=0)
            for key in ("mean_pss_bytes", "peak_pss_bytes"):
                pair[side]["total"][key] -= sampled_services(side)["services"]["runner"][key]
            with self.assertRaises(ValueError):
                self.evaluate()
            pair[side] = sampled_services(side)

    def test_sampler_rounding_and_nonconcurrent_peaks(self):
        pair = self.report["rounds"]["A"]["resources"]["idle"]
        for side, row in pair.items():
            # Each service used one tick, and two peaked on different snapshots.
            row["clock_ticks_per_second"] = 128
            for values in row["services"].values():
                values["cpu_ms"] = 1000 // 128
            row["total"]["cpu_ms"] = len(row["services"]) * 1000 // 128
            for name in ("runner", "proxy"):
                row["services"][name]["mean_pss_bytes"] += 1024 // row["samples"]
                row["services"][name]["peak_pss_bytes"] += 1024
            row["total"]["mean_pss_bytes"] += 2048 // row["samples"]
            row["total"]["peak_pss_bytes"] += 1024
        self.assertEqual(self.evaluate()["status"], "within_profile")
        # The total must reflect the raw values even when the displayed service values were rounded.
        for key, delta in (("cpu_ms", -1), ("mean_pss_bytes", -1), ("peak_pss_bytes", 2048)):
            pair["forge"]["total"][key] += delta
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.evaluate()
            pair["forge"]["total"][key] -= delta

    def test_every_additional_service_contributes_to_the_total(self):
        pair = self.report["rounds"]["B"]["resources"]["idle"]
        row = pair["ce"]
        row["services"]["ce-additional"] = row["services"]["runner"].copy()
        with self.assertRaises(ValueError):
            self.evaluate()
        for key in c.COUNTERS:
            row["total"][key] += row["services"]["ce-additional"][key]
        self.assertEqual(self.evaluate()["status"], "within_profile")
        row["clock_ticks_per_second"] *= 2
        with self.assertRaisesRegex(ValueError, "clock frequency"):
            self.evaluate()

    def test_oom_missing_counters_skips_and_unmatched_limits(self):
        for kind in ("oom", "gap", "skip", "limits", "counter", "profile", "samples", "timeout",
                     "budget", "ack", "candidate", "digest", "identity", "duration", "nan", "wrong_install"):
            self.setUp()
            obs = self.record["rounds"]["A"]["load"]
            second = self.report["rounds"]["B"]
            if kind == "oom":
                obs["cgroup"]["oom_kill"] = 1
            if kind == "gap":
                del obs["database"]["forge"]["temp_bytes"]
            if kind == "skip":
                self.report["rounds"]["B"] = None
            if kind == "limits":
                obs["limits"]["ce"]["memory_max"] = "512"
            if kind == "counter":
                del second["resources"]["idle"]["forge"]["total"]["tcp_rx_bytes"]
            if kind == "profile":
                self.report["environment"]["profile"]["projects"] = 2
            if kind == "samples":
                second["warm"]["ce"]["api.history.c4"]["n"] -= 1
            if kind == "timeout":
                second["load"]["forge"]["api.history.c4"]["timeouts"] = 1
            if kind == "budget":
                self.report["budgets"]["B"]["passed"] = False
            if kind == "ack":
                self.record["acknowledgments"]["ce_to_forge"]["rolled_back"] = []
            if kind == "candidate":
                self.record["candidate"]["revision"] = "9" * 40
            if kind == "digest":
                self.record["input_sha256"] = "b" * 64
            if kind == "identity":
                self.report["environment"]["ce"]["revision"] = "b" * 40
            if kind == "duration":
                second["resources"]["load"]["forge"]["elapsed_ms"] += 100
            if kind == "nan":
                second["load"]["forge"]["ci.pipeline"]["p95_ms"] = float("nan")
            if kind == "wrong_install":
                self.record["profile_sha256"] = "0" * 64
            with self.subTest(kind=kind):
                if kind in ("oom", "budget"):
                    self.assertEqual(self.evaluate()["status"], "failed")
                else:
                    with self.assertRaises(ValueError):
                        self.evaluate()

    def test_signals_are_ordered_by_measurement_and_require_offsets(self):
        obs = self.record["rounds"]["A"]["load"]
        obs["cgroup"].update(cpu_throttled=1, memory_high=1)
        with self.assertRaises(ValueError):
            self.evaluate()
        obs["first_ms"] = {"cpu_throttled": 578, "memory_high": 90}
        self.assertEqual(self.evaluate()["first_saturation"],
                         {"round": "A", "window": "load", "signal": "memory_high", "offset_ms": 90})

    def test_downtime_open_without_target_and_failed_above_target(self):
        self.record["target_ms"] = None
        self.assertEqual(self.evaluate()["status"], "open")
        self.record["target_ms"] = 1199
        self.assertEqual(self.evaluate()["recovery"]["downtime"], "missed")
        self.assertEqual(self.evaluate()["status"], "failed")


if __name__ == "__main__":
    unittest.main()
