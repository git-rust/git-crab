"""Offline controls for the D06 synthetic migration client."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import ledger
import migration
import snapshot


def reports():
    entries = []
    for stage, source in migration.STEPS:
        subject = {"type": "instance"}
        if source:
            subject = {"type": "group" if source == 2 else "project", "source_id": source}
        entries.append(dict(subject=subject, stage=stage, progress="resumed",
                            target_path=migration.PATHS.get(source), depends_on=[]))
    entries[-1]["depends_on"] = [dict(subject={"type": "project", "source_id": 44}, stage="fork")]
    return entries


class Migration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = migration.offline(temp.name)
        self.manifest = self.home/"fixture.json"
        self.manifest.write_bytes(b"{}")

    def test_scoped_iids_and_receipts(self):
        migration.check_issues(migration.EXPECTED, 2)
        for key in ("project", "source", "author", "commenter", "note", "body", "title"):
            altered = copy.deepcopy(migration.EXPECTED)
            altered[0][key], altered[1][key] = altered[1][key], altered[0][key]
            with self.assertRaises(snapshot.CheckpointError):
                migration.check_issues(altered, 2)
        for key, value in (("iid", True), ("iid", 2), ("last_iid", 3)):
            with self.assertRaises(snapshot.CheckpointError):
                migration.check_issues([dict(migration.EXPECTED[0], **{key: value})], 1)

    def test_fixture_capture_digests_and_unsupported_notes(self):
        root = self.home/"snapshot"
        ids = migration.fixture(self.env, root)
        self.assertEqual(len({entry["digest"] for entry in ids.values()}), 3)
        stores = ledger.decode((root/"capture.json").read_bytes())["stores"]
        self.assertEqual(len(stores), 12)
        files = [entry for store in stores for entry in store.get("files", [])]
        self.assertEqual(len(files), len([p for p in root.rglob("*") if p.is_file()])-1)
        for entry in files:
            content = (root/entry["path"]).read_bytes()
            self.assertEqual((len(content), snapshot.digest(content)), (entry["size"], entry["sha256"]))
        inventory = [ledger.decode(row) for row in (self.home/"inventory.ndjson").read_bytes().splitlines()]
        for project in inventory[4:6]:
            evidence = project["relations"]["issue_notes"]
            self.assertEqual(evidence["records"], 2)
            self.assertEqual(evidence["accepted"], [dict(action="unsupported", reason="system_note", count=1)])

    def test_git_readback_rejects_equal_count_with_different_digest(self):
        root = self.home/"snapshot"
        ids = migration.repositories(self.env, root)
        refs = {key: str(uuid.uuid4()) for key in ids}
        (self.home/"repos").mkdir()
        for key, target in refs.items():
            snapshot.invoke(self.env, "git", "clone", "--bare", "--template=", "-q",
                            root/f"projects/{key}/project.bundle", self.home/"repos"/(target+".git"))
        migration.check_git(self.env, refs, ids)
        with self.assertRaises(snapshot.CheckpointError):
            migration.check_git(self.env, {**refs, 42: refs[43], 43: refs[42]}, ids)
        ids[42]["digest"] = ids[43]["digest"]
        with self.assertRaisesRegex(snapshot.CheckpointError, "payload"):
            migration.check_git(self.env, refs, ids)

    def test_plan_requires_fork_and_correct_routes(self):
        plan = reports()
        with patch.object(migration, "cli", return_value=ledger.encode(plan)):
            migration.plan({}, None, self.manifest)
        for i, key, value in ((-1, "depends_on", []), (3, "target_path", "crew/lib"), (2, "stage", "accounts")):
            altered = copy.deepcopy(plan)
            altered[i][key] = value
            with patch.object(migration, "cli", return_value=ledger.encode(altered)), self.assertRaises(
                    snapshot.CheckpointError):
                migration.plan({}, None, self.manifest)

    def test_report_needs_distinct_verified_projects_and_correct_progress(self):
        entries = reports()
        projects = [dict(source_project=k, target_path=v, verified=True, remaining=[])
                    for k, v in migration.PATHS.items()]
        valid = dict(steps=entries, manifest_sha256=snapshot.digest(b"{}"), ready_for_rehearsal=True,
                     status="verified", findings=[], projects=projects)

        def check(value):
            (self.home/"check.json").write_bytes(ledger.encode(value))
            with patch.object(migration, "cli"):
                migration.report({}, None, self.manifest, "check", ["resumed"]*12, verify=True)

        check(valid)
        for changed in (dict(ready_for_rehearsal=False), dict(projects=[projects[0]]*3),
                        dict(status="incomplete"), dict(manifest_sha256="a"*64), dict(findings=[{}]),
                        dict(steps=[dict(entries[0], progress="completed"), *entries[1:]])):
            with self.assertRaises(snapshot.CheckpointError):
                check(dict(valid, **changed))

    def test_refusal_requires_exact_failure_reason(self):
        with patch.object(migration.subprocess, "run") as call:
            for status, error in ((0, b"checkpoint failed"), (1, b"unrelated failure"), (-9, b"checkpoint failed")):
                call.return_value.returncode = status
                call.return_value.stderr = error
                with self.assertRaises(snapshot.CheckpointError):
                    migration.cli(self.env, "candidate", "run-migration", refusal=b"checkpoint failed")

    def test_wrong_binary_and_low_space_stop_before_new_postmaster(self):
        with patch.object(snapshot, "cluster", side_effect=AssertionError):
            with self.assertRaisesRegex(snapshot.CheckpointError, "executable"):
                migration.run(self.manifest, "0"*64, True)
            with (patch.object(migration, "prepare", return_value=({}, self.manifest)),
                  patch.object(migration, "plan"), patch.object(migration.shutil, "disk_usage") as usage):
                usage.return_value.free = 0
                with self.assertRaisesRegex(snapshot.CheckpointError, "scratch"):
                    migration.run(self.manifest, snapshot.digest(b"{}"), True)

    def test_dump_changes_and_volatile_markers(self):
        with patch.object(snapshot, "invoke", side_effect=[
            b"\\restrict x\ntable\n\\unrestrict x", b"\\restrict y\ntable\n\\unrestrict y",
            b"\\restrict y\nother\n\\unrestrict y"]):
            first = migration.state({})
            self.assertEqual(first, migration.state({}))
            self.assertNotEqual(first, migration.state({}))


if __name__ == "__main__":
    unittest.main()
