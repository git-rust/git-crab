"""Offline D06 controls for writes committed before a coordinator acknowledgement."""
import copy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import migration
import migration_boundaries as boundaries
import snapshot


class Boundaries(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.home / "manifest.json"
        self.manifest.write_bytes(b"{}")
        self.ids = {n: dict(commit=f"{n:040x}") for n in (42, 43, 44)}
        files = ["accounts.ndjson", "existing-accounts.tsv", "groups/2/2.json", "groups/2/3.json",
                 "groups/2/_all.ndjson", "groups/2/3/members.ndjson"]
        for stage, source in migration.STEPS[2:]:
            if stage != "fork":
                name = "project.bundle" if stage == "repository" else f"tree/{stage}.ndjson"
                files.append(f"projects/{source}/{name}")
        for name in files:
            path = self.home / "snapshot" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
        self.audit = boundaries.Audit(self.manifest, "a"*64, self.ids)

    def capture(self, index):
        def row(stage, source, facts, target):
            return dict(stage=stage, source=source, facts=copy.deepcopy(facts), target=str(target))
        rows = [row("run", None, ["ce-lab", ledger.digest(b"{}"), "a"*64, str(self.home / "repos")], "start")]
        count = min(index + 1, len(migration.STEPS))
        rows.append(row("counts", None, boundaries.counts(count), "counts"))
        for order, step in enumerate(migration.STEPS[:count]):
            if order < index:
                rows.append(row("checkpoint", None, self.audit.checkpoints[order], f"ack-{order}"))
            for k, item in enumerate(boundaries.WRITES[step]):
                rows.append(row(*step, item, f"{order}-{k}"))
        return rows

    def reject(self, rows, index):
        with self.assertRaises(snapshot.CheckpointError):
            self.audit.observe(index, rows)

    def advance(self, limit):
        for index in range(limit):
            self.audit.observe(index, self.capture(index))

    def test_all_twelve_boundaries_and_last_resume(self):
        self.assertEqual(list(boundaries.WRITES), migration.STEPS)
        self.advance(13)
        summary = self.audit.summary()
        self.assertEqual([r["acknowledged"] for r in summary["observations"]], list(range(13)))
        self.assertEqual([r["written"] for r in summary["observations"]], [*range(1, 13), 12])
        self.assertNotIn(str(self.home), str(summary))
        self.assertNotIn("ack-", str(summary))

    def test_reordered_rows_and_fresh_receiver_ids_keep_the_same_redacted_projection(self):
        other = boundaries.Audit(self.manifest, "a"*64, self.ids)
        for index in range(13):
            rows = self.capture(index)
            self.audit.observe(index, rows)
            for row in rows:
                row["target"] = "other-" + row["target"]
            other.observe(index, rows[::-1])
        self.assertEqual(self.audit.summary(), other.summary())
        self.assertEqual(self.audit.observations[-1]["objects"], 16)
        self.assertEqual(len({r["projection_sha256"] for r in other.observations}), 13)

    def test_retyped_acknowledgement_is_not_a_checkpoint_index(self):
        self.advance(1)
        self.reject(self.capture(1), True)

    def test_importer_reads_every_boundary_before_starting_the_next_process(self):
        events = []

        def read(env, sql):
            self.assertEqual(sql, boundaries.SQL)
            index = len(events) // 5
            events.append(("read", index))
            return self.capture(index)

        def inject(env, sql):
            if sql == "UPDATE d06_boundary SET stop_at=-1":
                events.append(("disarm", len(events) // 5))

        def verify(env, binary, manifest, checkpoint, index):
            self.assertEqual(checkpoint, self.audit.checkpoints[index])
            events.append(("verify", index))
            return index

        def stop(env, binary, manifest, label, progress, *, interrupted):
            self.assertTrue(interrupted)
            events.append(("stop", int(label.split("-")[1])))

        with (patch.object(snapshot, "sql", side_effect=inject), patch.object(migration, "report", side_effect=stop),
              patch.object(migration, "verify_interrupted", side_effect=verify),
              patch.object(migration, "records", side_effect=read)):
            proof = migration.interrupt_each({}, "binary", self.manifest, self.audit)
        self.assertEqual(proof, list(range(12)))
        self.assertEqual(events, [(event, i) for i in range(12)
                                  for event in ("stop", "read", "disarm", "verify", "read")])

    def test_replaced_receipt_after_verify_stops_before_new_import(self):
        actual = self.capture(0)
        modified = copy.deepcopy(actual)
        modified[-1]["target"] += "-changed"
        with (patch.object(snapshot, "sql"), patch.object(migration, "report") as stop,
              patch.object(migration, "verify_interrupted"),
              patch.object(migration, "records", side_effect=[actual, modified]),
              self.assertRaisesRegex(snapshot.CheckpointError, "changed receipts")):
            migration.interrupt_each({}, "binary", self.manifest, self.audit)
        stop.assert_called_once()

    def test_skip_missing_write_and_premature_acknowledgement(self):
        self.advance(2)
        rows = self.capture(2)
        self.reject(rows[:-1], 2)
        self.reject(self.capture(3), 2)
        self.reject(rows + [rows[-1]], 2)
        self.reject(self.capture(4), 4)
        with self.assertRaises(snapshot.CheckpointError):
            self.audit.summary()

    def test_run_must_bind_manifest_binary_storage_and_instance(self):
        for field in range(4):
            rows = self.capture(0)
            rows[0]["facts"][field] = "other"
            self.reject(rows, 0)

    def test_checkpoint_keys_inputs_and_results_are_independent(self):
        self.advance(3)
        for field in range(5):
            rows = self.capture(3)
            checkpoint = [r for r in rows if r["stage"] == "checkpoint"][-1]
            checkpoint["facts"][field] = "0"*64
            self.reject(rows, 3)

    def test_prior_receipt_and_target_must_survive_restart(self):
        self.advance(4)
        for stage in ("run", "checkpoint", "accounts", "groups", "repository"):
            rows = self.capture(4)
            next(r for r in rows if r["stage"] == stage)["target"] = "replacement"
            self.reject(rows, 4)

    def test_equal_counts_cannot_hide_scope_grant_or_author_drift(self):
        self.advance(11)
        for stage in ("accounts", "groups", "project_members", "labels", "issues", "fork", "merge_requests"):
            rows = self.capture(11)
            item = next(r for r in rows if r["stage"] == stage)
            item["facts"][-1] = "changed"
            self.reject(rows, 11)
        rows = self.capture(11)
        author = next(r for r in rows if r["stage"] == "issues")
        author["facts"][2] = "bob"
        self.reject(rows, 11)
        rows = self.capture(11)
        left, right = [row for row in rows if row["stage"] == "issues"]
        left["source"], right["source"] = right["source"], left["source"]
        self.reject(rows, 11)

    def test_duplicate_effect_and_retyped_count_are_never_silent(self):
        self.advance(8)
        for name, value in (("ci_jobs", 1), ("notification_deliveries", 1), ("issues", True),
                            ("gitlab_issue_note_imports", 2), ("reviews", 1)):
            rows = self.capture(8)
            rows[1]["facts"][name] = value
            self.reject(rows, 8)

    def test_original_inputs_and_git_tips_are_bound_before_first_write(self):
        rows = self.audit.checkpoints
        self.assertEqual(rows[7][3], ledger.digest(b"projects/42/tree/labels.ndjson"))
        self.assertEqual(rows[10][3], ledger.digest(b"{}"))
        self.assertEqual(rows[2][3], ledger.digest(ledger.digest(b"projects/42/project.bundle").encode()))
        self.assertEqual(rows[0][4], ledger.digest(b'[{"1":"alice","20":"bob"},[]]'))
        self.assertEqual([i for i, row in enumerate(rows) if row[4] is not None], [0, 2, 3, 4])
        self.ids[44]["commit"] = "e"*40
        (self.home / "snapshot/groups/2/3/members.ndjson").write_bytes(b"changed")
        updated = boundaries.Audit(self.manifest, "a"*64, self.ids)
        self.assertEqual([i for i, pair in enumerate(zip(rows, updated.checkpoints)) if pair[0] != pair[1]], [1, 4])

    def test_result_pins_match_git_bytes_from_each_fixture_bundle(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            env = migration.offline(work)
            ids = migration.fixture(env, folder / "snapshot")
            for project in (42, 43, 44):
                repo = folder / f"{project}.git"
                bundle = folder / f"snapshot/projects/{project}/project.bundle"
                snapshot.invoke(env, "git", "clone", "--bare", "--template=", "-q", bundle, repo)
                head = snapshot.invoke(env, "git", "--git-dir", repo, "symbolic-ref", "HEAD")
                refs = snapshot.invoke(env, "git", "--git-dir", repo, "for-each-ref", "--sort=refname",
                                       "--format=%(refname)%00%(objectname)", "refs/heads/", "refs/tags/")
                digest = hashlib.sha256(head+b"\0"+refs).digest()
                expected = ledger.digest(b"forge:preserve-gitlab-project-id:v1\0" +
                                         project.to_bytes(8, "big") + b"ce-lab\0" + digest)
                self.assertEqual(boundaries.repository_result(project, ids), expected)

    def test_relation_checkpoint_requires_no_result_even_on_the_final_ack(self):
        self.advance(12)
        rows = self.capture(12)
        last = [r for r in rows if r["stage"] == "checkpoint"][-1]
        last["facts"][4] = "e"*64
        self.reject(rows, 12)


if __name__ == "__main__":
    unittest.main()
