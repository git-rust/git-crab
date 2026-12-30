"""Public issue references must identify an audited target or be explicitly unassigned."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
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

        with TemporaryDirectory() as work:
            checkout = Path(work)
            (checkout / "tests").symlink_to(ROOT / "tests", target_is_directory=True)
            (checkout / "tools/ce").mkdir(parents=True)
            self.assertEqual(audit(checkout), report)
            with self.assertRaisesRegex(ValueError, "git submodule update"):
                audit(checkout, benchmark=True)

            companion = checkout / "tools/ce"
            (companion / ".git").touch()
            coverage = companion / "benchmark/tools/e8/coverage.json"
            coverage.parent.mkdir(parents=True)
            labels = list(report["missing"])
            coverage.write_text(json.dumps({"missing": labels}))
            with patch("public_tracking.subprocess.check_output", side_effect=[b"pin", b"other"]):
                with self.assertRaisesRegex(ValueError, "pinned tools/ce"):
                    audit(checkout, benchmark=True)
            with patch("public_tracking.subprocess.check_output", return_value=b"pin"):
                self.assertEqual(audit(checkout, benchmark=True), report)
                coverage.write_text(json.dumps({"missing": labels + labels[:1]}))
                with self.assertRaisesRegex(ValueError, "exchange rehearsal gaps"):
                    audit(checkout)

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
