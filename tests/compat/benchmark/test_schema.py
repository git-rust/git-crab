"""Offline checks for the D02 inventory comparator."""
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
