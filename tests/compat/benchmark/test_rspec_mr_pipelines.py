"""Fail closed when the QA pipeline examples or mocked setup drift."""
from collections import Counter
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import rspec
import rspec_mr_pipelines as runner


class PipelineControls(unittest.TestCase):
    def test_exact_family_and_shared_example_inclusions(self):
        names = {name for name in rspec.pinned() if name.startswith(runner.SPEC + "[")}
        self.assertEqual(len(names), 13)
        self.assertEqual(runner.MAPPING.keys(), names)
        rows = runner.expected("expected")
        self.assertEqual(len({row["observed"]["yaml"] for row in rows}), 5)
        self.assertEqual(sorted(n for row in rows for n in row["inclusion"]), [62, 70, 101, 109, 126, 134, 164, 205, 213])
        self.assertEqual(sum(row["observed"]["skip"] for row in rows), 8)
        self.assertEqual(sum(row["observed"]["gate"] for row in rows), 3)
        self.assertEqual([row["line"] for row in rows if row["observed"]["sources"] == []], [172])

    def test_positive_timing_controls_are_distinct(self):
        waiting, complete = [runner.expected(name) for name in ("expected", "completed")]
        runner.check("expected", 0, waiting[::-1])
        runner.check("completed", 0, complete)
        self.assertEqual([a["line"] for a, b in zip(waiting, complete, strict=True) if a != b], [77, 141])
        for rows, value in ((waiting, "ci_still_running"), (complete, "mergeable")):
            self.assertEqual([r["observed"]["status"] for r in rows if r["observed"]["gate"]],
                             [value, value, "ci_must_pass"])
        with self.assertRaises(ValueError):
            runner.check("expected", 0, complete)

    def test_counterexamples_require_upstream_failure_classes(self):
        reversed_rows = runner.expected("reversed")
        runner.check("reversed", 1, reversed_rows)
        self.assertEqual(Counter(row["failure"] for row in reversed_rows),
                         {runner.EXPECTATION: 11, runner.GATING: 2})
        reversed_rows[0]["failure"] = "NoMethodError"
        with self.assertRaises(ValueError):
            runner.check("reversed", 1, reversed_rows)

    def test_graphql_error_never_advances_to_merge_request(self):
        rows = runner.expected("unsupported")
        runner.check("unsupported", 1, rows)
        self.assertEqual(Counter(row["failure"] for row in rows), {None: 5, runner.SETTING: 8})
        blocked = [row for row in rows if row["failure"]]
        for row in blocked:
            self.assertEqual(row["observed"]["actions"], ["config", "graphql"])
            self.assertIs(row["observed"]["skip"], False)
        blocked[0]["observed"]["actions"].append("mr")
        with self.assertRaises(ValueError):
            runner.check("unsupported", 1, rows)

    def test_wrong_input_or_missing_results_never_pass(self):
        rows = runner.expected("expected")
        for changed in (dict(inclusion=[70]), dict(line=39.0), dict(state="pending"),
                        dict(observed=rows[0]["observed"] | {"yaml": "0" * 64}),
                        dict(observed=rows[0]["observed"] | {"sources": []}),
                        dict(observed=rows[0]["observed"] | {"skip": 0})):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                runner.check("expected", 0, [rows[0] | changed, *rows[1:]])
        for bad in ([], rows[1:], rows + rows[:1], [rows[1], *rows[1:]]):
            with self.assertRaises(ValueError):
                runner.check("expected", 0, bad)
        for code in (True, False, 0, 2):
            with self.assertRaises(ValueError):
                runner.check("reversed", code, runner.expected("reversed"))

    def test_runner_requires_a_fresh_report_per_control(self):
        with tempfile.TemporaryDirectory() as work, patch("rspec_mr_pipelines.subprocess.run") as start:
            root = Path(work)
            start.return_value.returncode = 0
            (root / "expected.json").write_bytes(ledger.encode(runner.expected("expected")))
            report = {"controls": {}}
            with self.assertRaises((ValueError, FileNotFoundError)):
                runner.controls(root / "qa", {}, report)
            self.assertEqual(report["stage"], "completed")
            self.assertEqual(list(report["controls"]), ["expected"])

    def test_synthetic_project_does_not_count_as_product_evidence(self):
        summary = runner.summary(dict(gitcrab_sha="1" * 40, plan_sha256="b" * 64, approved=True))
        self.assertEqual(summary["transport"], "in_memory")
        self.assertEqual(summary["source_blob"], runner.BLOB)
        self.assertEqual(summary["product_attempts"], 0)
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertIs(summary["pair_verified"], False)


if __name__ == "__main__":
    unittest.main()
