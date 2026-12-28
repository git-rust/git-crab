"""Inject faults only into fresh D07 receivers after their first restore."""
import os
import unittest
from unittest.mock import patch

import ledger
import rollback
import snapshot


@unittest.skipUnless(os.getenv("GITCRAB_ROLLBACK_TEST") == "1", "opt in to disposable PostgreSQL and Git")
class Rollback(unittest.TestCase):
    def test_confirmed_and_ambiguous_operations_survive(self):
        report = rollback.exercise()
        self.assertEqual(report["independent_clusters"], 3)
        self.assertEqual((report["explicit_acknowledgements"], report["confirmed_by_read"]), (2, 1))
        self.assertEqual(report["delta"]["deleted_refs"], ["refs/heads/topic"])
        self.assertEqual(len(set(report["accepted"])), 3)
        self.assertEqual(report["accepted"], report["recovered"])
        self.assertEqual(report["accepted"], report["rolled_back"])
        self.assertEqual(report["client_sha256"], ledger.digest(b"".join(
            ledger.encode(entry) for entry in report["client_events"])))
        self.assertEqual(set(report["execution"].values()), {"not_run"})
        self.assertEqual(report["live_ce"], "not_run")
        self.assertEqual(report["readiness"], "unresolved")
        times = report["measured_ns"]
        self.assertGreater(times["receiver_fence"], 0)
        self.assertGreater(times["rollback_to_read"], times["receiver_fence"])
        self.assertGreater(times["rollback_to_write"], times["rollback_to_read"])

    def test_lost_duplicate_and_extra_effects(self):
        original = rollback.apply_delta

        def inject(env, *args):
            original(env, *args)
            snapshot.sql(env, """DELETE FROM projects WHERE id=3;
                DELETE FROM outbox WHERE id=14;
                INSERT INTO outbox VALUES (17,'write-4',true), (18,'unapproved',true)""")

        with patch.object(rollback, "apply_delta", inject), self.assertRaises(rollback.Mismatch) as failed:
            rollback.exercise()
        self.assertEqual(failed.exception.leg, "rolled_back")
        kinds = {(row["operation"], row["kind"]) for row in failed.exception.discrepancies}
        self.assertIn(("write-3", "lost"), kinds)
        self.assertIn(("write-4", "duplicate"), kinds)
        self.assertIn(("unapproved", "unauthorized"), kinds)

    def test_damaged_delta_stops_before_writes(self):
        original = rollback.apply_delta

        def damage(env, home, base, delta, data):
            with patch.object(snapshot, "git", side_effect=AssertionError), patch.object(
                    snapshot, "invoke", side_effect=AssertionError):
                original(env, home, base, delta, data+b"damaged")

        with patch.object(rollback, "apply_delta", damage), self.assertRaisesRegex(
                snapshot.CheckpointError, "unverified delta"):
            rollback.exercise()


if __name__ == "__main__":
    unittest.main()
