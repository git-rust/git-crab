"""Offline controls for the proposed F01 links from the T03 candidate diagnostic."""

from pathlib import Path
import tempfile
import unittest

import graphql_reads as reads
import graphql_review as review
import ledger
import test_graphql_reads as fixtures


def fresh():
    source = fixtures.Reads("test_exact_attempts_include_missing_responses_without_credit")
    source.setUp()
    report = source.result()
    rows = {}
    for family, ids in (("graphql_roots", source.report["roots"]), ("graphql_operations", reads.OPERATIONS)):
        for name in ids:
            row = dict(kind=family, id=name, domain="W01", suite="T03", disposition="required",
                       exclusion=None, required_legs=list(ledger.LEGS), scenario_ids=[], roles=[],
                       clients=[], data_states=[], fixture=None, ce_source="spec#L1", ce_blob="a" * 40)
            rows[family, name] = row
    return report, rows


class GraphqlReview(unittest.TestCase):
    def setUp(self):
        self.report, self.rows = fresh()

    def build(self):
        return review.propose(self.report, self.rows, set())

    def test_share_one_scenario_across_operation_and_root(self):
        profile, updates, detail = self.build()
        self.assertEqual(len(profile), 30)
        self.assertEqual(len(list(ledger.plan_steps(profile))), 180)
        self.assertEqual(len(updates), 23)
        keys = {(r["kind"], r["id"]): r["scenario_ids"] for r in updates}
        self.assertEqual(keys["graphql_roots", "Query.runners"], keys["graphql_operations", "getRunnerTags"])
        self.assertEqual(len(keys["graphql_roots", "Query.currentUser"]), 4)
        self.assertEqual(len(detail["attempts"]), 30)
        self.assertEqual(detail["behavioral_passes"], 0)
        self.assertFalse(detail["approved"])
        self.assertEqual(detail["blocked_legs"], list(ledger.LEGS))
        self.assertEqual(sum(r["difference"] == "missing_field" for r in detail["attempts"]), 12)

    def test_other_owner_does_not_get_credit(self):
        self.rows["graphql_roots", "Query.runners"]["domain"] = "W07R"
        profile, updates, detail = self.build()
        self.assertNotIn("Query.runners", [r["id"] for r in updates])
        self.assertEqual(len(profile), 30)
        self.assertEqual(detail["unmapped_roots"], ["Query.runners"])
        self.assertIn("getRunnerTags", [r["id"] for r in updates])

    def test_only_the_shared_owner_contributes_to_current_user(self):
        self.rows["graphql_operations", "CanCreatePersonalSnippet"]["domain"] = "W06"
        profile, updates, _ = self.build()
        scenarios = next(r["scenario_ids"] for r in updates if r["id"] == "Query.currentUser")
        self.assertEqual(len(scenarios), 2)
        self.assertTrue(all(c["domain"] == "W01" for c in profile if c["case_id"] in scenarios))

    def test_missing_inventory_entry(self):
        del self.rows["graphql_operations", "getUser"]
        with self.assertRaises(ValueError):
            self.build()

    def test_existing_or_ineligible_row(self):
        row = self.rows["graphql_roots", "Query.currentUser"]
        for key, value in (("roles", ["guest"]), ("fixture", "another"), ("scenario_ids", ["z"]),
                           ("suite", "T02"), ("disposition", "excluded"), ("required_legs", ["A"])):
            with self.subTest(key=key):
                original = row[key]
                row[key] = value
                with self.assertRaises(ValueError):
                    self.build()
                row[key] = original

    def test_never_reuse_an_existing_case(self):
        profile, _, _ = self.build()
        with self.assertRaises(ValueError):
            review.propose(self.report, self.rows, {profile[0]["case_id"]})

    def test_missing_or_duplicated_actor(self):
        first = self.report["rows"].pop(0)
        with self.assertRaises(ValueError):
            self.build()
        self.report["rows"].insert(0, first)
        first["role"] = "anonymous"
        with self.assertRaises(ValueError):
            self.build()

    def test_scope_and_case_receipts(self):
        bundle = review.render(self.report, self.rows, set(), "b" * 64)
        self.assertEqual(set(bundle), {"profile.json", "reviews.jsonl", "summary.json"})
        summary = ledger.decode(bundle["summary.json"])
        for name in ("profile.json", "reviews.jsonl"):
            self.assertEqual(summary["files"][name], ledger.digest(bundle[name]))
        self.assertEqual(summary["reads_receipt"], "b" * 64)
        self.assertNotIn(b'"observation"', bundle["summary.json"])

    def test_no_overwrite_and_detect_modified_or_extra_file(self):
        bundle = review.render(self.report, self.rows, set(), "b" * 64)
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / "proposal"
            review.publish(out, bundle, "write")
            review.publish(out, bundle, "verify")
            with self.assertRaises(FileExistsError):
                review.publish(out, bundle, "write")
            extra = out / "another"
            extra.write_bytes(b"unexpected")
            with self.assertRaises(ValueError):
                review.publish(out, bundle, "verify")
            extra.unlink()
            (out / "profile.json").write_bytes(b"[]")
            with self.assertRaises(ValueError):
                review.publish(out, bundle, "verify")

    def test_reference_claim_cannot_be_injected(self):
        self.report["paired"] = True
        with self.assertRaises(ValueError):
            self.build()


if __name__ == "__main__":
    unittest.main()
