"""D06 relation recovery tests. No database or server process is needed."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import migration
import migration_relations as relations
import snapshot


class RelationRecovery(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.root = Path(self.home.name)
        self.source, self.identities, self.expected = relations.fixture(42)
        self.pins = relations.fingerprints(42, self.expected)

    def test_project_and_kind_scope_disambiguate_ids(self):
        other = relations.fixture(43)[2]
        self.assertEqual(self.expected["issues"][0]["iid"], other["issues"][0]["iid"])
        self.assertNotEqual(self.expected["issues"][0]["id"], other["issues"][0]["id"])
        self.assertEqual(len(self.pins), 9)
        self.assertIn(("issues", 4201), self.pins)
        self.assertIn(("merge_requests", 4201), self.pins)
        self.assertTrue(relations.readback(42, self.pins, self.expected)["exact"])
        self.assertFalse(relations.readback(42, self.pins, other)["exact"])

    def test_portable_source_lacks_ids_and_restricted_fields(self):
        for kind in relations.KINDS:
            self.assertNotIn("id", self.source[kind][0])
        note = self.source["issues"][1]["notes"][0]
        self.assertNotIn("internal", note)
        restored = self.expected["issues"][1]["notes"][0]
        self.assertIsNone(restored["author_id"])
        self.assertIs(restored["internal"], True)
        self.assertIs(self.expected["project_members"][0]["forge_import_restricted"], True)

    def test_equal_counts_cannot_hide_corruption(self):
        for name, changes in (("wrong_author", 1), ("wrong_link", 4), ("missing_digest", 1)):
            rows = relations.fixture(42)[2]
            result = relations.readback(42, self.pins, rows, name)
            self.assertFalse(result["exact"])
            self.assertEqual(len(result["records"]), 9)
            faults = [r for r in result["records"] if r["disposition"] != "restored"]
            self.assertEqual(len(faults), changes)
            self.assertEqual(faults[0]["disposition"], "missing_digest" if name == "missing_digest" else "changed")

    def test_missing_and_unexpected_object_reported_independently(self):
        self.expected["labels"][0]["id"] = 9999
        result = relations.readback(42, self.pins, self.expected)
        self.assertFalse(result["exact"])
        self.assertEqual(result["unexpected"], 1)
        self.assertEqual([r["source_id"] for r in result["records"] if r["disposition"] == "missing"], [4200])

    def test_loss_receipts_do_not_contain_bodies(self):
        self.expected["issues"][0]["notes"][0]["note"] = "PRIVATE_FIXTURE"
        result = relations.readback(42, self.pins, self.expected)
        self.assertFalse(result["exact"])
        self.assertNotIn(b"PRIVATE_FIXTURE", ledger.encode(result))

    def test_restrictions_and_deleted_author_must_survive(self):
        self.expected["project_members"][0].pop("forge_import_restricted")
        self.expected["issues"][1]["notes"][0].update(author_id=1, internal=False)
        result = relations.readback(42, self.pins, self.expected)
        self.assertEqual({r["relation"] for r in result["records"] if r["disposition"] == "changed"},
                         {"issues", "notes", "project_members"})

    def test_duplicate_and_invalid_ids_rejected(self):
        for value in (True, None, 4201):
            self.expected["issues"][1]["id"] = value
            with self.assertRaises(ValueError):
                relations.fingerprints(42, self.expected)

    def test_no_partial_output_after_failed_preparation(self):
        def incomplete(folder, kind, output, error):
            (output / "leftover.tmp").write_bytes(b"partial")

        with self.assertRaises(snapshot.CheckpointError):
            relations.refusal_checks(incomplete, self.root, self.source, self.identities)

    def test_replay_reads_whole_directory(self):
        for kind, rows in self.expected.items():
            migration.rows(self.root / (kind+".ndjson"), rows)
        self.assertEqual(relations.read(self.root), self.expected)
        (self.root / "labels.ndjson").unlink()
        with self.assertRaises(ValueError):
            relations.read(self.root)

    def test_digest_rejected_before_execution(self):
        with patch.object(relations, "project_run") as call:
            with self.assertRaises(snapshot.CheckpointError):
                relations.run(Path(__file__), "0"*64, "a"*40)
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
