"""Offline checks for the D02 inventory comparator."""
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import schema
from snapshot import CheckpointError


class SchemaTests(unittest.TestCase):
    def test_exact_identity_includes_schema_and_relation(self):
        key = ("column", "public", "issues", "name")
        facts = dict(type="text")
        other = ("column", "archive", "issues", "name")
        out = schema.compare({key: facts, other: facts}, {key: facts})
        self.assertEqual(out["totals"]["column"], {"same_projection": 1, "ce_only": 1})
        self.assertEqual(out["changes"][0]["schema"], "archive")

    def test_type_and_default_drift_are_distinct(self):
        key = ("column", "public", "projects", "id")
        out = schema.compare({key: dict(type="bigint", nullable=False, default=None)},
                             {key: dict(type="uuid", nullable=0)})
        self.assertEqual(out["changes"][0]["fields"], ["default", "nullable", "type"])

    def test_duplicate_catalog_names_do_not_overwrite(self):
        row = b'["database","","","",{}]\n'
        with patch.object(schema, "run_sql", return_value=row*2), self.assertRaisesRegex(CheckpointError, "identity"):
            schema.inventory({})

    def test_altered_failed_missing_and_extra_history(self):
        expected = {version: dict(sha384="a"*96) for version in (1, 3, 5)}
        self.assertEqual(schema.check_history(expected, [(n, True, "a"*96) for n in expected]), [])
        applied = [(1, True, "b"*96), (3, 1, "a"*96), (6, True, "a"*96)]
        self.assertEqual([x["problem"] for x in schema.check_history(expected, applied)],
                         ["checksum", "failed", "missing", "unknown"])
        with self.assertRaisesRegex(CheckpointError, "ambiguous"):
            schema.check_history(expected, applied + applied)

    def test_completed_and_unfinished_background_migrations_with_identical_counts(self):
        complete = dict(ledger=[], migrations=[[3, None], [6, None]], jobs=[[3, 3, 2]])
        active = dict(complete, migrations=[[1, None], [6, None]], jobs=[[1, 3, 1], [6, 2, 1]])
        before, after = [schema.summarize_background(sample, {}) for sample in (complete, active)]
        for key in ("schema_migrations", "background_rows"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(before["risks"], [])
        self.assertEqual((after["unfinished"], after["terminal_unsettled_jobs"]), (1, 1))
        self.assertEqual(len(after["risks"]), 2)

    def test_job_status_totals_cannot_prove_the_finished_parent_is_consistent(self):
        facts = dict(ledger=[], migrations=[[1, None], [3, None]])
        results = [schema.summarize_background(dict(facts, jobs=rows), {}) for rows in (
            [[1, 1, 1], [3, 3, 1]], [[3, 1, 1], [1, 3, 1]], [[None, 1, 1], [3, 3, 1]])]
        self.assertTrue(all(r["jobs"] == {"running": 1, "succeeded": 1} for r in results))
        self.assertEqual([(r["terminal_unsettled_jobs"], r["orphan_jobs"]) for r in results],
                         [(0, 0), (1, 0), (0, 1)])
        self.assertEqual([len(r["risks"]) for r in results], [1, 2, 2])

    def test_unreviewed_background_state_machine_is_rejected(self):
        with patch.object(schema, "git", return_value=b"  state :finished, value: 2\n"), self.assertRaisesRegex(
                CheckpointError, "unreviewed background"):
            schema.background_sources(Path("."))

    def test_empty_ddl_stays_unknown_and_a_pending_migration_fails_collection(self):
        comparison = dict(metadata={}, totals={}, integrity={}, behavior="not_measured")
        for rows, expected in (([], 0), ([[0, None]], 1)):
            background = schema.summarize_background(dict(ledger=[], migrations=rows, jobs=[]), {})
            archive = dict(ce_ddl_background=background, deployed_rails_state="unknown",
                           sqlx_errors=[], sqlx_applied=[])
            with tempfile.TemporaryDirectory() as work, patch("builtins.print") as output:
                status = schema.save(Path(work)/"report", (comparison, archive, [{}, {}]))
                self.assertEqual(status, expected)
                summary = json.loads(output.call_args.args[0])
                self.assertEqual(summary["deployed_rails_state"], "unknown")
                self.assertEqual(summary["ce_ddl_background"]["unfinished"], expected)

    def test_missing_allocator_on_empty_projects_is_unresolved(self):
        empty = dict(sequence=None, projects=0, maximum=None, duplicate_iids=0, orphans=0,
                     null_ids=0, duplicate_ids=0, issues=0, iids_in_multiple_projects=0)
        with patch.object(schema, "sql", side_effect=[b"on", json.dumps(empty)]):
            facts = schema.scope({}, "api_id")
        self.assertEqual(facts, dict(empty, next=None, occupied=None, risks=[
            "projects.api_id missing owned sequence"]))

    def test_unmatched_inputs_fail_before_bootstrap(self):
        with tempfile.TemporaryDirectory() as work, patch.object(schema, "cluster", side_effect=AssertionError):
            binary = Path(work)/"binary"
            binary.write_bytes(b"fixture")
            with self.assertRaisesRegex(CheckpointError, "binary mismatch"):
                schema.experiment(Path(work), "a"*40, binary, "f"*64)
            with patch.object(schema, "git", return_value=b"other"), self.assertRaisesRegex(
                    CheckpointError, "unexpected CE"):
                schema.sources(Path(work), "a"*40)

    def test_mapping_is_unverified_even_with_identical_types(self):
        rows = {("column", "public", "issues", "iid"): {"type": "integer"}}
        mapping = schema.map_fields(rows, rows)
        self.assertTrue(all(item["state"] == "unverified" for item in mapping))
        self.assertTrue(any(item["rust_type"] == item["ce_type"] == "integer" for item in mapping))


if __name__ == "__main__":
    unittest.main()
