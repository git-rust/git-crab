"""D06 review history controls with a disposable Git bundle and no PostgreSQL requirement."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import ledger
import migration
import migration_reviews as reviews
import snapshot


class Histories(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.env = reviews.lab.local.environment(home)
        cls.repo = home/"source"
        cls.row = reviews.source(home, cls.env)
        cls.expected = reviews.inspect(cls.env, cls.repo, cls.row)

    def setUp(self):
        self.state = {"versions": [{"metadata": {"commits": deepcopy(group)}} for group in self.expected]}

    def reconcile(self, state, details=None):
        if details is None:
            details = [record["metadata"] for record in state["versions"]]
        return reviews.reconcile(self.row, self.expected, state, details)

    def test_imported_history_includes_the_earlier_head_twice_and_no_target_commit(self):
        versions = self.row["inline_diffs"]
        self.assertNotEqual(versions[0]["start_commit_sha"], versions[1]["start_commit_sha"])
        first, second = self.expected
        self.assertEqual(second[1], first[0])
        self.assertEqual(second[0]["parent_ids"], [first[0]["id"]])
        self.assertEqual(second[1]["author_name"], "Writer")
        self.assertEqual(second[0]["author_name"], "Editor")
        self.assertEqual(second[0]["committer_name"], "Broker")
        self.assertEqual(second[0]["message"], "Second\n\nReview text\n")
        self.assertEqual(self.row["notes"][0]["position"]["head_sha"], first[0]["id"])
        self.assertEqual([r["disposition"] for r in self.reconcile(self.state)], ["restored"]*3)

    def test_git_rejects_replaced_patch_tip_and_parent(self):
        row = self.row
        first, second = row["inline_diffs"]
        for key, value in (("files", first["files"]), ("patch_id_sha", first["patch_id_sha"]),
                           ("base_commit_sha", second["start_commit_sha"]),
                           ("commits", [second["head_commit_sha"], second["start_commit_sha"]])):
            changed = dict(row, inline_diffs=[first, dict(second, **{key: value})])
            with self.subTest(key=key), self.assertRaises(snapshot.CheckpointError):
                reviews.inspect(self.env, self.repo, changed)
        with self.assertRaises(snapshot.CheckpointError):
            reviews.inspect(self.env, self.repo, dict(row, source_branch_sha=first["head_commit_sha"]))

    def test_equal_size_corruption_with_unchanged_ids_and_consistent_sql_and_rest(self):
        for fault, keys in reviews.SWAPS.items():
            state = reviews.expected_state(self.state, fault)
            self.assertEqual(len(ledger.encode(state)), len(ledger.encode(self.state)))
            records = self.reconcile(state)
            self.assertEqual([(r["version"], r["index"]) for r in records], [(84, 0), (87, 0), (87, 1)])
            self.assertEqual([r["changed"] for r in records], [[], sorted(keys), []])
            self.assertEqual([r["disposition"] for r in records], ["restored", "changed", "restored"])
            self.assertNotEqual(records[1]["expected_sha256"], records[1]["observed_sha256"])
            for private in (b"example.invalid", b"Writer", b"Second", b"Review text"):
                self.assertNotIn(private, ledger.encode(records))

    def test_discussion_cannot_move_to_the_later_head_or_a_different_resolver(self):
        note, = self.row["notes"]
        stamp = reviews.DATE.replace("Z", "+00:00")
        self.state.update(id=1, note=1, source=[8, 8, 61, 3, "owner", 91, "reviewer", note["note"],
                          reviews.THREAD, True, "owner", stamp, note["position"], note["original_position"],
                          2, "reviewer", stamp])
        for record, version in zip(self.state["versions"], self.row["inline_diffs"], strict=True):
            raw = version["files"][0]["diff"].encode()
            segment = {k: v for k, v in version["files"][0].items() if k != "diff"}
            record["metadata"].update(files=[dict(segment, size=len(raw), offset=0, binary=False)],
                                      patch_id_sha=version["patch_id_sha"], state="collected", real_size="1")
            record.update(id=version["id"], base_commit_sha=version["base_commit_sha"],
                          start_commit_sha=version["start_commit_sha"], head_commit_sha=version["head_commit_sha"],
                          created_at=version["created_at"].replace("Z", "+00:00"), blob=ledger.digest(raw),
                          digest=ledger.digest(raw), fingerprint="f"*64)
        reviews.sql_history(self.row, self.state)
        moved = dict(note["position"], head_sha=self.row["source_branch_sha"])
        for index, value in ((6, "owner"), (10, "reviewer"), (12, moved), (13, moved), (14, 1)):
            damaged = deepcopy(self.state)
            damaged["source"][index] = value
            with self.subTest(index=index), self.assertRaises(snapshot.CheckpointError):
                reviews.sql_history(self.row, damaged)
        first, second = self.state["versions"]
        first["blob"] = first["digest"] = second["blob"]
        with self.assertRaises(snapshot.CheckpointError):
            reviews.sql_history(self.row, self.state)

    def test_missing_version_or_commit_fails_closed(self):
        first = {"commits": self.expected[0]}
        for detail in ([first], [first, {"commits": self.expected[1][:1]}]):
            with self.assertRaises(ValueError):
                self.reconcile(self.state, detail)

    def test_commit_and_actor_agreement_are_independently_required(self):
        for key, value in (("id", self.expected[1][1]["id"]), ("author_name", "Writer"), ("parent_ids", [])):
            details = [{"commits": deepcopy(commits)} for commits in self.expected]
            details[1]["commits"][0][key] = value
            with self.subTest(key=key), self.assertRaises(snapshot.CheckpointError):
                self.reconcile(self.state, details)
        self.state["versions"][1]["metadata"]["commits"].reverse()
        with self.assertRaises(snapshot.CheckpointError):
            self.reconcile(self.state)

    def test_false_match_on_older_occurrence_is_visible(self):
        self.state["versions"][0]["metadata"]["commits"][0]["committer_name"] = "Writer"
        self.assertEqual([r["changed"] for r in self.reconcile(self.state)], [["committer_name"], [], []])

    def test_audit_cannot_omit_a_version_or_substitute_the_inventory(self):
        name = "merge_request_diff_versions"
        pins = migration.relation("61:84", "61:87")
        check = dict(passed=True, problems=[], relations={name: dict(
            pins, outcomes={"verified": {"matched": 2}}, source="present")})
        reviews.verify_audit(check, {name: pins})
        for replacement in (dict(outcomes={"verified": {"matched": 1}}), dict(source="absent"),
                            migration.relation("61:85", "61:87")):
            changed = deepcopy(check)
            changed["relations"][name].update(replacement)
            with self.assertRaises(snapshot.CheckpointError):
                reviews.verify_audit(changed, {name: pins})
        with self.assertRaises(snapshot.CheckpointError):
            reviews.verify_audit(dict(check, passed=1), {name: pins})

    def test_duplicate_import_does_not_count_as_first_import_or_hide_skips(self):
        retry = (b"0 merge requests imported, 1 previously imported, 0 comments imported; "
                 b"0 foreign requests, 0 unsupported requests, 0 notes and 0 external relations skipped; "
                 b"0 historical requests with unavailable patch or commits; 0 historical snapshots supplemented; "
                 b"0 exported approvals recorded, 0 unmapped approval identities skipped\n"
                 b"0 inline diff versions imported\n")
        reviews.receipt(retry, replay=True)
        with self.assertRaises(snapshot.CheckpointError):
            reviews.receipt(retry)
        for marker in (b"comments", b"notes", b"exported approvals", b"inline diff"):
            with self.subTest(marker=marker), self.assertRaises(snapshot.CheckpointError):
                reviews.receipt(retry.replace(b"0 "+marker, b"1 "+marker), replay=True)


if __name__ == "__main__":
    unittest.main()
