"""Offline D04 controls for native row identity and PostgreSQL transaction evidence."""
import unittest
from unittest.mock import patch

import direct_c_commit as commit
from snapshot import CheckpointError

PROJECT = ("sample-uuid", 8)
SEED = {"issues.1": 60, "issues.2": 60, "notes.1": 60, "counter.1": 60}
WRITTEN = {**SEED, "issues.3": 64, "counter.1": 64, "notes.2": 63}


def records():
    return dict(projects=[["sample-uuid", 8, "owner", "sample", True]],
                issues=[[1, "sample-uuid", 1, "Verify guide", "owner", 60, "committed"],
                        [2, "sample-uuid", 2, "Check permissions", "owner", 60, "committed"],
                        [4, "sample-uuid", 3, "Retest permissions", "owner", 64, "committed"]],
                notes=[[1, 1, "Confirmed before exchange", "reporter", 60, "committed"],
                       [2, 1, "Confirmed after exchange", "reporter", 63, "committed"]],
                counter=[["sample-uuid", 3, 64, "committed"]], sequences=[[4, True], [2, True]])


class Commit(unittest.TestCase):
    def test_committed_rows_and_independent_local_iid(self):
        actual = commit.versions(records(), PROJECT, "written")
        self.assertEqual(actual, WRITTEN)
        commit.validate_commit(SEED, 61, actual)
        self.assertEqual(commit.expected(PROJECT, "rollback")["sequences"], [[3, True], [1, True]])
        self.assertEqual(commit.expected(PROJECT, "rollback")["issues"], commit.expected(PROJECT, "seed")["issues"])

    def test_equal_counts_and_changed_links_or_sequence(self):
        for kind, row, field, value in (("notes", 1, 1, 2), ("notes", 0, 3, "owner"),
                                        ("issues", 2, 0, 3), ("issues", 2, 2, 4),
                                        ("issues", 0, 1, "other-uuid"), ("counter", 0, 1, 4),
                                        ("sequences", 0, 1, 1), ("sequences", 1, 0, 3)):
            observed = records()
            observed[kind][row][field] = value
            with self.subTest(kind=kind, field=field), self.assertRaises(CheckpointError):
                commit.versions(observed, PROJECT, "written")

    def test_every_visible_row_needs_a_committed_version(self):
        for kind in ("issues", "notes", "counter"):
            for xid, status in ((True, "committed"), (2, "committed"), (2**32, "committed"),
                                (77, "in progress"), (77, "aborted"), (77, None)):
                observed = records()
                observed[kind][-1][-2:] = [xid, status]
                with self.subTest(kind=kind, status=status), self.assertRaises(CheckpointError):
                    commit.versions(observed, PROJECT, "written")

    def test_split_counter_rewritten_seed_and_reused_transactions(self):
        for key, version in (("counter.1", 65), ("notes.1", 63), ("issues.1", 64),
                             ("notes.2", 61), ("notes.2", 64), ("notes.2", 65)):
            with self.subTest(key=key), self.assertRaises(CheckpointError):
                commit.validate_commit(SEED, 61, {**WRITTEN, key: version})
        with self.assertRaises(CheckpointError):
            commit.validate_commit(SEED, 61, SEED)

    def test_matching_uncommitted_returning_is_insufficient(self):
        with patch.object(commit.local, "pg", side_effect=[b"[3,3,61]", b"aborted"]) as pg:
            self.assertEqual(commit.aborted({}), 61)
            self.assertEqual(pg.call_count, 2)
            self.assertIn("pg_xact_status", pg.call_args.args[1])
        for status in (b"committed", b"in progress", b""):
            with patch.object(commit.local, "pg", side_effect=[b"[3,3,61]", status]), self.assertRaises(CheckpointError):
                commit.aborted({})

    def test_api_issue_accepts_exact_global_and_project_ids(self):
        response = dict(id=4, iid=3, project_id=8, title="Retest permissions", state="opened",
                        author={"username": "owner"})
        commit.issue(response, 8, 3)
        for key, value in (("id", 3), ("iid", 4), ("project_id", 9), ("title", "Discarded issue")):
            with self.subTest(key=key), self.assertRaises(CheckpointError):
                commit.issue({**response, key: value}, 8, 3)

    def test_new_note_must_link_to_the_original_issue(self):
        response = dict(id=2, project_id=8, noteable_type="Issue", noteable_id=1, noteable_iid=1,
                        author={"username": "reporter"}, body="Confirmed after exchange", system=False)
        commit.note(response, 8, 2)
        for key, value in (("id", 1), ("noteable_id", True), ("noteable_iid", 2), ("project_id", 4),
                           ("noteable_type", "MergeRequest"), ("author", {"username": "owner"})):
            with self.subTest(key=key), self.assertRaises(CheckpointError):
                commit.note({**response, key: value}, 8, 2)


if __name__ == "__main__":
    unittest.main()
