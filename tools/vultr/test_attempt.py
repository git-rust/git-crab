"""Check the read-only Actions guard with a local gh fixture."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class Attempt(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gh = self.path / "gh"
        gh.write_text("""#!/bin/bash
[[ $1 == api && $2 == repos/git-rust/git-crab/actions/runs/52554870142/attempts/2 ]] || exit 1
printf '%s' "$RESPONSE"
""")
        gh.chmod(0o700)
        (self.path / "jq").symlink_to(shutil.which("jq"))
        self.completed = dict(id=52554870142, run_attempt=2, status="completed", event="workflow_dispatch",
                              head_branch="main", path=".github/workflows/benchmark.yml",
                              head_repository={"full_name": "git-rust/git-crab"})

    def guard(self, *, attempt="2", **changes):
        env = dict(PATH=str(self.path), GITHUB_REPOSITORY="git-rust/git-crab",
                   FINISHED_ID="52554870142", FINISHED_ATTEMPT=attempt,
                   RESPONSE=json.dumps(self.completed | changes))
        script = Path(__file__).with_name("check-attempt.sh")
        return subprocess.run(["/bin/bash", script], env=env, capture_output=True, timeout=5).returncode

    def test_completed_attempt(self):
        self.assertEqual(self.guard(), 0)

    def test_wrong_workflow_identity_or_running_attempt(self):
        for change in (dict(status="in_progress"), dict(run_attempt=1), dict(path="other.yml"),
                       dict(event="pull_request"), dict(head_branch="other"),
                       dict(head_repository={"full_name": "other/repo"})):
            with self.subTest(change=change):
                self.assertEqual(self.guard(**change), 1)

    def test_partial_or_malformed_selection(self):
        for value in ("", "0", "02", "../1"):
            with self.subTest(value=value):
                self.assertEqual(self.guard(attempt=value), 2)
