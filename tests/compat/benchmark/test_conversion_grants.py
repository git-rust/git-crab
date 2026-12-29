"""D05 native project grant import and identity reconciliation."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import conversion_grants as grants
import conversion_keys as keys
import ledger
import test_conversion_copies as inputs


class GrantImport(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / "capture"
        self.folder.mkdir()
        _, self.raw = inputs.fixture(self.folder)
        self.folder /= "ce"
        self.plan = keys.expected(self.folder, self.raw)
        self.mapping = "".join(f"{uid}\t{user}\n" for _, uid, user in self.plan["accounts"]).encode()
        self.expected = grants.expected(self.folder, self.raw, self.plan, self.mapping)

    def test_project_owners_and_members_are_distinct(self):
        expected = self.expected
        self.assertEqual([r[0] for r in expected["projects"]], [5, 7, 11, 12])
        self.assertEqual([r[0] for r in expected["receipts"]], [7, 7, 11, 11])
        self.assertEqual([r[-1] for r in expected["grants"]], [50, 30, 50, 20, 30, 50, 20, 50])
        self.assertEqual({r[-1] for r in expected["receipts"]}, {"2026-01-01T11:00:00.000000Z"})

    def test_require_output_of_account_importer(self):
        for wrong in (b"", self.mapping * 2, self.mapping.replace(b"developer", b"reporter")):
            with self.assertRaises(ValueError):
                grants.expected(self.folder, self.raw, self.plan, wrong)

    def test_changed_member_file_after_copy_fails(self):
        path = self.folder / "members"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            grants.expected(self.folder, self.raw, self.plan, self.mapping)

    def test_timestamp_is_an_instant_with_native_precision(self):
        self.assertEqual(grants.instant("2026-01-01T14:00:00.123+03:00"), "2026-01-01T11:00:00.123000Z")
        for wrong in ("2026-01-01T11:00:00", "2026-01-01T11:00:00.1234567Z", None, True):
            with self.assertRaises(ValueError):
                grants.instant(wrong)

    def test_full_readback_then_changed_source_and_role(self):
        grants.reconcile(self.expected, self.expected)
        for group in ("projects", "receipts", "grants"):
            for index in range(len(self.expected[group][0])):
                wrong = deepcopy(self.expected)
                wrong[group][0][index] = "changed"
                with self.assertRaises(ValueError):
                    grants.reconcile(wrong, self.expected)

    def test_duplicate_missing_and_extra_rows_fail(self):
        for group in ("projects", "receipts", "grants"):
            rows = self.expected[group]
            for change in (rows[1:], rows + rows[:1], rows[:1] + rows[:-1]):
                with self.assertRaises(ValueError):
                    grants.reconcile(self.expected | {group: change}, self.expected)

    def run_import(self, after):
        self.verify = self.enterContext(patch.object(grants.lab.local, "verify_database"))
        self.pg = self.enterContext(patch.object(grants.lab.local, "pg", side_effect=[
            ledger.encode(self.expected), ledger.encode(after)]))
        self.cli = self.enterContext(patch.object(grants.snapshot, "invoke", return_value=b""))
        self.stage = self.enterContext(patch.object(grants, "stage", return_value="a"*64))
        return grants.exercise(self.home, {}, self.home/"binary", self.folder, self.raw, self.plan, self.mapping)

    def test_replay_and_verify_each_project_after_membership(self):
        self.run_import(self.expected)
        self.assertEqual(self.stage.call_count, 4)
        calls = [c.args for c in self.cli.call_args_list]
        self.assertEqual(len([c for c in calls if "import-project-members" in c]), 8)
        self.assertEqual(len([c for c in calls if "--verify-target" in c]), 4)
        self.assertTrue(all("--expect-snapshot" in c for c in calls if "--verify-target" in c))
        self.assertEqual(self.pg.call_count, 2)

    def test_failed_second_read_prevents_success(self):
        with self.assertRaises(ValueError):
            self.run_import(self.expected | dict(receipts=[]))
        self.assertEqual(self.pg.call_count, 2)

    def test_changed_export_between_rounds(self):
        real = grants.reconcile

        def change(actual, expected):
            real(actual, expected)
            (self.folder / "members").write_bytes(b"changed")

        with patch.object(grants, "reconcile", side_effect=change), self.assertRaises(ValueError):
            self.run_import(self.expected)
        self.assertEqual(self.pg.call_count, 1)

    def test_staging_never_uses_archived_git_or_an_unpinned_snapshot(self):
        project = self.expected["projects"][0]
        with patch.object(grants.snapshot, "invoke", side_effect=[
                b"", b"a"*40, b"b"*40, b"c"*40, b"", b"", ledger.encode(dict(snapshot_sha256="d"*64)), b""]) as cli:
            digest = grants.stage(self.home, {}, self.home/"binary", self.folder, project)
        self.assertEqual(digest, "d"*64)
        dry, apply = (call.args for call in cli.call_args_list[-2:])
        self.assertIn("--dry-run", dry)
        self.assertEqual(dry[dry.index("--source")+1], self.home/"source-5.git")
        self.assertEqual(dry[dry.index("--protected-branches")+1], self.folder/"branches-5")
        self.assertEqual(dry[dry.index("--preserve-source-project-id")+1], "5")
        self.assertEqual(apply[:-2], dry[:-1])
        self.assertEqual(apply[-2:], ("--expect-snapshot", digest))

    def test_malformed_dry_run_receipt_stops_before_apply(self):
        with patch.object(grants.snapshot, "invoke", side_effect=[
                b"", b"a"*40, b"b"*40, b"c"*40, b"", b"", ledger.encode(dict(snapshot_sha256="wrong"))]) as cli:
            with self.assertRaises(ValueError):
                grants.stage(self.home, {}, self.home/"binary", self.folder, self.expected["projects"][0])
        self.assertIn("--dry-run", cli.call_args.args)
