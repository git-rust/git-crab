"""Small synthetic contracts exercise the decision without a live exchange."""
from copy import deepcopy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import candidate


class Evidence(unittest.TestCase):
    def setUp(self):
        def state(ce, forge):
            return {"state": {side: {"origin": name, "projects": [1], "marker": {"id": 2}}
                              for side, name in (("ce", ce), ("forge", forge))}}

        manifests = {"ce_to_forge": "c" * 64, "forge_to_ce": "d" * 64}
        exchange = {name: {"direct": {"source_sha256": sha}} for name, sha in manifests.items()}
        exchange.update(checkpoint={"attempt": "e" * 32, "fence_start_ms": 1000, "freeze_and_storage_ms": 2,
                                    "dump_and_direct_ms": 1, "conversion_ms": 1},
                        resume={"attempt": "e" * 32, "reads_verified_ms": 1005, "writes_verified_ms": 1010,
                                "conversion_and_restart_ms": 1}, round_b="completed")
        self.raw = {
            "exchange": exchange, "error": "",
            "run_id": "e7aa55",
            "environment": {"ce": {"revision": candidate.CE},
                            "forge": {"revision": "a" * 40, "sha256": "b" * 64},
                            "clients": {"runner": "19.6.0"}},
            "rounds": {"A": state("left", "right"), "B": state("right", "left")}}
        self.bound = candidate.identity(self.raw)
        self.recovery = {"target_ms": 10, "initial_copy_ms": 50}
        for count, phase in enumerate(("before_writes", "after_writes"), 1):
            ledgers = {}
            for name in manifests:
                ids = [candidate.digest([name, i]) for i in range(count)]
                ledgers[name] = {key: ids.copy() for key in ("accepted", "recovered", "rolled_back")}
            self.recovery[phase] = {"rollback_ms": count * 5, "acknowledgments": ledgers}
        self.receipt = {"candidate": self.bound, "input_sha256": candidate.digest(self.raw),
                        "started": 1, "finished": 2, "expires": 4, "recovery": self.recovery}
        self.report = {"run_id": "e7aa55", "failures": [], "passed": True,
                       "error": "", "environment": deepcopy(self.raw["environment"]), "exchange": deepcopy(exchange),
                       "transfer_modes": {"ce_to_forge": "direct", "forge_to_ce": "direct"},
                       "budgets": {key: {"passed": True, "misses": []} for key in "AB"},
                       "recovery": {"interval": {"fence_to_reads_ms": 5, "fence_to_writes_ms": 10},
                                    "verified_manifest_sql_sha256": manifests},
                       "coverage": {"missing": [], "inventory": {"rest": {"contracts": {"GET /": {}}}}}}
        self.rows = [("rest", "GET /", "covered", "covered", "read", "guest", 200, "cli")]

    def admit(self, now=3):
        return candidate.check_identity(self.raw, self.receipt, now)

    def verdict(self):
        return candidate.summary(self.report, self.admit(), self.rows, self.rows, self.recovery)

    def test_matched(self):
        result = self.verdict()
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(dict(result["rounds"]["B"]), {"covered": 1, "missing": 0, "failed": 0, "skipped": 0})
        timing = result["recovery"]
        self.assertEqual(timing["fence_to_writes_ms"], 10)
        self.assertEqual(timing["before_writes"]["rollback_ms"], 5)
        self.assertEqual(timing["after_writes"]["verified_acknowledgments"]["forge_to_ce"], 2)
        self.assertNotIn(candidate.digest(["forge_to_ce", 0]), json.dumps(result))

    def test_no_credit_for_legacy_receipt_or_unmeasured_target(self):
        self.assertEqual(candidate.summary(self.report, self.bound, self.rows, self.rows)["verdict"], "NO-GO")
        for target, expected in ((None, "open"), (9, "missed")):
            self.recovery["target_ms"] = target
            result = self.verdict()
            self.assertEqual(result["verdict"], "NO-GO")
            self.assertEqual(result["recovery"]["downtime"], expected)

    def test_missing_manifest_inconsistent_interval_or_wrong_checkpoint(self):
        saved = self.report["recovery"]
        for field, value in (
            ("verified_manifest_sql_sha256", {"ce_to_forge": "c" * 64}),
            ("verified_manifest_sql_sha256", {"ce_to_forge": "c" * 64, "forge_to_ce": "a" * 64}),
            ("verified_manifest_sql_sha256", {"ce_to_forge": "d" * 64, "forge_to_ce": "c" * 64}),
            ("interval", {"fence_to_reads_ms": 5, "fence_to_writes_ms": 5}),
            ("interval", {"fence_to_reads_ms": True, "fence_to_writes_ms": 5}),
            ("interval", None),
        ):
            self.report["recovery"] = {**saved, field: value}
            self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_candidate_requires_the_same_attempt_and_observed_recovery_interval(self):
        exchange = self.report["exchange"]
        for field, change in (
            ("checkpoint", {"attempt": "z" * 32}),
            ("checkpoint", {"fence_start_ms": 999}),
            ("resume", {"attempt": "f" * 32}),
            ("resume", {"reads_verified_ms": 1006}),
            ("resume", {"writes_verified_ms": 1011}),
            ("resume", {"writes_verified_ms": None}),
        ):
            with self.subTest(field=field, change=change), patch.dict(exchange[field], change):
                result = self.verdict()
                self.assertEqual(result["verdict"], "NO-GO")
                self.assertEqual(result["recovery"], {"downtime": "unverified"})
        with patch.dict(exchange, {"round_b": "interrupted"}):
            self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_driver_error_cannot_disappear_or_accompany_a_success(self):
        self.raw["error"] = "driver-step"
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.evaluate_receipt()
        self.report["error"] = self.raw["error"]
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertNotIn("driver-step", json.dumps(result))

    def test_both_rollbacks_preserve_every_acknowledgment(self):
        for phase in ("before_writes", "after_writes"):
            for direction in ("ce_to_forge", "forge_to_ce"):
                for key in ("accepted", "recovered", "rolled_back"):
                    with self.subTest(phase=phase, direction=direction, key=key):
                        broken = deepcopy(self.recovery)
                        broken[phase]["acknowledgments"][direction][key].pop()
                        result = candidate.summary(self.report, self.bound, self.rows, self.rows, broken)
                        self.assertEqual(result["verdict"], "NO-GO")
        # Even a self-consistent trial must retain the old writes and prove a new one.
        trial = self.recovery["after_writes"]["acknowledgments"]["ce_to_forge"]
        for values in trial.values():
            values[0] = candidate.digest(["replacement"])
        self.assertEqual(self.verdict()["verdict"], "NO-GO")
        self.recovery["after_writes"] = deepcopy(self.recovery["before_writes"])
        self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_same_logical_write_still_needs_two_independent_readbacks(self):
        for phase in ("before_writes", "after_writes"):
            for ledger in self.recovery[phase]["acknowledgments"].values():
                for entries in ledger.values():
                    entries[0] = candidate.digest({"id": "issue-1-title", "value": "Ready"})
        self.assertEqual(self.verdict()["verdict"], "GO")
        trial = self.recovery["after_writes"]["acknowledgments"]["forge_to_ce"]
        trial["rolled_back"][0] = candidate.digest({"id": "issue-1-title", "value": "Draft"})
        self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_an_absent_trial_or_rollback_time_blocks_recovery(self):
        for phase in ("before_writes", "after_writes"):
            for replacement in (None, {"rollback_ms": 0}, {"rollback_ms": False}):
                trial = self.recovery[phase]
                with patch.dict(self.recovery, {phase: None if replacement is None else {**trial, **replacement}}):
                    self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_budget_miss_or_skipped_round_overrules_a_pass_bit(self):
        for change in ({"misses": ["A.ci"]}, {"skipped": True}):
            self.report["budgets"]["A"] = {"passed": True, "misses": [], **change}
            self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def evaluate_receipt(self, times=(3, 3)):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "final.json"
            source.write_text(json.dumps(self.raw, indent=2) + "\n")
            receipt = Path(tmp) / "receipt.json"
            receipt.write_text(json.dumps(self.receipt))

            def run(command, **options):
                if command[-1] == "--inventory":
                    return subprocess.CompletedProcess(command, 0, json.dumps({"kind": "inventory", "coverage": {}}))
                self.assertEqual(Path(command[-1]).read_bytes(), source.read_bytes())
                return subprocess.CompletedProcess(command, 0, json.dumps(self.report))

            with patch("candidate.time.time", side_effect=times), patch("candidate.subprocess.run", side_effect=run):
                return candidate.evaluate(source, receipt, Path(__file__), lambda *_: self.rows, {"rest": ["GET /"]})

    def test_evaluator_receives_exact_bytes_and_cannot_replace_a_run(self):
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(result["input_sha256"], self.receipt["input_sha256"])
        for field in ("environment", "exchange"):
            with patch.dict(self.report, {field: {"other": "private"}}), self.assertRaises(ValueError):
                self.evaluate_receipt()

    def test_decision_rechecks_expiry_after_the_evaluator_returns(self):
        with self.assertRaisesRegex(ValueError, "expired"):
            self.evaluate_receipt(times=(3, 4))

    def test_public_blockers_prevent_approval_and_do_not_echo_private_text(self):
        self.receipt["blocking_issues"] = [55, 53]
        self.receipt["notes"] = "private-note"
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertEqual(result["blocking_issues"], [
            "https://github.com/git-rust/git-crab/issues/53",
            "https://github.com/git-rust/git-crab/issues/55",
        ])
        self.assertNotIn("private-note", json.dumps(result))
        for invalid in (None, "private-note", [True], [0], [-1], [55, 55], ["private-note"]):
            self.receipt["blocking_issues"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.evaluate_receipt()

    def test_candidate_reports_a_skipped_qa_suite_separately_from_passing_rest(self):
        qa = ("qa", "private-case", "covered", "skipped", "scenario", "owner", 200, "client")
        rows = [*self.rows, qa]
        result = candidate.summary(self.report, self.bound, rows, rows, self.recovery)
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertEqual(result["families"]["qa"]["B"]["skipped"], 1)
        self.assertEqual(result["families"]["qa"]["A"]["covered"], 1)
        self.assertEqual(result["families"]["rest"]["B"]["covered"], 1)
        self.assertNotIn("private-case", json.dumps(result))

    def test_stale_or_future(self):
        for now in (1, 4):
            with self.assertRaises(ValueError):
                self.admit(now)

    def test_wrong_build(self):
        self.raw["environment"]["forge"]["sha256"] = "0" * 64
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_only_one_round(self):
        del self.raw["rounds"]["B"]
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_origin_did_not_move(self):
        self.raw["rounds"]["B"] = self.raw["rounds"]["A"]
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_client_or_fixture_drift(self):
        self.raw["environment"]["clients"]["runner"] = "different"
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()
        self.raw["environment"]["clients"]["runner"] = "19.6.0"
        self.raw["rounds"]["A"]["state"]["forge"]["projects"] = []
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_duplicate_key(self):
        with self.assertRaises(ValueError):
            json.loads('{"rest":1,"rest":2}', object_pairs_hook=candidate.unique)

    def test_reject_incomplete_unknown_or_duplicate(self):
        for rows in ([], self.rows * 2, [("rest", "GET /other", *self.rows[0][2:])]):
            with self.assertRaises(ValueError):
                candidate.summary(self.report, self.bound, self.rows, rows)

    def test_no_credit_for_skips_or_one_sided_results(self):
        for status in ("skipped", "failed", "missing"):
            row = self.rows[0]
            actual = [(*row[:3], status, *row[4:])]
            result = candidate.summary(self.report, self.bound, self.rows, actual, self.recovery)
            self.assertEqual(result["verdict"], "NO-GO")

    def test_conversion_is_distinct_from_direct_boot(self):
        self.report["transfer_modes"] = dict.fromkeys(self.report["transfer_modes"], "converted")
        result = self.verdict()
        self.assertTrue(result["checks"]["conversion"])
        self.assertFalse(result["checks"]["direct_boot"])
        self.assertEqual(result["verdict"], "NO-GO")

    def test_local_only_report_is_rejected_without_leaking_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private.json"
            path.write_text('{"passed":true,"private":"fixture-value"}')
            cli = Path(__file__).with_name("contract-report.py")
            run = subprocess.run([sys.executable, "-B", cli, "--candidate", path,
                                  "--evaluator", "absent", path], capture_output=True, check=False)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(json.loads(run.stdout)["verdict"], "NO-GO")
        self.assertNotIn(b"fixture-value", run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
