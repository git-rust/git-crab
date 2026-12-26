"""Public issue references must identify an audited target or be explicitly unassigned."""
from pathlib import Path
import unittest

from unittest.mock import patch

from public_tracking import TARGETS, audit, followup, verify_issue

ROOT = Path(__file__).resolve().parents[2]


class Tracking(unittest.TestCase):
    def test_inventory(self):
        report = audit(ROOT)
        self.assertEqual(report["web"]["issue"], 20)
        self.assertEqual(report["missing"]["native QA and schemas"]["issue"], 43)
        self.assertIsNone(report["missing"]["boards"]["issue"])

    def test_unassigned_is_different_from_unknown(self):
        self.assertEqual(followup("membership"), {"key": "membership", "issue": None})
        for key in ("typo", 14):
            with self.assertRaises(ValueError):
                followup(key)

    def test_stale_assignment(self):
        with patch.dict(TARGETS, {"frontend": 305}):
            with self.assertRaisesRegex(ValueError, "Unverified public issue"):
                audit(ROOT)

    def test_wrong_title_or_pull_request_is_rejected(self):
        for response in ({"number": 20, "title": "Unrelated work"},
                         {"number": 20, "title": "Replace GitCrab’s custom web UI with the GitLab CE frontend",
                          "pull_request": {}}):
            with self.assertRaises(ValueError):
                verify_issue(20, response)


if __name__ == "__main__":
    unittest.main()
