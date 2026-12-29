"""F04 repeatability controls for complete local observations."""
from argparse import Namespace
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fixtures
import fixtures_repeat as repeat
import ledger

BINARY = "a"*64


def captures(profile="populated"):
    results = []
    for i, seed in enumerate(repeat.SEEDS):
        graph = fixtures.plan(seed, profile, 0)
        order = list(reversed(range(len(graph["issues"]))))
        reads = repeat.expected(graph, order)
        results.append(dict(seed=seed, plan_sha256=fixtures.checksum(graph),
                            databases={s: ledger.digest(f"{i}{s}".encode()) for s in fixtures.SIDES},
                            readbacks={s: deepcopy(reads) for s in fixtures.SIDES},
                            access={s: deepcopy(graph["roles"]) for s in fixtures.SIDES}))
    return results


def review(rows):
    return repeat.review(rows, "populated", 0, BINARY)


class RepeatTests(unittest.TestCase):
    def test_profiles_and_repeated_seeds(self):
        for name in fixtures.PROFILES:
            report = repeat.review(captures(name), name, 0, BINARY)
            self.assertTrue(report["reproducible"])
            self.assertEqual(report["outcome"], "local_match")
            self.assertEqual(report["behavioral_passes"], 0)
            self.assertFalse(report["paired"])

    def test_equal_role_failures_stay_visible(self):
        rows = captures()
        for row in rows:
            for roles in row["access"].values():
                roles["admin"]["private"] = 404
        report = review(rows)
        self.assertTrue(report["reproducible"])
        self.assertEqual(report["outcome"], "difference")
        self.assertEqual(len(report["differences"]), 6)

    def test_single_changed_role_fails_repeatability(self):
        rows = captures()
        rows[1]["access"]["candidate"]["guest"]["private"] = 403
        report = review(rows)
        self.assertFalse(report["reproducible"])
        self.assertEqual(len(report["differences"]), 1)

    def test_duplicate_cluster_and_replayed_attempt_refused(self):
        for i in (0, 1, 2):
            rows = captures()
            rows[i]["databases"]["candidate"] = rows[0]["databases"]["reference"]
            with self.assertRaises(ValueError):
                review(rows)
        rows = captures()
        rows[1] = deepcopy(rows[0])
        with self.assertRaises(ValueError):
            review(rows)

    def test_wrong_seed_order_missing_attempt_and_wrong_shard(self):
        rows = captures()
        for changed in (rows[:2], rows[::-1], rows + [rows[-1]]):
            with self.assertRaises(ValueError):
                review(changed)
        with self.assertRaises(ValueError):
            repeat.review(rows, "populated", 1, BINARY)

    def test_both_origins_with_same_damaged_content_rejected(self):
        for key, value in (("git_sha256", "a"*64), ("issue_order", [0]*21), ("issue_order", [False, *range(1, 21)]),
                           ("issues_sha256", "a"*64), ("private", "token")):
            rows = captures()
            for side in fixtures.SIDES:
                rows[0]["readbacks"][side][key] = value
            with self.assertRaises(ValueError):
                review(rows)

    def test_changed_issue_order_and_mixed_origin(self):
        rows = captures()
        graph = fixtures.plan(35, "populated", 0)
        read = repeat.expected(graph, list(range(21)))
        rows[1]["readbacks"]["candidate"] = read
        with self.assertRaises(ValueError):
            review(rows)
        rows[1]["readbacks"]["reference"] = read
        report = review(rows)
        self.assertFalse(report["reproducible"])
        self.assertEqual(report["outcome"], "difference")

    def test_verify_offline_rejects_rehashed_false_success(self):
        rows = captures()
        rows[1]["access"]["candidate"]["developer"]["private"] = 404
        record = review(rows)
        with tempfile.TemporaryDirectory() as folder, patch.object(repeat.local, "installation") as open_lab:
            path = Path(folder) / "repeat"
            path.write_bytes(ledger.encode(record))
            args = Namespace(binary_sha256=BINARY, verify=path, sha256=ledger.digest(path.read_bytes()),
                             profile="populated", shard=0)
            self.assertEqual(repeat.run(args)["outcome"], "difference")
            path.write_bytes(ledger.encode(dict(record, differences=[], outcome="local_match")))
            with self.assertRaises(ValueError):
                repeat.run(args)
            args.sha256 = ledger.digest(path.read_bytes())
            with self.assertRaises(ValueError):
                repeat.run(args)
            open_lab.assert_not_called()

    def test_reused_cluster_rejected_before_writes(self):
        graph = fixtures.plan(35)
        with patch.object(repeat.local, "installation"), patch.object(repeat, "database", side_effect=["a"*64, "b"*64]), \
                patch.object(fixtures, "provision") as provision:
            with self.assertRaises(ValueError):
                repeat.attempt(Path("server"), graph, {"b"*64})
            provision.assert_not_called()

    def test_reject_foreign_fields_and_incomplete_identity(self):
        for key, value in (("secret", "canary"), ("databases", {}), ("seed", True), ("readbacks", {})):
            rows = captures()
            rows[1][key] = value
            with self.assertRaises(ValueError):
                review(rows)


if __name__ == "__main__":
    unittest.main()
