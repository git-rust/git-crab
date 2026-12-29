"""Offline controls. Neither an exchange nor a measured server result."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
from itertools import product
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import capacity as c
import capacity_table


def sampled_services(side):
    names = ["runner", "proxy", "registry", "tcp"]
    names.extend(["ce-postgresql", "ce-gitaly", "ce-puma", "ce-sidekiq", "ce-nginx",
                  "ce-sshd", "omnibus", "ssh-forward"] if side == "ce" else ["forge", "postgres"])
    size = 120 // len(names)
    services = {name: dict.fromkeys(c.COUNTERS, size) for name in names}
    for values in services.values():
        values.update(mean_pss_bytes=size * 1024, peak_pss_bytes=size * 1024)
    images = sum(66600 + i for i in range(100))
    for key in ("tcp_rx_bytes", "tcp_tx_bytes"):
        services["proxy"][key] = 100 * 65536 + images
        services["registry"][key] = images
    return {"elapsed_ms": 60010, "samples": 61, "clock_ticks_per_second": 100, "services": services,
            "periodic_ms": 60000, "periodic_offsets_ms": list(range(0, 60000, 1000)),
            "total": {key: sum(row[key] for row in services.values()) for key in c.COUNTERS}}


def fixture(*, max_connections=40, run_id="e7aa123456"):
    limits = {"cpu_max": "400000 100000", "memory_max": "8589934592", "cpus": "0-3", "shared": True}
    clients = dict.fromkeys(("git", "lfs", "node", "chromium", "playwright"), "fixture-1")
    clients.update(curl="8.14.1", ssh="OpenSSH_10.0p2", runner="19.6.0", registry="v4.43.0-gitlab", qa={"revision": c.CE, "mode": "upstream_qa",
                   "seed": 20261, "ruby": "3.4", "bundler": "2.6", "chromedriver": "144"})
    env = {"driver_revision": "a" * 40, "limits": limits, "clients": clients, "profile": c.PROFILE["environment"].copy(),
           "forge": {"revision": "b" * 40, "sha256": "c" * 64, "require_ce_assets": True},
           "ce": {"revision": c.CE, "image": c.IMAGE, "version": "19.6.2"}}
    env["profile"]["ui_clients"] = {"affinity": "inherited", "nice_adjustment": 0}
    candidate = {"run_id": run_id, "revision": "b" * 40, "binary_sha256": "c" * 64}
    report = {"run_id": candidate["run_id"], "environment": env, "error": "", "passed": False,
              "transfer_modes": dict.fromkeys(c.DIRECTIONS, "converted"),
              "recovery": {"interval": {"fence_to_reads_ms": 1000, "fence_to_writes_ms": 1200},
                           "verified_manifest_sql_sha256": {k: str(i) * 64 for i, k in enumerate(c.DIRECTIONS, 1)}},
              "exchange": {"checkpoint": {"freeze_and_storage_ms": 300, "fence_start_ms": 3100, "attempt": "a" * 32,
                                          "dump_and_direct_ms": 120, "conversion_ms": 80},
                           "resume": {"driver_revision": env["driver_revision"], "reads_verified_ms": 4100, "writes_verified_ms": 4300, "attempt": "a" * 32,
                                      "conversion_and_restart_ms": 500},
                           "round_b": "completed"}, "rounds": {}, "budgets": {}}
    for name, sha in report["recovery"]["verified_manifest_sql_sha256"].items():
        report["exchange"][name] = {"direct": {"source_sha256": sha}}
    record = c.template()
    record.update(input_sha256="e" * 64, candidate=candidate, target_ms=1200)
    record["host"].update(cpu_model="synthetic", ram_bytes=16 * 1024**3, storage="synthetic NVMe", network="loopback")
    record.update(initial_copy_ms=2000, rollback_ms=700)
    for name in c.DIRECTIONS:
        record["acknowledgments"][name] = {key: ["f" * 64] for key in ("accepted", "recovered", "rolled_back")}
    for label in "AB":
        report["budgets"][label] = {"passed": True, "misses": []}
        data = report["rounds"][label] = {"warm": {}, "load": {}, "resources": {}, "state": {}}
        seed = f"{run_id}-lfs" + ("-b" if label == "B" else "")
        payload = hashlib.shake_256((seed + "\n").encode()).digest(65536)
        for side in c.SIDES:
            lfs = {"passed": True, "statuses": [200, 200], "commit": label.lower() * 40,
                   "content_sha256": hashlib.sha256(payload).hexdigest()}
            data["state"][side] = {"supplemental": {"lfs": lfs}}
        for window in c.WINDOWS:
            observation = record["rounds"][label][window]
            observation["limits"] = {side: limits.copy() for side in c.SIDES}
            observation["cgroup"] = dict.fromkeys(c.CGROUP, 0)
            observation["first_ms"] = {}
            observation.update(elapsed_ms=60010, samples=62)
            data["resources"][window] = {}
            for side in c.SIDES:
                observation["database"][side] = dict.fromkeys(c.DATABASE, 0)
                observation["database"][side].update(max_connections=max_connections, peak_active=3, samples=62)
                data["resources"][window][side] = sampled_services(side)
        for side in c.SIDES:
            for stage in ("warm", "load"):
                stats = data[stage][side] = {}
                for op, count in c.counts(stage).items():
                    stats[op] = {"n": count, "errors": 0, "timeouts": 0, "ops_per_second": 100,
                                 "active_ms": count * 10, "p50_ms": 8, "p95_ms": 11, "p99_ms": 14}
                    if op == "ci.pipeline":
                        stats[op].update(active_ms=count * 8, ops_per_second=125, p95_ms=8, p99_ms=8)
                        stats[op]["queue_ms"] = {"p50_ms": 2, "p95_ms": 2, "p99_ms": 2}
    return report, record


def ci_input(report):
    # The paired E8 executable (mocked here) checks the full operation list.
    source = {key: report[key] for key in ("run_id", "environment", "exchange", "error")}
    source["rounds"] = {}
    pipeline = {"op": "ci.pipeline", "ms": 8, "submit_ms": 1, "ok": True, "bytes": 65536,
                "producer_queue_ms": 0.999, "consumer_queue_ms": 1.001, "queue_ms": 2}
    for label in "AB":
        raw = {}
        source["rounds"][label] = {"raw": raw}
        for side in c.SIDES:
            raw[side] = {
                stage: [{"op": "git.https.clone"}] + [pipeline.copy() for _ in range(c.counts(stage)["ci.pipeline"])]
                for stage in ("warm", "load")
            }
    return source


def client_input(report):
    source = ci_input(report)
    for label in "AB":
        source["rounds"][label]["resources"] = report["rounds"][label]["resources"]
        source["rounds"][label]["state"] = report["rounds"][label]["state"]
    for label, side, stage in product("AB", c.SIDES, ("warm", "load")):
        rows = source["rounds"][label]["raw"][side][stage]
        count = 2 if stage == "warm" else 100
        rows[:0] = [{"op": op, "bytes": size, "ms": 10} for i in range(count)
                    for op, size in (("registry.generic.publish", 65536), ("registry.generic.download", 65536),
                                     ("registry.oci.push", 66600 + i), ("registry.oci.pull", 66600 + i))]
        start = 1_800_000_000_000_000 + (300_000_000 if label == "B" else 0)
        if stage == "load":
            start += 120_000_000
        for i, row in enumerate(rows[:4 * count]):
            row["start_us"] = start + i * 10_000
    return source


class Capacity(unittest.TestCase):
    def setUp(self):
        self.report, self.record = fixture()

    def evaluate(self):
        return c.assess(self.report, self.record, "e" * 64)

    @patch("capacity.subprocess.run")
    def test_public_tables_recompute_both_rounds_and_retain_failures(self, runner):
        self.report["environment"]["clients"]["git"] = self.record["host"]["storage"] = "private|text"
        client_digest = self.evaluate()["clients_sha256"]
        observation = self.record["rounds"]["B"]["load"]
        observation["cgroup"]["cpu_throttled"] = 1
        observation["first_ms"] = {"cpu_throttled": 4500}
        runner.return_value.returncode = 1  # Other E8 requirements are still open.
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source, record = root / "input.json", root / "record.json"
            source.write_text(json.dumps(client_input(self.report)))
            self.record["input_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()

            def export(expected, command=capacity_table.main):
                record.write_text(json.dumps(self.record))
                runner.return_value.stdout = json.dumps(self.report)
                out = io.StringIO()
                args = ["capacity_table.py", "--input", str(source), "--record", str(record), "--evaluator", sys.executable]
                with patch.object(sys, "argv", args), redirect_stdout(out), redirect_stderr(io.StringIO()):
                    self.assertEqual(command(), expected)
                return out.getvalue()

            table = export(0)
            self.assertIn(c.PROFILE["environment"]["cache"], table)
            for secret in ("private|text", self.report["run_id"], "f" * 64, "1" * 64, str(root)):
                self.assertNotIn(secret, table)
            for field in ("a" * 40, client_digest,
                          "within_profile", "E8 evaluation failed", c.PROFILE_SHA, "c" * 64, self.record["input_sha256"],
                          "B load was cpu_throttled at 4500 ms", "freeze_and_storage_ms", "Verified acknowledgments"):
                self.assertIn(field, table)
            rows = [line.strip("| ").split(" | ") for line in table.splitlines() if line.startswith(("| A ", "| B "))]
            ops = [r for r in rows if r[1] in c.counts("load")]
            self.assertCountEqual([tuple(r[:3]) for r in ops], product("AB", c.counts("load"), c.SIDES))
            self.assertEqual(sum(r[1] == "ci.pipeline" and r[-1] == "2" for r in ops), 4)
            resources = [r for r in rows if r[1] in c.WINDOWS]
            self.assertCountEqual([tuple(r[:3]) for r in resources if r[2] in c.SIDES],
                                  list(product("AB", c.WINDOWS, c.SIDES)) * 2)
            self.assertCountEqual([tuple(r[:2]) for r in resources if r[2] not in c.SIDES], product("AB", c.WINDOWS))
            budget = self.report["budgets"]["B"]
            for command in (c.main, capacity_table.main):
                with patch.dict(budget, skipped=False):
                    self.assertIn("within_profile", export(0, command))
                for flag in (True, 0, 1, 0.0, "true", None):
                    with self.subTest(command=command.__module__, flag=flag), patch.dict(budget, skipped=flag):
                        self.assertEqual(export(2, command), "")
            self.record["target_ms"] = None
            self.assertIn("open", export(1))
            self.report["rounds"]["B"]["load"]["forge"]["git.https.clone"]["p95_ms"] = 12
            self.assertIn("B.git.https.clone.p95_ms", export(1))
            source.write_bytes(source.read_bytes() + b" ")
            self.assertEqual(export(2), "")

    def test_profile_preserves_integer_types_and_accepts_browser_affinity(self):
        profile = self.report["environment"]["profile"]
        profile["concurrency"] = {"other": 1, "api": [1, 4]}
        for ui, detail in (({"affinity": "inherited", "nice_adjustment": 0}, "inherited"),
                           ({"affinity": "per_client", "cpus": [3, 0], "nice_adjustment": 10},
                            "CPU 3 to CE and CPU 0 to GitCrab")):
            profile["ui_clients"] = ui
            result = self.evaluate()
            self.assertEqual(result["status"], "within_profile")
            self.assertEqual(result["ui_clients"], ui)
            self.assertIn(detail, capacity_table.markdown(result))
        for changed in ({"concurrency": {"other": True, "api": [1, 4]}},
                        {"concurrency": {"other": 1, "api": [True, 4]}},
                        {"concurrency": {"other": 1, "api": [1.0, 4.0]}},
                        {"git": profile["git"] | {"commits": 64.0}}, {"projects": 4.0}):
            with self.subTest(changed=changed), patch.dict(profile, changed), self.assertRaisesRegex(
                ValueError, "different workload"
            ):
                self.evaluate()

    def test_reject_invalid_browser_scheduling(self):
        profile = self.report["environment"]["profile"]
        del profile["ui_clients"]
        with self.assertRaisesRegex(ValueError, "browser"):
            self.evaluate()
        pinned = {"affinity": "per_client", "cpus": [0, 1], "nice_adjustment": 10}
        invalid = [None, {}, {"affinity": "inherited", "nice_adjustment": False},
                   pinned | {"affinity": "inherited"}, pinned | {"nice_adjustment": 10.0},
                   pinned | {"nice_adjustment": 0}, pinned | {"note": "private"}]
        for cpus in ([0], [0, 1, 2], [0, 0], [-1, 0], [0, 4], [False, 1], [0, 1.0], "0,1"):
            invalid.append(pinned | {"cpus": cpus})
        for ui in invalid:
            profile["ui_clients"] = ui
            with self.subTest(ui=ui), self.assertRaisesRegex(ValueError, "browser"):
                self.evaluate()
        profile["ui_clients"] = pinned
        data = json.loads(json.dumps(client_input(self.report)))
        data["environment"]["profile"]["ui_clients"]["cpus"] = [False, True]
        with self.assertRaisesRegex(ValueError, "browser"):
            c.assess_input(data, self.report, self.record, "e" * 64)

    @patch("capacity.subprocess.run")
    def test_recomputes_frozen_input_and_refuses_replaced_bytes_or_report(self, runner):
        with tempfile.TemporaryDirectory() as output:
            root = Path(output)
            source, observations = root / "input.json", root / "supplemental.json"
            executable = root / "trusted-e8"
            executable.touch()
            raw = json.dumps(client_input(self.report)).encode()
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
            exchange = self.report["exchange"]
            for changed in ({"run_id": "unrelated"}, {"error": "interrupted"},
                            {"exchange": exchange | {"round_b": "interrupted"}}):
                runner.return_value.stdout = json.dumps(self.report | changed)
                with self.subTest(field=next(iter(changed))), self.assertRaisesRegex(ValueError, "unrelated"):
                    c.evaluate(source, observations, executable)

            data = client_input(self.report)
            data["rounds"]["B"]["raw"]["forge"]["load"][-1]["queue_ms"] = 0
            raw = json.dumps(data).encode()
            source.write_bytes(raw)
            self.record["input_sha256"] = hashlib.sha256(raw).hexdigest()
            observations.write_text(json.dumps(self.record))
            runner.return_value.stdout = json.dumps(self.report)
            with self.assertRaisesRegex(ValueError, "inconsistent CI queue"):
                c.evaluate(source, observations, executable)

            data = client_input(self.report)
            # Matching undersized requests on both sides still violate the profile.
            for side in c.SIDES:
                data["rounds"]["B"]["raw"][side]["load"][0]["bytes"] -= 1
            raw = json.dumps(data).encode()
            source.write_bytes(raw)
            self.record["input_sha256"] = hashlib.sha256(raw).hexdigest()
            observations.write_text(json.dumps(self.record))
            with self.assertRaisesRegex(ValueError, "generic package"):
                c.evaluate(source, observations, executable)

    def test_evaluator_resources_must_match_the_input_window(self):
        data = json.loads(json.dumps(client_input(self.report), sort_keys=True))
        row = self.report["rounds"]["B"]["resources"]["load"]["forge"]
        # E8 adds this derived field to the original counters.
        row["total"]["cpu_seconds"] = row["total"]["cpu_ms"] / 1000
        self.assertEqual(c.assess_input(data, self.report, self.record, "e" * 64)["status"], "within_profile")

        for value in (False, 0.0):
            data["rounds"]["A"]["resources"]["idle"]["ce"]["periodic_offsets_ms"][0] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "A.idle.ce"):
                c.assess_input(data, self.report, self.record, "e" * 64)
        data["rounds"]["A"]["resources"]["idle"]["ce"]["periodic_offsets_ms"][0] = 0

        # Reusing A's counters in B would conceal the post-transfer CPU regression.
        actual = data["rounds"]["B"]["resources"]["load"]["forge"]
        actual["services"]["forge"]["cpu_ms"] += 10
        actual["total"]["cpu_ms"] += 10
        with self.assertRaisesRegex(ValueError, "B.load.forge"):
            c.assess_input(data, self.report, self.record, "e" * 64)
        self.report["rounds"]["B"]["resources"]["load"]["forge"] = actual
        result = c.assess_input(data, self.report, self.record, "e" * 64)
        self.assertEqual(result["misses"], ["B.load.cpu_ms"])

    def test_capacity_requires_the_same_driver_and_recorded_transport_clients(self):
        env = self.report["environment"]
        resume = self.report["exchange"]["resume"]
        for driver, resumed in ((None, None), ("bad", "bad"), ("a" * 40, "b" * 40)):
            with (self.subTest(driver=driver, resumed=resumed), patch.dict(env, driver_revision=driver),
                  patch.dict(resume, driver_revision=resumed), self.assertRaises(ValueError)):
                self.evaluate()
        with patch.dict(env), patch.dict(resume), self.assertRaises(ValueError):
            del env["driver_revision"], resume["driver_revision"]
            self.evaluate()
        clients = env["clients"]
        for key in ("curl", "ssh"):
            with patch.dict(clients), self.assertRaises(ValueError):
                del clients[key]
                self.evaluate()
            for value in (None, True, "", " ", "8.0\nprivate", "curl 8.14.1", "OpenSSH_"):
                with (self.subTest(key=key, value=value), patch.dict(clients, {key: value}),
                      self.assertRaises(ValueError)):
                    self.evaluate()
        summary = self.evaluate()
        self.assertEqual(summary["driver_revision"], env["driver_revision"])
        expected = hashlib.sha256(json.dumps(clients, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(summary["clients_sha256"], expected)
        with patch.dict(clients, curl="8.15.0-DEV"):
            self.assertNotEqual(self.evaluate()["clients_sha256"], expected)

    def test_recovery_must_match_the_completed_checkpoint_and_resume(self):
        exchange = self.report["exchange"]
        resume = exchange["resume"]
        for change in ({"round_b": "interrupted"},
                       {"ce_to_forge": exchange["forge_to_ce"], "forge_to_ce": exchange["ce_to_forge"]},
                       {"resume": resume | {"attempt": "b" * 32}},
                       {"resume": resume | {"reads_verified_ms": 4101}},
                       {"resume": resume | {"writes_verified_ms": 10_000}}):
            self.report["exchange"] = exchange | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.evaluate()

    def test_verified_reads_must_follow_all_transfer_phases(self):
        exchange = self.report["exchange"]
        # At the boundary the four phases exactly fill the first 1000 ms.
        self.assertEqual(self.evaluate()["recovery"]["downtime"], "met")
        for section, key in (("checkpoint", "freeze_and_storage_ms"), ("checkpoint", "dump_and_direct_ms"),
                             ("checkpoint", "conversion_ms"), ("resume", "conversion_and_restart_ms")):
            row = exchange[section]
            # One extra clock tick still fits the 1200 ms write interval.
            for duration in (row[key] + 10, 0, False, None, 1.0):
                with (self.subTest(key=key, duration=duration), patch.dict(row, {key: duration}),
                      self.assertRaises(ValueError)):
                    self.evaluate()

    def test_one_sql_dump_cannot_prove_both_origins(self):
        manifests = self.report["recovery"]["verified_manifest_sql_sha256"]
        manifests["forge_to_ce"] = manifests["ce_to_forge"]
        self.report["exchange"]["forge_to_ce"]["direct"]["source_sha256"] = manifests["ce_to_forge"]
        with self.assertRaisesRegex(ValueError, "same SQL dump"):
            self.evaluate()

    def test_lfs_replay_requires_the_new_profile_payload_on_both_sides(self):
        # Match lfs.sh, including the newline from Bash's here-string.
        size = c.PROFILE["fixture"]["lfs_new_bytes_per_round"]
        seeds = [f"{self.report['run_id']}-lfs{suffix}\n".encode() for suffix in ("", "-b")]
        self.assertEqual(self.evaluate()["status"], "within_profile")
        for seed, count in ((seeds[0], size), (seeds[1], size - 1)):
            wrong = hashlib.sha256(hashlib.shake_256(seed).digest(count)).hexdigest()
            for side in c.SIDES:
                self.report["rounds"]["B"]["state"][side]["supplemental"]["lfs"]["content_sha256"] = wrong
            with self.subTest(seed=seed, count=count), self.assertRaises(ValueError):
                self.evaluate()

    def test_valid_replay_cannot_replace_missing_or_wrong_lfs_evidence(self):
        data = json.loads(json.dumps(client_input(self.report)))
        for label, side in product("AB", c.SIDES):
            for source in (data, self.report):
                row = source["rounds"][label]["state"][side]["supplemental"]["lfs"]
                for change in ({}, row | {"passed": False}, row | {"content_sha256": "0" * 64}):
                    with self.subTest(label=label, side=side, raw=source is data, change=change), \
                            patch.dict(row, change, clear=True), self.assertRaisesRegex(ValueError, "LFS"):
                        c.assess_input(data, self.report, self.record, "e" * 64)

    def test_each_generic_package_has_the_profile_payload(self):
        data = client_input(self.report)
        for label, side, stage in product("AB", c.SIDES, ("warm", "load")):
            rows = data["rounds"][label]["raw"][side][stage]
            for row in rows[:2]:
                for size in (65535, 65537, 65536.0, None):
                    row["bytes"] = size
                    with self.subTest(label=label, side=side, stage=stage, op=row["op"], size=size):
                        with self.assertRaisesRegex(ValueError, "generic package"):
                            c.check_registry(data)
                row["bytes"] = 65536
        c.check_registry(data)

    def test_oci_push_and_pull_must_match_even_when_both_sides_agree(self):
        for label, stage in product("AB", ("warm", "load")):
            data = client_input(self.report)
            for side in c.SIDES:
                # Break only the first pull. The paired servers still report identical series.
                data["rounds"][label]["raw"][side][stage][3]["bytes"] -= 1
            with self.subTest(label=label, stage=stage), self.assertRaisesRegex(ValueError, "OCI"):
                c.check_registry(data)

    def test_each_oci_image_needs_two_ordered_byte_counts_on_both_sides(self):
        for invalid in ("missing", "reversed", "different", None, True, 0, -1, 66600.0):
            data = client_input(self.report)
            rows = data["rounds"]["B"]["raw"]["forge"]["warm"]
            if invalid == "missing":
                del rows[2:4]
            elif invalid == "reversed":
                rows[2], rows[3] = rows[3], rows[2]
            elif invalid == "different":
                rows[2]["bytes"] = rows[3]["bytes"] = 66601
            else:
                for side in c.SIDES:
                    pair = data["rounds"]["B"]["raw"][side]["warm"][2:4]
                    pair[0]["bytes"] = pair[1]["bytes"] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "OCI"):
                c.check_registry(data)

    def test_load_counters_include_the_exact_image_bytes_on_each_network_hop(self):
        source = client_input(self.report)
        c.check_registry(source)
        for label, side, service, key in product("AB", c.SIDES, ("registry", "proxy"), ("tcp_rx_bytes", "tcp_tx_bytes")):
            row = source["rounds"][label]["resources"]["load"][side]
            # Keep the service sum correct. A byte on another service cannot replace the missing transfer.
            row["services"][service][key] -= 1
            row["services"]["runner"][key] += 1
            with self.subTest(label=label, side=side, service=service, key=key):
                with self.assertRaisesRegex(ValueError, service):
                    c.check_registry(source)
            row["services"][service][key] += 1
            row["services"]["runner"][key] -= 1
        # A larger tag on both sides raises the minimum without changing the configured workload.
        for side in c.SIDES:
            for image in source["rounds"]["B"]["raw"][side]["load"][2:4]:
                image["bytes"] += 1
        with self.assertRaises(ValueError):
            c.check_registry(source)

    def test_raw_ci_samples_must_include_both_queue_times(self):
        for label in "AB":
            for side in c.SIDES:
                for stage in ("warm", "load"):
                    data = ci_input(self.report)
                    samples = data["rounds"][label]["raw"][side][stage]
                    # In a timed series one low value does not change any reported percentile.
                    samples[-1]["queue_ms"] = 0
                    with self.subTest(label=label, side=side, stage=stage), self.assertRaises(ValueError):
                        c.check_queues(data, self.report)
        for key, value in (("queue_ms", None), ("consumer_queue_ms", -1), ("producer_queue_ms", True),
                           ("queue_ms", 2.0001), ("submit_ms", 9), ("ms", 60000), ("ok", False)):
            data = ci_input(self.report)
            data["rounds"]["B"]["raw"]["forge"]["load"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                c.check_queues(data, self.report)
        for key in ("queue_ms", "producer_queue_ms", "consumer_queue_ms"):
            data = ci_input(self.report)
            del data["rounds"]["A"]["raw"]["ce"]["warm"][1][key]
            with self.subTest(absent=key), self.assertRaises(ValueError):
                c.check_queues(data, self.report)
        data = ci_input(self.report)
        rows = data["rounds"]["B"]["raw"]["forge"]["load"]
        rows.pop()
        with self.assertRaises(ValueError):
            c.check_queues(data, self.report)

    def test_every_pipeline_must_use_the_profile_payload(self):
        for label in "AB":
            for side in c.SIDES:
                for stage in ("warm", "load"):
                    data = ci_input(self.report)
                    row = data["rounds"][label]["raw"][side][stage][-1]
                    del row["bytes"]
                    with self.subTest(label=label, side=side, stage=stage), self.assertRaises(ValueError):
                        c.check_queues(data, self.report)
        size = c.PROFILE["fixture"]["ci_payload_bytes"]
        for value in (0, size - 1, size + 1, float(size), str(size), True, None):
            row["bytes"] = value
            with self.subTest(size=value), self.assertRaises(ValueError):
                c.check_queues(data, self.report)
        row["bytes"] = size
        c.check_queues(data, self.report)

    def test_sequential_job_queues_fit_inside_the_measured_pipeline(self):
        data = ci_input(self.report)
        row = data["rounds"]["B"]["raw"]["forge"]["load"][-1]
        queue = self.report["rounds"]["B"]["load"]["forge"]["ci.pipeline"]["queue_ms"]
        # One outlier changes p99 but leaves the timed p95 unchanged.
        row.update(producer_queue_ms=4, consumer_queue_ms=4, queue_ms=8)
        queue["p99_ms"] = 8
        c.check_queues(data, self.report)
        row.update(producer_queue_ms=4.001, queue_ms=8.001)
        queue["p99_ms"] = 8.001
        with self.assertRaisesRegex(ValueError, "queue exceeds pipeline"):
            c.check_queues(data, self.report)

    def test_raw_queue_nearest_rank_per_side_and_round(self):
        data = ci_input(self.report)
        rows = data["rounds"]["B"]["raw"]["forge"]["load"]
        rows[1].update(consumer_queue_ms=0, producer_queue_ms=0, queue_ms=0)
        rows[-1].update(consumer_queue_ms=1.002, queue_ms=2.001)
        with self.assertRaises(ValueError):
            c.check_queues(data, self.report)
        self.report["rounds"]["B"]["load"]["forge"]["ci.pipeline"]["queue_ms"]["p99_ms"] = 2.001
        c.check_queues(data, self.report)
        self.assertEqual(self.evaluate()["status"], "within_profile")
        rows[-2].update(consumer_queue_ms=1.002, queue_ms=2.001)
        self.report["rounds"]["B"]["load"]["forge"]["ci.pipeline"]["queue_ms"]["p95_ms"] = 2.001
        c.check_queues(data, self.report)
        self.assertIn("B.ci.queue.p95_ms", self.evaluate()["misses"])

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

    def test_v1_operation_inventory(self):
        # The synthetic report and evaluator both derive their counts from the profile.
        expected = {
            "git": ["git.https.clone", "git.https.push", "git.ssh.clone", "git.ssh.push"],
            "api": ["api.history.c1", "api.history.c4"],
            "registry": ["registry.generic.publish", "registry.generic.download", "registry.oci.push", "registry.oci.pull"],
            "ui": ["ui.issue.denied", "ui.issue.open", "ui.issue.close", "ui.issue.reopen"],
            "ci": ["ci.pipeline"],
        }
        groups = c.PROFILE["operations"]
        self.assertEqual(groups.keys(), expected.keys())
        for group, operations in expected.items():
            self.assertCountEqual(groups[group], operations)

    def test_each_timed_budget_rejects_one_representable_step(self):
        for label in "AB":
            load = self.report["rounds"][label]["load"]["forge"]
            for op, row in [*load.items(), ("ci.queue", load["ci.pipeline"]["queue_ms"])]:
                slower = math.nextafter(row["p95_ms"], math.inf)
                with self.subTest(label=label, op=op), patch.dict(row, p95_ms=slower, p99_ms=max(row["p99_ms"], slower)):
                    self.assertEqual(self.evaluate()["misses"], [f"{label}.{op}.p95_ms"])
                if op != "ci.queue":
                    rate = math.nextafter(row["ops_per_second"], 0)
                    with self.subTest(label=label, op=op), patch.dict(row, ops_per_second=rate):
                        self.assertEqual(self.evaluate()["misses"], [f"{label}.{op}.ops_per_second"])

    def test_each_resource_budget_rejects_one_sampling_step(self):
        for label, window in product("AB", c.WINDOWS):
            pair = self.report["rounds"][label]["resources"][window]
            forge = pair["forge"]
            # One CPU tick, one KiB peak or one extra KiB in a single poll.
            for key, step in (("cpu_ms", 1000 // forge["clock_ticks_per_second"]),
                              ("peak_pss_bytes", 1024), ("mean_pss_bytes", 1024 // forge["samples"])):
                if key == "mean_pss_bytes":
                    # Give both sides identical headroom to isolate the mean.
                    for side, name in (("ce", "ce-puma"), ("forge", "forge")):
                        pair[side]["total"]["peak_pss_bytes"] += 1024
                        pair[side]["services"][name]["peak_pss_bytes"] += 1024
                service = forge["services"]["forge"]
                total = forge["total"]
                with (self.subTest(label=label, window=window, key=key),
                      patch.dict(total, {key: total[key] + step}), patch.dict(service, {key: service[key] + step})):
                    self.assertEqual(self.evaluate()["misses"], [f"{label}.{window}.{key}"])

    def test_a_single_oom_or_deadlock_fails_each_window(self):
        for label, window in product("AB", c.WINDOWS):
            obs = self.record["rounds"][label][window]
            for key in ("oom", "oom_kill"):
                with self.subTest(key=key), patch.dict(obs["cgroup"], {key: 1}):
                    self.assertEqual(self.evaluate()["misses"], [f"{label}.{window}.oom"])
            for side in c.SIDES:
                with self.subTest(side=side), patch.dict(obs["database"][side], deadlocks=1):
                    self.assertEqual(self.evaluate()["misses"], [f"{label}.{window}.{side}.deadlocks"])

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

    def test_load_proxy_must_cover_published_and_downloaded_packages(self):
        minimum = 100 * 65536
        for label, side, window, key in product("AB", c.SIDES, c.WINDOWS, ("tcp_rx_bytes", "tcp_tx_bytes")):
            row = self.report["rounds"][label]["resources"][window][side]
            proxy = row["services"]["proxy"]
            for count in (0, minimum - 1, minimum):
                row["total"][key] += count - proxy[key]
                proxy[key] = count
                with self.subTest(label=label, side=side, key=key, window=window, count=count):
                    if window == "load" and count < minimum:
                        with self.assertRaisesRegex(ValueError, "proxy"):
                            self.evaluate()
                    else:
                        self.assertEqual(self.evaluate()["status"], "within_profile")

    def test_one_pss_peak_must_fit_the_sum_of_all_samples(self):
        row = self.report["rounds"]["B"]["resources"]["load"]["ce"]
        runner = row["services"]["runner"]
        # A single nonzero sample. E7 truncates the average to whole bytes.
        original = runner["peak_pss_bytes"]
        peak = original * row["samples"] + 1024
        runner["peak_pss_bytes"] = peak
        runner["mean_pss_bytes"] = peak // row["samples"]
        row["total"]["peak_pss_bytes"] += peak - original
        row["total"]["mean_pss_bytes"] += runner["mean_pss_bytes"] - original
        self.assertEqual(self.evaluate()["status"], "within_profile")
        # Raising both peaks preserves their relationship but violates the mean.
        runner["peak_pss_bytes"] += 1024
        row["total"]["peak_pss_bytes"] += 1024
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_simultaneous_peak_includes_constant_services(self):
        row = self.report["rounds"]["B"]["resources"]["load"]["forge"]
        # Runner uses one extra KiB on the first poll and one less on the last.
        # Every other service has equal mean and peak, so none can offset the spike.
        row["services"]["runner"]["peak_pss_bytes"] += 1024
        with self.assertRaisesRegex(ValueError, "inconsistent simultaneous PSS peak"):
            self.evaluate()
        row["total"]["peak_pss_bytes"] += 1024
        self.assertEqual(self.evaluate()["misses"], ["B.load.peak_pss_bytes"])

    def test_long_pss_window_cannot_hide_a_regression_in_constant_services(self):
        pair = self.report["rounds"]["B"]["resources"]["load"]
        obs = self.record["rounds"]["B"]["load"]
        obs.update(elapsed_ms=1024510, samples=1026)
        # In 1025 snapshots just the runner peaks by 1 KiB, once on CE,
        # twice on Forge. E7 floors these mean increases to 0 and 1 byte.
        for side, extra in (("ce", 0), ("forge", 1)):
            row = pair[side]
            row.update(samples=1025, elapsed_ms=obs["elapsed_ms"], periodic_ms=1024000,
                       periodic_offsets_ms=list(range(0, 1024000, 1000)))
            obs["database"][side]["samples"] = obs["samples"]
            for values in (row["services"]["runner"], row["total"]):
                values["peak_pss_bytes"] += 1024
                values["mean_pss_bytes"] += extra
        self.assertEqual(self.evaluate()["misses"], ["B.load.mean_pss_bytes"])
        # No other service can round down from above its own peak.
        pair["ce"]["total"]["mean_pss_bytes"] += 1
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_sampler_rounding_and_nonconcurrent_peaks(self):
        # Each service used one tick on the same host across all windows.
        for label, window, side in product("AB", c.WINDOWS, c.SIDES):
            row = self.report["rounds"][label]["resources"][window][side]
            row["clock_ticks_per_second"] = 128
            for values in row["services"].values():
                values["cpu_ms"] = 1000 // 128
            row["total"]["cpu_ms"] = len(row["services"]) * 1000 // 128
        # Two services peaked on different snapshots.
        pair = self.report["rounds"]["A"]["resources"]["idle"]
        for row in pair.values():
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

    def test_exact_observer_slots_and_database_cadence(self):
        for label in "AB":
            for window in c.WINDOWS:
                obs = self.record["rounds"][label][window]
                # Exactly 60 seconds has both boundaries and 59 internal slots.
                obs.update(elapsed_ms=60000, samples=61)
                for side in c.SIDES:
                    obs["database"][side]["samples"] = 61
                self.assertEqual(self.evaluate()["status"], "within_profile")
                for elapsed, samples in ((60000, 2), (60000, 62), (60001, 61), (60110, 62), (None, 61)):
                    obs.update(elapsed_ms=elapsed, samples=samples)
                    for side in c.SIDES:
                        obs["database"][side]["samples"] = samples
                    with self.subTest(label=label, window=window, elapsed=elapsed, count=samples):
                        with self.assertRaises(ValueError):
                            self.evaluate()
                obs.update(elapsed_ms=60000, samples=61)
                obs["cgroup"]["lost_samples"] = 1
                with self.assertRaises(ValueError):
                    self.evaluate()
                obs["cgroup"]["lost_samples"] = 0
                obs["cgroup"]["memory_high"] = 1
                obs["first_ms"] = {"memory_high": 60001}
                with self.assertRaisesRegex(ValueError, "outside observation window"):
                    self.evaluate()
                obs["first_ms"]["memory_high"] = 60000
                self.assertEqual(self.evaluate()["status"], "within_profile")
                for side in c.SIDES:
                    db = obs["database"][side]
                    for key, value in (("samples", 60), ("samples", 62), ("blocked_samples", 62), ("lost_samples", 1)):
                        old, db[key] = db[key], value
                        with self.subTest(side=side, field=key, value=value), self.assertRaises(ValueError):
                            self.evaluate()
                        db[key] = old

    def test_database_connection_limit_is_stable_within_each_round(self):
        for label, side in product("AB", c.SIDES):
            windows = self.record["rounds"][label]
            # Raising the load limit alone would hide a full database at 40 clients.
            windows["load"]["database"][side].update(peak_active=40, max_connections=41)
            with self.subTest(label=label, side=side), self.assertRaisesRegex(ValueError, "max_connections"):
                self.evaluate()
            windows["idle"]["database"][side]["max_connections"] = 41
            self.assertEqual(self.evaluate()["status"], "within_profile")

    def test_database_activity_accounts_for_the_observer_and_blocked_clients(self):
        obs = self.record["rounds"]["B"]["load"]
        db = obs["database"]["ce"]
        for includes_observer in (True, False):
            obs["database_includes_observer"] = includes_observer
            db.update(peak_active=int(includes_observer), blocked_samples=0)
            self.assertEqual(self.evaluate()["status"], "within_profile")
            db["blocked_samples"] = 1
            with self.assertRaisesRegex(ValueError, "database sampling"):
                self.evaluate()
            db["peak_active"] += 1
            db["blocked_samples"] = db["samples"]
            self.assertEqual(self.evaluate()["status"], "within_profile")
        for value in (None, 0, 1, "false"):
            obs["database_includes_observer"] = value
            with self.subTest(mode=value), self.assertRaises(ValueError):
                self.evaluate()
        del obs["database_includes_observer"]
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_process_samples_cover_idle_and_serial_timed_work(self):
        for side in c.SIDES:
            data = self.report["rounds"]["B"]
            for window in c.WINDOWS:
                row = data["resources"][window][side]
                for count in (2, 63):
                    row["samples"] = count
                    with self.subTest(window=window, side=side, count=count), self.assertRaises(ValueError):
                        self.evaluate()
                row["samples"] = 61
            op = data["load"][side]["api.history.c4"]
            active, op["active_ms"] = op["active_ms"], 60000
            with self.assertRaises(ValueError):
                self.evaluate()
            op["active_ms"] = active

    def test_load_window_truncates_only_after_all_families(self):
        data = self.report["rounds"]["B"]
        # CE finishes Git last and Forge finishes UI last. The two waits
        # add 1.5 ms to the fixture's 7360 ms before truncating to whole ms.
        data["load"]["ce"]["git.https.clone"]["active_ms"] += 0.75
        data["load"]["forge"]["ui.issue.open"]["active_ms"] += 0.75
        for row in data["resources"]["load"].values():
            row.update(periodic_ms=7361, periodic_offsets_ms=list(range(0, 8000, 1000)), samples=9)
        self.assertEqual(self.evaluate()["status"], "within_profile")
        for side in c.SIDES:
            with self.subTest(side=side), patch.dict(data["resources"]["load"][side], periodic_ms=7360):
                with self.assertRaisesRegex(ValueError, "incomplete process window"):
                    self.evaluate()

    def test_periodic_slots_include_setup_and_exclude_the_final_barrier(self):
        resources = self.report["rounds"]["B"]["resources"]
        for window in c.WINDOWS:
            for side in c.SIDES:
                row = resources[window][side]
                # Each total is still plausible. A missing slot during setup
                # cannot be covered by a second poll in the following slot.
                for bad in (11000, 9999, 10_000.0, True, None):
                    row["periodic_offsets_ms"][10] = bad
                    with self.subTest(window=window, side=side, bad=bad), self.assertRaises(ValueError):
                        self.evaluate()
                row["periodic_offsets_ms"][10] = 10007
                self.assertEqual(self.evaluate()["status"], "within_profile")
                for field in ("periodic_ms", "periodic_offsets_ms"):
                    old = row.pop(field)
                    with self.subTest(missing=field), self.assertRaises(ValueError):
                        self.evaluate()
                    row[field] = old
                # The last second is entirely missing despite enough snapshots
                # to cover just the reported operation durations under load.
                row["periodic_offsets_ms"].pop()
                row["samples"] -= 1
                with self.assertRaises(ValueError):
                    self.evaluate()
                resources[window][side] = sampled_services(side)
        obs = self.record["rounds"]["B"]["load"]
        obs.update(elapsed_ms=62100, samples=64)
        for side in c.SIDES:
            obs["database"][side]["samples"] = 64
            resources["load"][side].update(elapsed_ms=62100, periodic_ms=60025)
        # A long final barrier adds one boundary sample, no periodic polls.
        self.assertEqual(self.evaluate()["status"], "within_profile")
        row = resources["load"]["forge"]
        row["periodic_offsets_ms"].append(60022)
        row["samples"] += 1
        self.assertEqual(self.evaluate()["status"], "within_profile")
        for bad in (60021, 62100, 62101, None, 60025.0):
            row["periodic_ms"] = bad
            with self.subTest(stop=bad), self.assertRaises(ValueError):
                self.evaluate()

    def test_load_elapsed_minimum_is_independent_of_active_time(self):
        for label, side in product("AB", c.SIDES):
            process = self.report["rounds"][label]["resources"]["load"][side]
            with patch.dict(process, periodic_ms=59400, elapsed_ms=60000):
                self.assertEqual(self.evaluate()["status"], "within_profile")
                process["elapsed_ms"] -= 1
                with self.assertRaisesRegex(ValueError, "invalid counter"):
                    self.evaluate()

    def test_load_window_must_cover_the_slowest_side_of_each_family(self):
        # Each side separately fits in one minute. The driver waits for
        # both Git clients before starting the API clients.
        load = self.report["rounds"]["A"]["load"]
        load["ce"]["git.https.clone"]["active_ms"] = 30000
        load["forge"]["api.history.c4"]["active_ms"] = 30000
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_load_window_covers_each_paired_registry_step(self):
        # Per-side totals and percentiles do not change when slow releases
        # alternate. The two clients wait for each other before every step.
        for label, slow, alternate in product("AB", (135, 145, 200), (False, True)):
            report, record = fixture()
            source = client_input(report)
            for side in c.SIDES:
                rows = source["rounds"][label]["raw"][side]["load"]
                start = rows[0]["start_us"]
                for i, row in enumerate(r for r in rows if r["op"].startswith("registry.")):
                    late = bool((i // 4) % 2) != (alternate and side == "forge")
                    row["ms"] = slow if late else 50
                    row["start_us"] = start
                    start += (slow if alternate else row["ms"]) * 1000
                for op in c.PROFILE["operations"]["registry"]:
                    metric = report["rounds"][label]["load"][side][op]
                    active = 50 * (slow + 50)
                    metric.update(active_ms=active, ops_per_second=100000 / active,
                                  p50_ms=50, p95_ms=slow, p99_ms=slow)
            with self.subTest(label=label, slow=slow, alternate=alternate):
                if alternate and slow >= 145:
                    # 58 or 80 seconds of registry work plus the other families.
                    with self.assertRaisesRegex(ValueError, "incomplete process window"):
                        c.assess_input(source, report, record, "e" * 64)
                else:
                    result = c.assess_input(source, report, record, "e" * 64)
                    self.assertEqual(result["status"], "within_profile")

    def test_paired_registry_requires_ordered_samples_and_durations(self):
        for stage, invalid in product(("warm", "load"), (None, True, -1, "reordered")):
            data = client_input(self.report)
            rows = data["rounds"]["B"]["raw"]["forge"][stage]
            if invalid == "reordered":
                rows[0], rows[1] = rows[1], rows[0]
            else:
                rows[0]["ms"] = invalid
            with self.subTest(stage=stage, invalid=invalid), self.assertRaises(ValueError):
                c.assess_input(data, self.report, self.record, "e" * 64)

    def test_registry_clients_wait_for_both_previous_finishes(self):
        for label, stage, side in product("AB", ("warm", "load"), c.SIDES):
            data = client_input(self.report)
            rows = data["rounds"][label]["raw"][side][stage]
            # This client's first request is shorter. Its download would fit
            # its own timeline but starts one microsecond before the peer finishes.
            rows[0]["ms"] = 9.999
            rows[1]["start_us"] -= 1
            with self.subTest(label=label, stage=stage, side=side), self.assertRaisesRegex(ValueError, "overlap"):
                c.check_registry(data)
            rows[1]["start_us"] += 1
            c.check_registry(data)

    def test_registry_load_cannot_overlap_warmup(self):
        for label in "AB":
            data = client_input(self.report)
            # Preserve durations, client skew and all barriers within each series.
            for raw in data["rounds"][label]["raw"].values():
                last = next(row for row in reversed(raw["warm"]) if row["op"].startswith("registry."))
                shift = raw["load"][0]["start_us"] - last["start_us"] - c.micros(last["ms"]) + 1
                for row in raw["load"]:
                    if row["op"].startswith("registry."):
                        row["start_us"] -= shift
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "overlap"):
                c.assess_input(data, self.report, self.record, "e" * 64)

    def test_registry_timestamps_use_whole_microseconds(self):
        data = client_input(self.report)
        row = data["rounds"]["A"]["raw"]["ce"]["warm"][0]
        for key, bad in (("start_us", 0), ("start_us", True), ("start_us", None),
                         ("start_us", float(row["start_us"])), ("ms", 0), ("ms", 0.0001)):
            with self.subTest(key=key, bad=bad), patch.dict(row, {key: bad}), self.assertRaises(ValueError):
                c.check_registry(data)

    def test_registry_span_uses_the_earliest_start_and_latest_finish(self):
        data = client_input(self.report)
        raw = data["rounds"]["A"]["raw"]
        raw["ce"]["load"][0]["start_us"] -= 1
        last = next(row for row in reversed(raw["forge"]["load"]) if row["op"].startswith("registry."))
        last["start_us"] += 1
        self.assertEqual(c.check_registry(data), {"A": 4000.002, "B": 4000})

    def test_registry_waits_count_toward_the_load_window_only(self):
        data = client_input(self.report)
        for stage in ("warm", "load"):
            for side in c.SIDES:
                rows = data["rounds"]["B"]["raw"][side][stage]
                last = next(row for row in reversed(rows) if row["op"].startswith("registry."))
                last["start_us"] += 60_000_000
            if stage == "warm":
                c.assess_input(data, self.report, self.record, "e" * 64)
            else:
                with self.assertRaisesRegex(ValueError, "incomplete process window"):
                    c.assess_input(data, self.report, self.record, "e" * 64)

    def test_signals_are_ordered_by_measurement_and_require_offsets(self):
        obs = self.record["rounds"]["A"]["load"]
        obs["cgroup"].update(cpu_throttled=1, memory_high=1)
        with self.assertRaises(ValueError):
            self.evaluate()
        obs["first_ms"] = {"cpu_throttled": 578, "memory_high": 90}
        self.assertEqual(self.evaluate()["first_saturation"],
                         {"round": "A", "window": "load", "signal": "memory_high", "offset_ms": 90})
        later = self.record["rounds"]["B"]["idle"]
        later["cgroup"]["cpu_throttled"] = 1
        later["first_ms"] = {"cpu_throttled": 30}
        # Offsets are relative to each window. A.load precedes B.idle.
        self.assertEqual(self.evaluate()["first_saturation"]["round"], "A")
        later["first_ms"]["cpu_throttled"] = later["elapsed_ms"] + 1
        with self.assertRaisesRegex(ValueError, "signal outside observation window"):
            self.evaluate()

    def test_downtime_open_without_target_and_failed_above_target(self):
        self.record["target_ms"] = None
        self.assertEqual(self.evaluate()["status"], "open")
        self.record["target_ms"] = 1199
        self.assertEqual(self.evaluate()["recovery"]["downtime"], "missed")
        self.assertEqual(self.evaluate()["status"], "failed")


if __name__ == "__main__":
    unittest.main()
