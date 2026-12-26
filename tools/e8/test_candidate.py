"""Small synthetic contracts exercise the decision without a live exchange."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import candidate


class Evidence(unittest.TestCase):
    def setUp(self):
        def state(ce, forge):
            return {"state": {side: {"origin": name, "projects": [1], "marker": {"id": 2}}
                              for side, name in (("ce", ce), ("forge", forge))}}

        self.raw = {
            "run_id": "e7aa55",
            "environment": {"ce": {"revision": candidate.CE},
                            "forge": {"revision": "a" * 40, "sha256": "b" * 64},
                            "clients": {"runner": "19.6.0"}},
            "rounds": {"A": state("left", "right"), "B": state("right", "left")}}
        self.bound = candidate.identity(self.raw)
        self.receipt = {"candidate": self.bound, "input_sha256": candidate.digest(self.raw),
                        "started": 1, "finished": 2, "expires": 4}
        self.report = {"run_id": "e7aa55", "failures": [], "passed": True,
                       "transfer_modes": {"ce_to_forge": "direct", "forge_to_ce": "direct"},
                       "budgets": {"A": {"passed": True}, "B": {"passed": True}},
                       "recovery": {"interval": {"ms": 5}, "verified_manifest_sql_sha256": {"ce": "c" * 64}},
                       "coverage": {"missing": []}}
        self.rows = [("rest", "GET /", "covered", "covered", "read", "guest", 200, "cli")]

    def admit(self, now=3):
        return candidate.check_identity(self.raw, self.receipt, now)

    def test_matched(self):
        result = candidate.summary(self.report, self.admit(), self.rows, self.rows)
        self.assertEqual(result["verdict"], "GO")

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
            result = candidate.summary(self.report, self.bound, self.rows, actual)
            self.assertEqual(result["verdict"], "NO-GO")

    def test_conversion_is_distinct_from_direct_boot(self):
        self.report["transfer_modes"] = dict.fromkeys(self.report["transfer_modes"], "converted")
        result = candidate.summary(self.report, self.bound, self.rows, self.rows)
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
