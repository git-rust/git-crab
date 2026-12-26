"""Offline checks for the pinned CE job's private test-output parser."""

import json
from pathlib import Path
import runpy
import unittest

evidence = runpy.run_path(str(Path(__file__).with_name("test-ce-rollback.py")))["evidence"]
SUMMARY = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 200 filtered out"
REPORT = {"ce": "19.6.2", "ce_revision": "1d622aeef06", "lost_logical_writes": 0,
          "before_write_ms": 3, "freeze_to_verified_ce_ms": 4, "private_fixture": "never log"}


def sample(summary=SUMMARY, **changes):
    return "rollback report " + json.dumps(REPORT | changes) + "\n" + summary


class Evidence(unittest.TestCase):
    def test_exact_case_only(self):
        for log in ["", SUMMARY, sample() + "\n" + sample(), sample(ce="19.6.1"), sample(ce_revision="unknown"),
                    sample(lost_logical_writes=1), sample(SUMMARY.replace("1 passed", "0 passed")),
                    sample(SUMMARY.replace("0 ignored", "1 ignored")), sample(SUMMARY.replace("1 passed", "2 passed"))]:
            with self.assertRaises(ValueError):
                evidence(log)

    def test_no_private_output(self):
        report = evidence(sample())
        self.assertEqual(report["passed"], 1)
        self.assertNotIn("never log", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
