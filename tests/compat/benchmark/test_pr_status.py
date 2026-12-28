"""R02. Exercise the unmodified PR runner with a disposable multi-module inventory."""
import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
MODULE = """import unittest

class Probe(unittest.TestCase):
    def test_synthetic(self):
        print("private-synthetic-output")
        {action}
"""
ACTIONS = {
    "ok": "pass",
    "last": "pass",
    "failed": 'self.fail("private-synthetic-failure")',
    "skipped": 'self.skipTest("private-synthetic-skip")',
    "partial": "pass",
    "missing": 'self.fail("missing prerequisite should prevent execution")',
    "manual": 'self.fail("outside the PR tier")',
}


class PrStatus(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.home / "checkout"
        self.runner = self.repo / "scripts/compat.py"
        self.runner.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "scripts/compat.py", self.runner)
        self.directory = self.repo / "tests/compat/benchmark"
        self.directory.mkdir(parents=True)
        self.empty_path = self.home / "empty-path"
        self.empty_path.mkdir()

    def invoke(self, names, output):
        # The runner starts unittest with sys.executable. An empty PATH makes the
        # synthetic Git dependency unavailable without consulting installed tools.
        fields = ("name", "source", "tier", "expected", "area", "lifecycle", "needs", "via", "arguments")
        with (self.repo / "tests/scenarios.tsv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, delimiter="\t")
            writer.writerow(fields)
            for name in names:
                module = self.directory / f"test_{name}.py"
                module.write_text(MODULE.format(action=ACTIONS[name]), encoding="utf-8")
                writer.writerow((f"compat.benchmark.test_{name}", module.relative_to(self.repo).as_posix(),
                                 "manual" if name == "manual" else "pr", 2 if name == "partial" else 1,
                                 "benchmark-shards", "fixture", "git,python" if name == "missing" else "python",
                                 "-", "-"))
        return subprocess.run(
            [sys.executable, "-B", self.runner, "run", "--tier", "pr", "--timeout", "10", "--output", output],
            cwd=self.repo, env=dict(PATH=str(self.empty_path), HOME=str(self.home), TMPDIR=str(self.home)),
            timeout=30, capture_output=True, check=False,
        )

    def verify(self, cases, status, *, destination="summary"):
        output = self.home / destination
        result = self.invoke(cases, output)
        self.assertEqual(result.returncode, status)
        raw = (output / "summary.json").read_bytes()
        rows = json.loads(raw)
        self.assertEqual(rows, [json.loads(line) for line in result.stdout.splitlines()])
        self.assertNotIn(b"private-synthetic", raw + result.stdout + result.stderr)
        self.assertEqual([r["name"] for r in rows],
                         ["compat.benchmark.test_" + name for name in cases if name != "manual"])
        self.assertEqual([r["expected"] for r in rows], [2 if n == "partial" else 1 for n in cases if n != "manual"])
        self.assertEqual(result.returncode, next((r["exit"] for r in rows if r["exit"]), 0))
        return [(r["status"], r["executed"], r["exit"], r.get("prerequisites")) for r in rows]

    def test_only_selected_modules_can_pass(self):
        rows = self.verify(["ok", "manual", "last"], 0)
        self.assertEqual(rows, [("passed", 1, 0, None)] * 2)

    def test_one_failure_cannot_be_hidden_by_another_success(self):
        for order in (["failed", "ok"], ["ok", "failed"]):
            with self.subTest(order=order):
                rows = self.verify(order, 1, destination=order[0])
                self.assertEqual(rows[order.index("failed")], ("failed", 0, 1, None))
                self.assertEqual(rows[order.index("ok")], ("passed", 1, 0, None))

    def test_all_failures_survive_the_final_pass(self):
        rows = self.verify(["missing", "failed", "skipped", "partial", "last"], 2)
        self.assertEqual(rows, [
            ("missing", 0, 2, ["git"]),
            ("failed", 0, 1, None),
            ("count-mismatch", 0, 1, None),
            ("count-mismatch", 1, 1, None),
            ("passed", 1, 0, None),
        ])

    def test_later_missing_prerequisite_preserves_first_failure(self):
        rows = self.verify(["failed", "missing", "last"], 1)
        self.assertEqual(rows, [("failed", 0, 1, None), ("missing", 0, 2, ["git"]), ("passed", 1, 0, None)])

    def test_previous_success_cannot_be_reused_as_new_output(self):
        self.verify(["ok"], 0)
        output = self.home / "summary"
        previous = (output / "summary.json").read_bytes()
        rejected = self.invoke(["failed"], output)
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(rejected.stdout, b"")
        self.assertEqual((output / "summary.json").read_bytes(), previous)
        self.assertEqual(self.verify(["failed"], 1, destination="new"), [("failed", 0, 1, None)])


if __name__ == "__main__":
    unittest.main()
