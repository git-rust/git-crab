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
        self.history = self.enterContext(patch.object(grants, "histories", return_value={"id": "tips"}))
        self.stage = self.enterContext(patch.object(grants, "stage", return_value="a"*64))
        return grants.exercise(self.home, {}, self.home/"binary", self.folder, self.raw, self.plan, self.mapping)

    def test_replay_and_verify_each_project_after_membership(self):
        self.run_import(self.expected)
        self.assertEqual(self.stage.call_count, 4)
        self.assertEqual(self.history.call_count, 3)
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
                b"", b"a"*40, b"b"*40, b"c"*40, b"", b"d"*40, b"e"*40, b"f"*40, b"",
                ledger.encode(dict(snapshot_sha256="d"*64)), b""]) as cli:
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
                b"", b"a"*40, b"b"*40, b"c"*40, b"", b"d"*40, b"e"*40, b"f"*40, b"",
                ledger.encode(dict(snapshot_sha256="wrong"))]) as cli:
            with self.assertRaises(ValueError):
                grants.stage(self.home, {}, self.home/"binary", self.folder, self.expected["projects"][0])
        self.assertIn("--dry-run", cli.call_args.args)


class Histories(unittest.TestCase):
    def setUp(self):
        import os
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", TZ="UTC", LC_ALL="C")
        self.repo = grants.generate(self.home, self.env, 5)
        self.uid = "7ef15dd3-fec0-4e61-9b35-c9097ca30085"
        self.target = self.home/"repos"/(self.uid+".git")
        self.target.parent.mkdir()
        self.git("clone", "--quiet", "--bare", "--no-local", self.repo, self.target)

    def git(self, *args):
        return grants.snapshot.invoke(self.env, "git", *args)

    def verify(self, mapping=None):
        data = [[5, self.uid]] if mapping is None else mapping
        with patch.object(grants.lab.local, "pg", return_value=ledger.encode(data)):
            return grants.histories(self.home, self.env, [5])

    def test_two_real_commits_with_distinct_trees_and_exact_readback(self):
        self.assertEqual(self.verify(), self.verify())
        self.assertEqual(self.git("-C", self.target, "rev-list", "--count", "--all"), b"2\n")
        self.assertNotEqual(self.git("-C", self.target, "rev-parse", "main^{tree}"),
                            self.git("-C", self.target, "rev-parse", "feature-02^{tree}"))

    def test_two_generated_sources_have_identical_history(self):
        other = self.home/"second"
        other.mkdir()
        repo = grants.generate(other, self.env, 5)
        self.assertEqual(grants.history(self.env, repo, 5), grants.history(self.env, self.repo, 5))

    def test_collapsing_feature_onto_main_does_not_match(self):
        self.git("-C", self.target, "update-ref", "refs/heads/feature-02", "refs/heads/main")
        with self.assertRaises(ValueError):
            self.verify()

    def test_extra_ref_is_not_a_complete_match(self):
        self.git("-C", self.target, "tag", "unrequested", "main")
        with self.assertRaises(ValueError):
            self.verify()

    def test_swapped_symbolic_head_does_not_match(self):
        self.git("-C", self.target, "symbolic-ref", "HEAD", "refs/heads/feature-02")
        with self.assertRaises(ValueError):
            self.verify()

    def test_source_bytes_cannot_be_reused_for_another_project(self):
        with self.assertRaises(ValueError):
            grants.history(self.env, self.repo, 7)

    def test_correct_trees_with_new_history_do_not_match(self):
        tree = self.git("-C", self.target, "rev-parse", "feature-02^{tree}").strip().decode()
        different = self.git("-C", self.target, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                             "commit-tree", tree, "-p", "main", "-m", "Different message").strip().decode()
        self.git("-C", self.target, "update-ref", "refs/heads/feature-02", different)
        with self.assertRaises(ValueError):
            self.verify()

    def test_missing_extra_wrong_or_unsafe_project_mapping(self):
        for data in ([], [[5.0, self.uid]], [[5, self.uid], [5, self.uid]], [[6, self.uid]], [[5, "../elsewhere"]]):
            with self.subTest(mapping=data), self.assertRaises(ValueError):
                self.verify(data)

    def test_indirect_target_rejected_even_for_the_same_history(self):
        move = self.home/"copy.git"
        self.target.rename(move)
        self.target.symlink_to(move, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.verify()
