"""Reproduce the two conversion directions independently of DB Swap and D07."""
from copy import deepcopy
import csv
import unittest

import conversion_stages as stages
import ledger
import test_conversion_stages
import test_joined_report

# Independent OpenSSL fixtures from tools/e7/ci.sh and tools/e7/registry.sh.
ARTIFACT_A = "72d34aca050542b7db2b4530073380bd2e213c2cebbfdbc9cbf66da0f07e8f14"
ARTIFACT_B = "8e125b8d08efc0418a9f47e8a70a396c90f40dc8ada926084f0dd90d718967ba"
PACKAGE_A = "sha256:386d562cef20d29229f37272f1619adea1fc59bfb233639ae5ad9a8f86e270e8"
PACKAGE_B = "sha256:56dfe75fa64a51b5c2e60aa82fef2e9599cf0f028c954dd6ea81377567f3edb8"


def inputs():
    _, _, final = test_conversion_stages.fixtures()
    exchange = final["exchange"]
    exchange["checkpoint"].update(fence_start_ms=3100, freeze_and_storage_ms=300,
                                  dump_and_direct_ms=120, conversion_ms=80)
    exchange["resume"].update(reads_verified_ms=4100, writes_verified_ms=4300, conversion_and_restart_ms=500)
    for side in ("ce", "forge"):
        final["rounds"]["A"]["state"][side].update(
            pipelines=dict(first=123, last=144, last_artifact_sha256=ARTIFACT_A),
            git=dict(main="a"*40, refs="1"*64), ci=dict(sha="c"*40, status="success", artifact_verified=True),
            registry=dict(tag="1.0.100", file=PACKAGE_A, first_release_verified=True))
        final["rounds"]["B"]["state"][side].update(
            events=88, durable_edit=True, durable_delete=True, new_deleted_iid=4, delivery_count=1,
            pipelines=dict(first=150, last=171, last_artifact_sha256=ARTIFACT_B),
            git=dict(main="a"*40, refs="2"*64), ci=dict(sha="c"*40, status="success", artifact_verified=True),
            registry=dict(tag="4.0.100", file=PACKAGE_B, first_release_verified=True))
    first = deepcopy(final)
    first["rounds"]["B"] = None
    del first["exchange"]["resume"]
    first["exchange"]["round_b"] = "blocked before writes"
    hashes = {}
    for direction in stages.E8.DIRECTIONS:
        original = first["exchange"][direction]
        original["converted"] = dict(passed=False, reason="private.example.invalid")
        del original["proof"]
        exchange[direction]["initial_conversion"] = deepcopy(original["converted"])
        hashes[direction] = original["direct"]["source_sha256"]
    report = deepcopy(final)
    report.update(transfer_modes=dict.fromkeys(stages.E8.DIRECTIONS, "converted"), direct_passed=False,
                  budgets={label: dict(passed=True, misses=[]) for label in "AB"},
                  recovery=dict(interval=dict(fence_to_reads_ms=1000, fence_to_writes_ms=1200),
                                verified_manifest_sql_sha256=hashes), passed=True, failures=[])
    return first, final, report


class Conversion(unittest.TestCase):
    def setUp(self):
        self.bundle = test_joined_report.JoinedReport()
        self.bundle.setUp()
        self.addCleanup(self.bundle.doCleanups)
        self.args = self.bundle.args
        self.out = self.bundle.out
        self.first, self.final, self.report = inputs()

    def pin(self, *, first_only=False):
        for name, doc in (("a", self.first), ("final", self.final), ("report", self.report)):
            key = "conversion_" + name
            raw = ledger.encode(doc)
            path = self.bundle.home / (key + ".json")
            path.write_bytes(raw)
            self.args[key] = path
            self.args[key + "_receipt"] = ledger.digest(raw)
            if first_only:
                break

    def rows(self, name):
        with (self.out / "conversion" / name).open(newline="") as stream:
            return list(csv.DictReader(stream))

    def test_completed_transfer_keeps_three_clocks_separate(self):
        self.bundle.prepare()
        self.bundle.recovery()
        self.pin()
        data = self.bundle.command(expected=0)
        self.assertEqual(self.bundle.command("verify", 0), data)
        self.assertEqual(data["version"], 4)
        conversion = data["conversion"]
        self.assertTrue(conversion["complete"])
        self.assertFalse(data["release"] or data["direct_verified"] or conversion["conversion_verified"])
        self.assertIn("conversion", data["pending"])
        self.assertEqual(conversion["behavioral_passes"], 0)
        self.assertEqual(conversion["matched_fixture_digests"], dict(ci_artifacts=4, generic_packages=4))
        self.assertEqual(data["http"]["full"]["N"], 3)
        self.assertEqual(data["recovery"]["intervals_ns"]["rollback_to_write"], 70)
        rows = self.rows("stages.csv")
        self.assertEqual([r["direction"] for r in rows], list(stages.E8.DIRECTIONS))
        for row in rows:
            self.assertEqual((row["migration_only"], row["converter"], row["transfer_mode"]),
                             ("refused", "records_present", "converted"))
        times = {r["metric"]: int(r["ms"]) for r in self.rows("intervals.csv")}
        self.assertEqual(times, dict(fence_to_reads=1000, fence_to_writes=1200, reads_to_writes=200))
        self.assertEqual(times, conversion["intervals_ms"])
        self.assertIn(b"1200", (self.out / "compat_report.md").read_bytes())
        self.assertTrue(all(r["downtime_ns"] == "unverified" for r in
                            csv.DictReader((self.out / "transfer.csv").read_text().splitlines())))
        for relative, digest in data["artifacts"].items():
            raw = (self.out / relative).read_bytes()
            self.assertEqual(ledger.digest(raw), digest)
            for marker in (b"example.invalid", b"e701234567", b"canary@"):
                self.assertNotIn(marker, raw)
        self.assertNotIn(b"example.invalid", ledger.encode(data))

    def test_round_a_refusal_or_native_success_cannot_complete_conversion(self):
        self.bundle.prepare()
        self.first["exchange"]["ce_to_forge"]["direct"].update(passed=True, error="", startup="started")
        self.pin(first_only=True)
        data = self.bundle.command()
        self.assertEqual(data["conversion"]["round_b"], "not_run")
        self.assertEqual(self.rows("stages.csv")[0]["migration_only"], "reported_success")
        self.assertEqual(self.rows("stages.csv")[1]["converter"], "not_confirmed")
        self.assertIsNone(data["conversion"]["intervals_ms"])
        self.assertEqual({r["ms"] for r in self.rows("intervals.csv")}, {"unverified"})

    def test_missing_skipped_or_failed_budget_cannot_back_a_rehashed_success(self):
        self.bundle.prepare(serial=False)
        for value in (dict(passed=False, skipped=True), dict(passed=False, misses=["private"]),
                      dict(passed=True, misses=["private"]), dict(passed=True, misses=[], skipped=1)):
            self.report["budgets"]["B"] = value
            self.pin()
            self.bundle.command(expected=2)
        del self.report["budgets"]["B"]
        self.pin()
        self.bundle.command(expected=2)

    def test_one_missing_store_blocks_both_timing_claims(self):
        self.bundle.prepare()
        self.final["exchange"]["forge_to_ce"]["converted"]["checks"]["queues"] = False
        self.report["exchange"] = self.final["exchange"]
        self.report["transfer_modes"]["forge_to_ce"] = "blocked"
        self.report["rounds"]["B"] = None
        self.report["budgets"]["B"] = dict(passed=False, skipped=True)
        self.report.update(passed=False, failures=["private.example.invalid"],
                           recovery=dict(interval=None, verified_manifest_sql_sha256=None))
        self.pin()
        data = self.bundle.command()
        self.assertFalse(data["conversion"]["complete"])
        self.assertEqual(data["conversion"]["round_b"], "blocked")
        self.assertEqual(self.rows("stages.csv")[1]["missing_stores"], "queues")
        self.assertIsNone(data["conversion"]["intervals_ms"])
        self.assertNotIn(b"private.example.invalid", ledger.encode(data))

    def test_other_evaluator_failures_retain_a_valid_interval_and_block_success(self):
        self.bundle.prepare()
        self.report.update(passed=False, failures=["private.example.invalid"])
        self.pin()
        data = self.bundle.command()
        self.assertFalse(data["conversion"]["evaluator_passed"])
        self.assertEqual(data["conversion"]["intervals_ms"]["fence_to_writes"], 1200)
        self.assertNotIn(b"private.example.invalid", ledger.encode(data))

    def test_interrupted_driver_cannot_claim_downtime_or_success(self):
        self.bundle.prepare()
        for doc in (self.final, self.report):
            doc["exchange"]["round_b"] = "interrupted"
            doc["error"] = "private.example.invalid"
        self.report.update(passed=False, failures=["driver error"],
                           recovery=dict(interval=None, verified_manifest_sql_sha256=None))
        self.pin()
        data = self.bundle.command()
        self.assertEqual(data["conversion"]["round_b"], "blocked")
        self.assertIsNone(data["conversion"]["intervals_ms"])
        self.assertNotIn(b"private.example.invalid", ledger.encode(data))

    def test_missing_interval_cannot_hide_a_different_manifest(self):
        self.bundle.prepare(serial=False)
        self.report["recovery"]["interval"] = None
        self.report["recovery"]["verified_manifest_sql_sha256"]["ce_to_forge"] = "9"*64
        self.report.update(passed=False, failures=["no continuous interval"])
        self.pin()
        self.bundle.command(expected=2)

    def test_missing_serial_is_still_missing(self):
        self.bundle.prepare(serial=False)
        self.pin()
        data = self.bundle.command()
        self.assertTrue(data["conversion"]["complete"])
        self.assertIsNone(data["serial_budget_met"])

    def test_require_complete_pairs_and_matching_receipts(self):
        self.bundle.prepare(serial=False)
        self.pin()
        for key in [k for k in self.args if k.startswith("conversion_")]:
            value = self.args.pop(key)
            self.bundle.command(expected=2)
            self.args[key] = value
            if key.endswith("_receipt"):
                self.args[key] = "0"*64
                self.bundle.command(expected=2)
                self.args[key] = value
        self.assertFalse(self.out.exists())

    def test_rehash_does_not_authorize_another_checkpoint_or_initial_conversion(self):
        self.bundle.prepare(serial=False)
        for key in ("attempt", "conversion_ms"):
            self.first["exchange"]["checkpoint"][key] = "1"*32 if key == "attempt" else 7
            self.pin()
            self.bundle.command(expected=2)
            self.first, self.final, self.report = inputs()
        self.first["exchange"]["forge_to_ce"]["converted"]["reason"] = "new"
        self.pin()
        self.bundle.command(expected=2)

    def test_wrong_candidate_or_replaced_source_round(self):
        self.bundle.prepare(serial=False)
        for key in ("revision", "sha256"):
            self.first["environment"]["forge"][key] = "9" * len(self.first["environment"]["forge"][key])
            self.pin()
            self.bundle.command(expected=2)
            self.first, self.final, self.report = inputs()
        self.first["rounds"]["A"]["state"]["ce"]["marker"]["deleted"] = 2
        self.pin()
        self.bundle.command(expected=2)

    def test_reject_rehashed_intervals_and_reversed_writes(self):
        self.bundle.prepare(serial=False)
        for reads, writes in ((1000, 1000), (1000, 950), (999, 1100), (1000, True), (1000, 1200.0)):
            self.report["recovery"]["interval"].update(fence_to_reads_ms=reads, fence_to_writes_ms=writes)
            self.final["exchange"]["resume"].update(writes_verified_ms=3100+writes, reads_verified_ms=3100+reads)
            self.report["exchange"] = self.final["exchange"]
            self.pin()
            self.bundle.command(expected=2)

    def test_evaluator_must_retain_original_states_and_dump_receipts(self):
        self.bundle.prepare(serial=False)
        for key in ("A", "B"):
            self.report["rounds"][key]["state"]["ce"]["events"] += 1
            self.pin()
            self.bundle.command(expected=2)
            self.first, self.final, self.report = inputs()
        self.report["recovery"]["verified_manifest_sql_sha256"]["forge_to_ce"] = "4"*64
        self.pin()
        self.bundle.command(expected=2)

    def test_reject_stale_git_registry_and_ci_observations(self):
        self.bundle.prepare(serial=False)
        for obj, change in (("ci", dict(sha="a"*40)), ("pipelines", dict(first=144)),
                            ("pipelines", dict(last=172)), ("pipelines", dict(last_artifact_sha256=ARTIFACT_A)),
                            ("ci", dict(artifact_verified=1)), ("registry", dict(first_release_verified=False)),
                            ("git", dict(main="b"*40)), ("git", dict(refs="1"*64)),
                            ("registry", dict(tag="1.0.100")), ("registry", dict(file="sha256:" + "4"*64))):
            self.final["rounds"]["B"]["state"]["forge"][obj].update(change)
            self.report["rounds"] = self.final["rounds"]
            self.pin()
            self.bundle.command(expected=2)
            self.first, self.final, self.report = inputs()

    def test_incomplete_replay_or_mixed_transfer_cannot_supply_times(self):
        self.bundle.prepare(serial=False)
        for change in (dict(events=44), dict(durable_edit=1), dict(durable_delete=False),
                       dict(new_deleted_iid=3), dict(delivery_count=True), dict(origin="wrong")):
            self.final["rounds"]["B"]["state"]["ce"].update(change)
            self.report["rounds"] = self.final["rounds"]
            self.pin()
            self.bundle.command(expected=2)
            self.first, self.final, self.report = inputs()
        self.report["transfer_modes"]["forge_to_ce"] = "direct"
        self.pin()
        self.bundle.command(expected=2)

    def test_rehashed_target_substitution_cannot_supply_converted_timings(self):
        self.bundle.prepare(serial=False)
        for dest in ("ce", "forge"):
            states = self.final["rounds"]["B"]["state"]
            other = states["forge" if dest == "ce" else "ce"]
            for key in ("projects", "marker", "namespace_ids"):
                states[dest][key] = deepcopy(other[key])
            self.report["rounds"] = deepcopy(self.final["rounds"])
            self.pin()
            self.bundle.command(expected=2)
            self.assertFalse(self.out.exists())
            self.first, self.final, self.report = inputs()

    def test_do_not_silently_drop_conversion_or_replace_its_tables(self):
        self.bundle.prepare()
        self.pin()
        self.bundle.command(expected=0)
        for name in ("intervals.csv", "stages.csv"):
            path = self.out / "conversion" / name
            raw = path.read_bytes()
            path.write_bytes(raw+b"\n")
            self.bundle.command("verify", 2)
            path.write_bytes(raw)
        for key in tuple(self.args):
            if key.startswith("conversion_"):
                del self.args[key]
        self.bundle.command("verify", 2)
