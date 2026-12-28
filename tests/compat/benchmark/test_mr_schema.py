"""Synthetic controls for the pinned, asynchronous merge request count diagnostic."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import ledger
import mr_schema
import test_direct_b_objects


def fixture():
    raw = test_direct_b_objects.fixture()
    raw["schemas"] = "CE 19.6.2 + projections"
    seed = raw["runs"]["ce"]
    del raw["runs"]["B"]
    for key in ("mr.read", "mr.repeat"):
        case = seed["cases"][key]
        case["upstream_schema"] = mr_schema.SPEC
        case["body"].update(changes_count="1", detailed_merge_status="mergeable", prepared_at="<dynamic>",
                            diff_refs=dict.fromkeys(("base_sha", "start_sha", "head_sha"), "<sha>"))
    raw["runs"]["rust"] = dict(deepcopy(seed), target="rust")
    early = seed["cases"]["mr.read"]
    early.update(ok=False, schema_errors=[mr_schema.ONE_ERROR])
    early["body"].update(changes_count=None, detailed_merge_status="preparing", diff_refs=None, prepared_at=None)
    return raw


class CountContract(unittest.TestCase):
    def setUp(self):
        self.raw = fixture()
        self.ce = self.raw["runs"]["ce"]["cases"]
        self.rust = self.raw["runs"]["rust"]["cases"]

    def report(self):
        data = ledger.encode(self.raw)
        return mr_schema.extract(data, ledger.digest(data), self.raw["gitcrab"])

    def test_preparing_then_one_file_is_diagnostic_only(self):
        original = ledger.encode(self.raw)
        result = self.report()
        self.assertIs(result["reference_preparation_conflict"], True)
        self.assertEqual(result["comparison"], "same_settled_count")
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(original, ledger.encode(self.raw))
        self.assertIs(self.ce["mr.read"]["ok"], False)

    def test_omitted_and_explicit_null_are_distinct(self):
        del self.ce["mr.read"]["body"]["changes_count"]
        result = self.report()
        self.assertEqual(result["reference"]["read"], "missing_fields")
        self.assertIs(result["reference_preparation_conflict"], False)

    def test_conflicting_or_unrelated_error_not_attributed(self):
        record = self.ce["mr.read"]
        for patch in (dict(ok=True), dict(status=404), dict(schema_errors=[]),
                      dict(schema_errors=[mr_schema.ONE_ERROR, "private-data"]),
                      dict(upstream_schema="private-data"), dict(schema_errors=["private-data"])):
            with self.subTest(patch=patch):
                self.ce["mr.read"] = record | patch
                result = self.report()
                self.assertIs(result["reference_preparation_conflict"], False)
                self.assertNotIn(b"private-data", ledger.encode(result))

    def test_failed_controls_and_unsettled_repeats_are_inconclusive(self):
        self.ce["mr.branches"]["ok"] = False
        self.assertIs(self.report()["reference_preparation_conflict"], False)
        self.ce["mr.branches"]["ok"] = True
        self.ce["mr.repeat"]["body"]["diff_refs"] = None
        self.assertEqual(self.report()["comparison"], "inconclusive")
        self.assertIs(self.report()["reference_preparation_conflict"], False)

    def test_real_settled_disagreement_cannot_hide_behind_early_reference(self):
        candidate = self.rust["mr.repeat"]
        candidate["body"]["changes_count"] = "2"
        self.assertEqual(self.report()["comparison"], "different_settled_count")
        candidate["body"]["changes_count"] = 1
        candidate.update(ok=False, schema_errors=[mr_schema.ONE_ERROR])
        result = self.report()
        self.assertEqual(result["candidate"]["repeat"], "rejected_integer")
        self.assertEqual(result["comparison"], "different_settled_count")
        self.assertIs(result["reference_preparation_conflict"], True)

    def test_no_candidate_no_comparison(self):
        del self.raw["runs"]["rust"]
        self.assertIs(self.report()["reference_preparation_conflict"], True)
        self.assertEqual(self.report()["comparison"], "inconclusive")

    def test_wrong_envelope_and_receipt(self):
        original = self.raw
        for key in ("image", "version", "expected", "source_dirty", "ce", "schemas", "binary_sha256"):
            self.raw = original | {key: None}
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.report()
        with self.assertRaises(ValueError):
            mr_schema.extract(ledger.encode(original), "f"*64, original["gitcrab"])

    def test_counterfactual_changes_only_the_count(self):
        records = {row["route"]: row["body"] for row in mr_schema.examples()}
        unchanged = records["absent"]
        self.assertNotIn("changes_count", unchanged)
        for key, value in (("string", "1"), ("integer", 1), ("null", None)):
            self.assertEqual(ledger.encode(records[key]), ledger.encode(dict(unchanged, changes_count=value)))

    def test_wrong_validator_rejected_before_execution(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "validator.rb"
            path.write_text("invalid fixture")
            with self.assertRaisesRegex(ValueError, "unexpected validator"):
                mr_schema.calibrate(Path(work), path)


if __name__ == "__main__":
    unittest.main()
