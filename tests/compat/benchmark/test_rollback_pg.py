"""Inject faults only into fresh D07 receivers."""
import os
import unittest
from unittest.mock import patch

import ledger
import rollback
import rollback_budgets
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
        self.assertEqual(report["accepted"], report["post_write"])
        self.assertEqual(report["write_probe"]["returned_xmin"], report["write_probe"]["observed_xmin"])
        self.assertEqual(report["client_sha256"], ledger.digest(b"".join(
            ledger.encode(entry) for entry in report["client_events"])))
        self.assertEqual(set(report["execution"].values()), {"not_run"})
        self.assertEqual(report["live_ce"], "not_run")
        self.assertEqual(report["readiness"], "unresolved")
        times = report["measured_ns"]
        self.assertGreater(times["receiver_fence"], 0)
        self.assertGreater(times["rollback_to_read"], times["receiver_fence"])
        self.assertGreater(times["rollback_to_write"], times["rollback_to_read"])
        self.assertGreater(times["rollback_verified"], times["rollback_to_write"])
        self.assertGreater(times["source_freeze"], 0)

    def test_receiver_without_writer_login_blocks_dependents(self):
        original = snapshot.sql
        denied = []

        def no_login(env, query, **kwargs):
            if query == "CREATE ROLE app_writer LOGIN":
                query = "CREATE ROLE app_writer NOLOGIN"
            if query == "SELECT marker FROM projects WHERE id=1" and kwargs.get("writer"):
                probe = original(env, query, success=False, **kwargs)
                self.assertNotEqual(probe.returncode, 0)
                self.assertIn(b"not permitted to log in", probe.stderr)
                denied.append(True)
            return original(env, query, **kwargs)

        with patch.object(snapshot, "sql", no_login), patch.object(rollback, "submit", side_effect=AssertionError), \
                patch.object(rollback, "apply_delta", side_effect=AssertionError):
            record = rollback_budgets.run(dict(rpo=0, rto=60_000_000_000, downtime=60_000_000_000))
        self.assertEqual(denied, [True])
        self.assertEqual(record["assessment"]["status"], "blocked")
        self.assertEqual(record["assessment"]["failed_at"], "receiver")
        self.assertIsNone(record["assessment"]["actual_ns"])
        self.assertIsNone(record["trial"])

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
