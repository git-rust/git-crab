"""Offline controls for the D06 multi-project manifest and unchanged target checks."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import migration
import migration_manifest as check
import snapshot


class Manifest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.home = Path(temp.name)
        cls.env = migration.offline(temp.name)
        cls.ids, cls.inventory = check.fixture(cls.env, cls.home)
        cls.expected = check.expected_manifest(cls.home, cls.ids, cls.inventory)

    def test_scoped_issue_overlap_shared_users_ghost_and_explicit_losses(self):
        def read(name):
            return [ledger.decode(line) for line in (self.home/"snapshot"/name).read_bytes().splitlines()]

        self.assertIn((400, "ghost", 5), [(a["id"], a["username"], a["user_type"]) for a in read("accounts.ndjson")])
        left, right = (read(f"projects/{p}/tree/issues.ndjson")[0] for p in (42, 43))
        self.assertEqual((left["id"], left["author_id"], right["notes"][1]["id"], right["notes"][1]["author_id"]),
                         (400, 400, 400, 400))
        self.assertEqual((left["iid"], right["iid"]), (1, 1))
        for project in (42, 44):
            self.assertEqual({m["user_id"] for m in read(f"projects/{project}/tree/project_members.ndjson")}, {1, 20})
        for row in self.expected["projects"][:2]:
            self.assertEqual(row["relations"]["issue_notes"]["accepted"],
                             [dict(action="unsupported", reason="system_note", count=1)])
        self.assertEqual(self.expected["projects"][1]["relations"]["issue_notes"]["identities_sha256"],
                         ledger.digest(b"400\n4010\n"))

    def test_files_are_actual_post_edit_digests_and_sizes(self):
        listing = [f for store in self.expected["stores"] for f in store.get("files", [])]
        self.assertEqual(len(listing), 15)
        for record in listing:
            data = (self.home/"snapshot"/record["path"]).read_bytes()
            self.assertEqual((record["size"], record["sha256"]), (len(data), ledger.digest(data)))

    def test_variant_does_not_change_frozen_inputs(self):
        original = deepcopy(self.inventory)
        variants = dict(check.variants(self.inventory))
        self.assertEqual(set(variants), set(check.CONTROLS))
        self.assertEqual(self.inventory, original)
        self.assertEqual(variants["reserved"][2]["target_path"], "api")
        self.assertEqual(variants["duplicate_project"][-1], self.inventory[-1])
        self.assertEqual(variants["unsupported"][4]["records"], {"epics": 1})
        self.assertEqual(variants["fork_cycle"][4]["forked_from"], 44)

    def test_changed_branch_fork_or_unsupported_receipt_is_not_a_valid_manifest(self):
        for fault in ("fork", "branch", "loss", "route", "checksum"):
            altered = deepcopy(self.expected)
            if fault == "fork":
                altered["projects"][2]["forked_from"] = 43
            elif fault == "branch":
                altered["repositories"][2]["refs"]["refs/heads/topic"] = self.ids[42]["commit"]
            elif fault == "loss":
                altered["projects"][0]["relations"]["issue_notes"]["accepted"][0]["count"] = True
            elif fault == "route":
                altered["namespaces"][1]["target_path"] = "team/core"
            else:
                altered["stores"][0]["files"][0]["sha256"] = "a"*64
            with self.subTest(fault=fault), self.assertRaises(snapshot.CheckpointError):
                check.validate_manifest(altered, self.expected)

    def test_wrong_project_dependency_fails_even_with_all_stages(self):
        for index in (3, 10, 11):
            steps = check.expected_steps()
            steps[index]["depends_on"][0]["subject"]["source_id"] = 43
            with self.subTest(index=index), self.assertRaises(snapshot.CheckpointError):
                check.validate_steps(steps)

    def test_step_reordering_or_replacing_subject_and_path(self):
        for field in ("order", "target_path", "subject"):
            steps = check.expected_steps()
            if field == "order":
                steps[2], steps[3] = steps[3], steps[2]
            elif field == "target_path":
                steps[3][field] = "team/core/lib"
            else:
                steps[2][field]["type"] = "group"
            with self.assertRaises(snapshot.CheckpointError):
                check.validate_steps(steps)

    def test_private_findings_reconcile_exact_subjects_and_public_counts(self):
        summary = dict(status="blocked", findings=[dict(severity="blocked", code="invalid_fork", count=2)])
        records = [dict(severity="blocked", code="invalid_fork", subject=path)
                   for path in ("alice/demo", "bob/demo")]
        check.findings("fork_cycle", summary, records, False)
        for alternate in (records[:1], records[:1]*2, records+[records[0]]):
            with self.assertRaises(snapshot.CheckpointError):
                check.findings("fork_cycle", summary, alternate, False)
        for changed in (dict(status="ready"), dict(manifest_sha256="b"*64), dict(findings=[])):
            with self.assertRaises(snapshot.CheckpointError):
                check.findings("fork_cycle", summary | changed, records, False)
        with self.assertRaises(snapshot.CheckpointError):
            check.findings("fork_cycle", summary, records, True)

    def test_needs_action_never_masquerades_as_a_blocker(self):
        summary = dict(status="needs_action", findings=[dict(severity="needs_action", code="records_need_action",
                                                              count=1)])
        with self.assertRaises(snapshot.CheckpointError):
            check.findings("unsupported", summary, [], False)

    def test_ghost_history_and_numeric_identity_cannot_drift(self):
        issues, account = deepcopy(check.ISSUES), deepcopy(check.ACCOUNT)
        check.verify_ghost(issues, [account])
        for row in (dict(account, restricted=False), dict(account, blocked=False), dict(account, member=True),
                    dict(account, source_user=401), dict(account, private_fields=True)):
            with self.assertRaises(snapshot.CheckpointError):
                check.verify_ghost(issues, [row])
        for i, key, value in ((0, "source", 401), (0, "author", "bob"), (1, "note", 4011),
                              (1, "commenter", "alice"), (1, "iid", True)):
            changed = deepcopy(issues)
            changed[i][key] = value
            with self.assertRaises(snapshot.CheckpointError):
                check.verify_ghost(changed, [account])

    def test_unchanged_files_cannot_mask_changed_database_and_conversely(self):
        for first, last in ((("x", "a"), ("x", "b")), (("x", "a"), ("y", "a"))):
            with patch.object(check, "fingerprint", side_effect=[first, last]), self.assertRaises(snapshot.CheckpointError):
                check.unchanged(self.env, self.home/"manifest.json", lambda: None)

    def test_namespace_refusal_cannot_come_with_counts(self):
        for case in ("ghost_owner", "missing_owner", "duplicate_account"):
            with patch.object(migration, "cli", return_value=b'{"group_collisions":0}'), self.assertRaises(
                    snapshot.CheckpointError):
                check.namespace_refusal(self.env, "forge", self.home/"snapshot/capture.json", case)

    def test_pristine_namespace_controls_only_change_the_intended_subject(self):
        for case, owner in (("ghost_owner", 400), ("missing_owner", 999), ("duplicate_account", 1)):
            with self.subTest(case=case):
                home = Path(self.enterContext(tempfile.TemporaryDirectory()))
                check.pristine(self.home, home, case)
                items = [ledger.decode(row) for row in (home/"inventory.ndjson").read_bytes().splitlines()]
                self.assertEqual(items[0]["owner_id"], owner)
                self.assertEqual(items[1:], self.inventory[1:])
                root = home/"snapshot"
                self.assertFalse((root/"existing-accounts.tsv").exists())
                users = [ledger.decode(row) for row in (root/"accounts.ndjson").read_bytes().splitlines()]
                self.assertEqual([u["id"] for u in users],
                                 [1, 20, 400, 400] if case == "duplicate_account" else [1, 20, 400])
                metadata = ledger.decode((root/"capture.json").read_bytes())
                files = {f["path"]: f for store in metadata["stores"] for f in store.get("files", [])}
                self.assertNotIn("existing-accounts.tsv", files)
                self.assertEqual(files["accounts.ndjson"]["sha256"], ledger.digest((root/"accounts.ndjson").read_bytes()))

    def test_hidden_rows_wrong_fork_or_grant_and_missing_checkpoint_fail(self):
        manifest = self.home/"manifest.json"
        manifest.write_bytes(ledger.encode(self.expected))
        evidence = check.expected_graph(manifest, self.ids, "a"*64)
        rows = [dict(stage=s, source=k, facts=v) for s, k, v in evidence]
        digest = check.verify_graph(rows, evidence)
        self.assertEqual(digest, check.verify_graph(reversed(rows), evidence))
        for key in ("accounts", "issue_notes", "gitlab_issue_imports", "ci_jobs", "delivery_effects"):
            altered = deepcopy(rows)
            next(r for r in altered if r["stage"] == "counts")["facts"][key] += 1
            with self.subTest(key=key), self.assertRaises(snapshot.CheckpointError):
                check.verify_graph(altered, evidence)
        for stage, replacement in (("fork", 43), ("groups", "wrong-path"), ("project_members", 50),
                                   ("checkpoint", "d"*64)):
            altered = deepcopy(rows)
            next(r for r in altered if r["stage"] == stage)["facts"][-1] = replacement
            with self.subTest(stage=stage), self.assertRaises(snapshot.CheckpointError):
                check.verify_graph(altered, evidence)
        with self.assertRaises(snapshot.CheckpointError):
            check.verify_graph([r for r in rows if r["stage"] != "checkpoint"], evidence)

    def test_target_file_added_during_preview_or_input_rewritten_is_detected(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home/"repos").mkdir()
        (home/"snapshot").mkdir()
        (home/"inventory.ndjson").write_bytes(b"before")
        manifest = home/"manifest.json"
        manifest.write_bytes(b"example")
        for path in (home/"repos/new", home/"snapshot/new", home/"inventory.ndjson", manifest):
            with self.subTest(path=path.name), self.assertRaises(snapshot.CheckpointError):
                check.unchanged({}, manifest, lambda: path.write_bytes(b"changed"))

    def test_empty_namespace_preflight_requires_each_collision_counter(self):
        good = dict(group_collisions=2, personal_id_changes=2, unlisted_accounts=1)
        check.namespace_counts(good)
        for key in good:
            with self.assertRaises(snapshot.CheckpointError):
                check.namespace_counts(good | {key: 0})
        with self.assertRaises(snapshot.CheckpointError):
            check.namespace_counts(good | {"unlisted_accounts": True})


if __name__ == "__main__":
    unittest.main()
