"""R02 changes against disposable Git histories and a private five-case ledger."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ledger
import shard_focus as focus
import shards
from test_shards import fixture


class RevisionFocus(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env, stderr=subprocess.DEVNULL,
                                       timeout=10).decode().strip()

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "--allow-empty", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home), LC_ALL="C",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.git("init", "--template=", "--initial-branch=base", "-q")
        self.source = self.repo / "src"
        self.source.mkdir()
        self.rest = self.source / "rest.rs"
        self.rest.write_text("one")
        self.base = self.commit()
        (self.run, self.scope, self.profile, self.bindings), _, _ = fixture()

    def pin(self, head):
        self.scope.update(gitcrab_sha=head)
        self.run.update(gitcrab_sha=head, scope_sha256=shards.digest(self.scope))
        return shards.digest(shards.schedule(self.run, self.scope, self.profile, self.bindings))

    def plan(self):
        head = self.commit()
        pin = self.pin(head)
        result = focus.focus(self.repo, self.base, head, pin, self.run, self.scope, self.profile, self.bindings, 3)
        self.assertEqual(result["schedule_sha256"], shards.digest(result["schedule"]))
        self.assertFalse(result["executed"] or result["release"] or result["behavioral_passes"])
        return result

    def test_rename_invalidates_both_consumers_and_setup(self):
        self.rest.rename(self.source / "git.rs")
        result = self.plan()
        self.assertEqual(result["changed_count"], 2)
        plan = result["schedule"]
        self.assertEqual(plan["omitted"], ["perf"])
        self.assertEqual([[job["case_id"] for job in wave] for wave in plan["waves"]],
                         [["prepare"], ["git", "rest"], ["readback"]])
        self.assertEqual(plan["deadline_s"], 180)
        self.assertNotEqual(result["schedule_sha256"], result["full_sha256"])

    def test_delete_or_mode_only_change_includes_readback(self):
        self.rest.chmod(0o755)
        self.assertEqual(self.plan()["schedule"]["omitted"], ["git", "perf"])
        self.rest.unlink()
        self.assertEqual(self.plan()["schedule"]["omitted"], ["git", "perf"])

    def test_capacity_is_dedicated_and_keeps_attempts(self):
        (self.source / "perf.rs").write_text("new")
        schedule = self.plan()["schedule"]
        self.assertEqual(schedule["omitted"], ["git", "readback", "rest"])
        job, = schedule["waves"][-1]
        self.assertTrue(job["dedicated"])
        self.assertEqual((job["attempts"], job["legs"]), (2, ["A", "B"]))

    def test_empty_shared_and_unmapped_changes_force_a_full_plan(self):
        self.assertTrue(self.plan()["schedule"]["full"])
        for name in ("Cargo.lock", ".gitattributes", ".gitmodules"):
            (self.repo / name).write_text("# fixture")
            self.bindings["rest"]["inputs"].append(name)
            self.assertTrue(self.plan()["schedule"]["full"])
            (self.repo / name).unlink()
        (self.repo / "unknown").write_text("fixture")
        self.assertTrue(self.plan()["schedule"]["full"])

    def test_nul_separators_and_non_utf8_paths(self):
        special = "src/line\nbreak.rs"
        (self.repo / special).write_text("one")
        self.bindings["git"]["inputs"].append(special)
        result = self.plan()
        self.assertEqual(result["changed_count"], 1)
        self.assertEqual(result["schedule"]["omitted"], ["perf", "readback", "rest"])
        (self.source / os.fsdecode(b"unmapped-\\xff")).write_text("two")
        self.assertTrue(self.plan()["schedule"]["full"])

    def test_reject_wrong_head_or_schedule_before_diff(self):
        self.rest.write_text("two")
        head = self.commit()
        pin = self.pin(head)
        with patch.object(focus, "changed") as diff:
            for candidate, expected in ((self.base, pin), (head, "a"*64)):
                with self.assertRaises(ValueError):
                    focus.focus(self.repo, self.base, candidate, expected, self.run, self.scope,
                                self.profile, self.bindings, 3)
            diff.assert_not_called()

    def test_require_full_commit_ids_and_ancestry(self):
        self.rest.write_text("two")
        head = self.commit()
        for old, new in (("HEAD", head), (self.base[:8], head), (head, self.base),
                         (self.git("rev-parse", "HEAD^{tree}"), head), ("f"*40, head)):
            with self.subTest(old=old), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                focus.changed(self.repo, old, new)

    def test_ignore_index_worktree_and_inherited_git_directory(self):
        self.rest.write_text("two")
        head = self.commit()
        (self.source / "git.rs").write_text("unrelated")
        self.git("add", "src/git.rs")
        self.rest.write_text("three")
        with patch.dict(os.environ, {"GIT_DIR": str(self.home / "missing")}):
            self.assertEqual(focus.changed(self.repo, self.base, head), [b"src/rest.rs"])

    def test_write_replay_and_reject_mutated_inputs_or_output(self):
        self.rest.write_text("two")
        head = self.commit()
        folder = self.home / "scope"
        folder.mkdir()
        row = ledger.encode(dict(kind="rest", id="synthetic", exclusion=None, required_legs=["A"],
                                 scenario_ids=["rest"], disposition="required"))
        (folder / "inventory.jsonl").write_bytes(row)
        self.scope.update(counts={"rest": 1}, plan_sha256=ledger.digest(row))
        self.run.update(plan_sha256=self.scope["plan_sha256"])
        pin = self.pin(head)
        (folder / "scope.lock.json").write_bytes(ledger.encode(self.scope))
        out = self.home / "result"
        args = ["--scope", str(folder), "--head", head, "--base", self.base, "--out", str(out),
                "--schedule-sha256", pin, "--parallel", "3"]
        for key in ("run", "profile", "bindings"):
            path = self.home / key
            path.write_bytes(ledger.encode(getattr(self, key)))
            args.extend(["--"+key, str(path)])
        with (patch.object(ledger, "ROOT", self.repo), redirect_stdout(io.StringIO()) as summary,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(focus.main(["write", *args]), 0)
            self.assertEqual(focus.main(["verify", *args]), 0)
            self.assertEqual(focus.main(["write", *args]), 2)
            saved = out.read_bytes()
            out.write_bytes(saved + b" ")
            self.assertEqual(focus.main(["verify", *args]), 2)
            out.write_bytes(saved)
            (folder / "inventory.jsonl").write_bytes(row + row)
            self.assertEqual(focus.main(["verify", *args]), 2)
        self.assertNotIn(str(self.home), summary.getvalue() + errors.getvalue())
        self.assertNotIn("src/rest.rs", str(saved))


if __name__ == "__main__":
    unittest.main()
