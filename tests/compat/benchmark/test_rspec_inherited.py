"""Offline checks for the native inherited membership expectation control."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import rspec
import rspec_inherited as inherited


class Inheritance(unittest.TestCase):
    def test_locked_declarations_and_direction(self):
        self.assertLessEqual(inherited.MAPPING.keys(), rspec.pinned())
        rows = inherited.expected("expected")
        self.assertEqual([r["line"] for r in rows], [45, 61, 112, 123])
        self.assertEqual([r["operation"]["status"] for r in rows], [201, 201, 403, 403])
        self.assertEqual([r["operation"]["operation"] for r in rows], ["file", "commit"]*2)
        inherited.check("expected", 0, rows[::-1])
        inherited.check("reversed", 1, inherited.expected("reversed"))

    def test_missing_duplicate_or_unplanned_example(self):
        rows = inherited.expected("expected")
        for invalid in ([], rows[:-1], [rows[1], *rows[1:]], rows + rows[:1]):
            with self.assertRaises(ValueError):
                inherited.check("expected", 0, invalid)

    def test_selection_role_or_output_drift(self):
        rows = inherited.expected("expected")
        for patch_row in (dict(state="pending"), dict(line=45.0), dict(failure="fixture error"),
                          dict(operation=dict(rows[0]["operation"], membership="subgroup")),
                          dict(operation=dict(rows[0]["operation"], status=403)),
                          dict(operation=dict(rows[0]["operation"], operation="commit"))):
            with self.subTest(patch=patch_row), self.assertRaises(ValueError):
                inherited.check("expected", 0, [rows[0] | patch_row, *rows[1:]])

    def test_faulty_fixture_is_not_an_expected_failure(self):
        bad = inherited.expected("reversed")
        for code in (0, 2, True):
            with self.assertRaises(ValueError):
                inherited.check("reversed", code, bad)
        bad[0]["failure"] = "NoMethodError"
        with self.assertRaises(ValueError):
            inherited.check("reversed", 1, bad)
        with self.assertRaises(ValueError):
            inherited.check("reversed", 1, inherited.expected("expected"))

    def test_no_product_or_transfer_credit(self):
        summary = inherited.summary(dict(gitcrab_sha="1"*40, plan_sha256="b"*64, approved=True))
        self.assertEqual(summary["transport"], "in_memory")
        self.assertEqual(summary["product_attempts"], 0)
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertIs(summary["pair_verified"], False)

    def test_missing_native_runner_does_not_invent_an_observation(self):
        state = {}
        with tempfile.TemporaryDirectory() as work, patch("rspec_inherited.subprocess.run",
                                                          side_effect=FileNotFoundError("bundle")):
            with self.assertRaises(FileNotFoundError):
                inherited.controls(Path(work), {}, state)
        self.assertEqual(state, {"stage": "expected"})

    def test_placeholder_receipts_are_rejected(self):
        state = {}
        with tempfile.TemporaryDirectory() as work, patch("rspec_inherited.subprocess.run") as start:
            start.return_value.returncode = 0
            (Path(work) / "expected.json").write_bytes(ledger.encode([]))
            with self.assertRaises(ValueError):
                inherited.controls(Path(work) / "qa", {}, state)
        self.assertEqual(state, {"stage": "expected"})


if __name__ == "__main__":
    unittest.main()
