"""D06 refusal and evidence controls on the incomplete synthetic import."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import migration
import snapshot


class Interrupted(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.home / "manifest.json"
        self.manifest.write_bytes(b"{}")
        self.repos = self.home / "repos"
        self.repos.mkdir()
        self.source = self.home / "snapshot"
        self.tree = self.source / "projects/42/tree"
        self.tree.mkdir(parents=True)
        (self.source / "existing-accounts.tsv").write_text("20\tbob\n")
        (self.tree / "labels.ndjson").write_text('{"title":"bug"}\n')
        self.checkpoints = [
            [
                "ce-lab",
                stage,
                "instance" if not source else ("group:2" if source == 2 else f"project:{source}"),
                "a" * 64,
                None,
            ]
            for stage, source in migration.STEPS
        ]
        self.before = ledger.digest(self.manifest.read_bytes())
        self.calls = []
        self.enterContext(patch.object(migration, "state", return_value="stable"))

    def fake(self, env, binary, *args, refusal):
        self.assertEqual(args[0], "run-migration")
        self.calls.append(args)
        reason = refusal.decode()
        if "different repository storage" in reason or "approved digest" in reason:
            return
        projects = [
            dict(source_project=k, target_path=v, verified=False)
            for k, v in migration.PATHS.items()
        ]
        steps = []
        for stage, source in migration.STEPS:
            subject = {"type": "instance"}
            if source:
                subject = dict(type="group" if source == 2 else "project", source_id=source)
            steps.append(dict(subject=subject, stage=stage, progress="pending"))
        row = dict(
            status="incomplete",
            ready_for_rehearsal=False,
            error=reason,
            manifest_sha256=self.before,
            projects=projects,
            steps=steps,
        )
        args[args.index("--report") + 1].write_bytes(ledger.encode(row))

    def verify(self, index, invoke=None):
        with patch.object(migration, "cli", side_effect=invoke or self.fake):
            return migration.verify_interrupted(
                {}, "binary", self.manifest, self.checkpoints[index], index
            )

    def test_all_steps_and_changed_input_controls_are_independent(self):
        results = [self.verify(i) for i in range(12)]
        self.assertEqual(len(self.calls), 22)
        self.assertEqual([r["acknowledged"] for r in results], list(range(12)))
        self.assertEqual(
            [r["missing"] for r in results],
            [f"{key} {stage}" for _, stage, key, _, _ in self.checkpoints],
        )
        self.assertTrue(all("--verify-only" in args for args in self.calls[:12]))
        for result in results:
            self.assertEqual(result["status"], "incomplete")
            self.assertIs(result["ready_for_rehearsal"], False)
            self.assertEqual(len(result["report_sha256"]), 64)
        for verify in (True, False):
            cases = [item for item in results[-1]["rejections"] if item["verify_only"] is verify]
            self.assertCountEqual(
                [item["case"] for item in cases],
                ["accounts", "labels", "unlisted", "storage", "digest"],
            )
            for item in cases:
                if item["case"] in ("storage", "digest"):
                    self.assertEqual(item["status"], "preflight_refused")
                    self.assertNotIn("report_sha256", item)
                else:
                    self.assertEqual(item["status"], "incomplete")
                    self.assertIs(item["ready_for_rehearsal"], False)
                    self.assertEqual(len(item["report_sha256"]), 64)
        self.assertNotIn(str(self.home), str(results))
        self.assertEqual(len({args[args.index("--report") + 1] for args in self.calls}), 22)

    def test_mutations_use_copies_and_never_change_originals(self):
        seen = set()

        def check(env, binary, *args, refusal):
            source = args[args.index("--snapshot") + 1]
            repos = args[args.index("--repos") + 1]
            digest = args[args.index("--approved-sha256") + 1]
            if source != self.source:
                sub = source / "projects/42/tree"
                if (source / "existing-accounts.tsv").read_text() == "20\talice\n":
                    seen.add("accounts")
                if (sub / "labels.ndjson").read_text() == '{"title":"gub"}\n':
                    seen.add("labels")
                if (sub / "releases.ndjson").is_file():
                    seen.add("unlisted")
            elif repos != self.repos and repos.is_dir():
                seen.add("storage")
            elif digest == "0" * 64:
                seen.add("digest")
            self.assertEqual((self.source / "existing-accounts.tsv").read_text(), "20\tbob\n")
            self.assertEqual((self.tree / "labels.ndjson").read_text(), '{"title":"bug"}\n')
            self.assertFalse((self.tree / "releases.ndjson").exists())
            self.fake(env, binary, *args, refusal=refusal)

        self.verify(11, check)
        self.assertEqual(seen, {"accounts", "labels", "unlisted", "storage", "digest"})
        paths = {args[args.index("--snapshot") + 1] for args in self.calls}
        self.assertEqual(len(paths - {self.source}), 6)

    def test_rejects_repaired_or_wrong_report(self):
        for field in (
            "error",
            "manifest_sha256",
            "status",
            "ready_for_rehearsal",
            "steps",
            "subject",
            "projects",
        ):

            def corrupt(env, binary, *args, refusal):
                self.fake(env, binary, *args, refusal=refusal)
                path = args[args.index("--report") + 1]
                row = ledger.decode(path.read_bytes())
                if field == "steps":
                    row[field][0]["progress"] = "resumed"
                elif field == "subject":
                    row["steps"][1]["subject"]["type"] = "project"
                elif field == "projects":
                    row[field][0]["verified"] = True
                elif field == "ready_for_rehearsal":
                    row[field] = 0
                else:
                    row[field] = "missing checkpoint for project:44 fork"
                path.write_bytes(ledger.encode(row))

            with self.subTest(field=field), self.assertRaises(snapshot.CheckpointError):
                self.verify(3, corrupt)

    def test_unchanged_report_cannot_hide_new_checkpoint(self):
        with (
            patch.object(migration, "state", side_effect=["before", "after"]),
            self.assertRaisesRegex(snapshot.CheckpointError, "database"),
        ):
            self.verify(1)

    def test_detects_rewritten_repository_after_refusal(self):
        def rewrite(env, binary, *args, refusal):
            self.fake(env, binary, *args, refusal=refusal)
            (self.repos / "extra").write_bytes(b"changed")

        with self.assertRaisesRegex(snapshot.CheckpointError, "files"):
            self.verify(2, rewrite)

    def test_detects_write_to_alternate_storage(self):
        def mutate(env, binary, *args, refusal):
            self.fake(env, binary, *args, refusal=refusal)
            root = args[args.index("--repos") + 1]
            if root != self.repos:
                (root / "unexpected").write_bytes(b"written")

        with self.assertRaisesRegex(snapshot.CheckpointError, "storage"):
            self.verify(11, mutate)

    def test_missing_diagnostic_report_is_not_a_valid_refusal(self):
        with self.assertRaisesRegex(snapshot.CheckpointError, "missing refusal report"):
            self.verify(0, lambda *args, **kwargs: None)

    def test_digest_refusal_must_happen_before_creating_a_report(self):
        def late(env, binary, *args, refusal):
            self.fake(env, binary, *args, refusal=refusal)
            if args[args.index("--approved-sha256") + 1] == "0" * 64:
                args[args.index("--report") + 1].write_bytes(b"{}")

        with self.assertRaisesRegex(snapshot.CheckpointError, "unexpected preflight report"):
            self.verify(11, late)


if __name__ == "__main__":
    unittest.main()
