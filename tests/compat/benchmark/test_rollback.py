"""Offline negative controls for acknowledgement and recovery evidence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import rollback
import snapshot


def fixture():
    return [dict(operation=f"write-{i}", head=str(i)*40, project=i, pending=True, payload_sha256=str(i)*64)
            for i in rollback.IDS]


class Ledger(unittest.TestCase):
    def setUp(self):
        self.entries = fixture()

    def test_hash_canonical_entry_bytes_by_operation(self):
        result = rollback.compare(self.entries, list(reversed(self.entries)), "recovered")
        self.assertEqual(result, [ledger.digest(ledger.encode(e)) for e in self.entries])

    def test_empty_incomplete_and_duplicate_baselines(self):
        for entries in ([], self.entries[:-1], [self.entries[0]]*3, [*self.entries, self.entries[0]]):
            with self.assertRaisesRegex(snapshot.CheckpointError, "incomplete acknowledgement"):
                rollback.compare(entries, entries, "accepted")

    def test_duplicate_cannot_cancel_omission(self):
        altered = [self.entries[0], self.entries[0], self.entries[2]]
        with self.assertRaises(rollback.Mismatch) as failed:
            rollback.compare(self.entries, altered, "rolled_back")
        self.assertEqual(failed.exception.discrepancies, [
            dict(operation="write-4", kind="lost"), dict(operation="write-3", kind="duplicate", count=2)])

    def test_pair_by_operation_without_assuming_read_order(self):
        projects = [dict(operation=e["operation"], project=e["project"]) for e in self.entries]
        events = [dict(operation=e["operation"], receipt=e["project"]+11) for e in self.entries]
        self.assertEqual(rollback.pair_effects(projects, events[::-1], "recovered"),
                         [dict(operation=f"write-{i}", project=i, receipt=i+11) for i in rollback.IDS])

    def test_independent_multiplicities_and_unexpected_effects(self):
        projects = [*self.entries, self.entries[0], dict(operation=None)]
        events = [self.entries[0], self.entries[0], self.entries[0], self.entries[1]]
        with self.assertRaises(rollback.Mismatch) as failed:
            rollback.pair_effects(projects, events, "rolled_back")
        self.assertCountEqual(failed.exception.discrepancies, [
            dict(store="projects", operation="write-3", kind="duplicate", count=2),
            dict(store="projects", operation=None, kind="unauthorized"),
            dict(store="outbox", operation="write-3", kind="duplicate", count=3),
            dict(store="outbox", operation="write-5", kind="lost")])

    def test_unauthorized_effect_and_missing_payload(self):
        altered = fixture()
        altered[1]["operation"] = "stray"
        del altered[2]["payload_sha256"]
        with self.assertRaises(rollback.Mismatch) as failed:
            rollback.compare(self.entries, altered, "recovered")
        self.assertEqual(failed.exception.discrepancies, [
            dict(operation="write-4", kind="lost"), dict(operation="stray", kind="unauthorized"),
            dict(operation="write-5", kind="changed")])

    def test_changed_type_or_receipt_is_not_equal(self):
        for field, value in (("pending", 1), ("pending", False), ("project", 3.0),
                             ("payload_sha256", "0"*64), ("head", "e"*40)):
            altered = fixture()
            altered[0][field] = value
            with self.assertRaises(rollback.Mismatch):
                rollback.compare(self.entries, altered, "rolled_back")

    def test_graph_order_is_independent_of_table_order(self):
        heads = [row["head"] for row in self.entries]
        with self.assertRaisesRegex(snapshot.CheckpointError, "reordered"):
            rollback.reconcile(self.entries, self.entries, heads[::-1], "recovered")

    def test_ambiguous_request_requires_matching_durable_evidence(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/"journal"
            with path.open("xb") as stream:
                for index, value in enumerate(self.entries):
                    rollback.append(stream, "intent", value)
                    rollback.append(stream, "acknowledged" if index < 2 else "response_discarded", value)
                with self.assertRaisesRegex(snapshot.CheckpointError, "incomplete"):
                    rollback.accepted(path)
                rollback.append(stream, "confirmed_by_read", self.entries[1])
            with self.assertRaisesRegex(snapshot.CheckpointError, "unsettled"):
                rollback.accepted(path)

    def test_disk_guard_before_cluster(self):
        with patch.object(rollback.shutil, "disk_usage") as usage, patch.object(
                snapshot, "cluster", side_effect=AssertionError):
            usage.return_value.free = 0
            with self.assertRaisesRegex(snapshot.CheckpointError, "scratch"):
                rollback.exercise()


if __name__ == "__main__":
    unittest.main()
