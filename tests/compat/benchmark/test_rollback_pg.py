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

    def test_extra_project_before_fencing_blocks_export(self):
        original = rollback.submit

        def replay(env, stream, number):
            original(env, stream, number)
            if number == 4:
                snapshot.sql(env, """INSERT INTO projects(id,marker,head) OVERRIDING SYSTEM VALUE
                    SELECT 0,marker,head FROM projects WHERE id=4""", writer=True)

        with patch.object(rollback, "submit", replay), patch.object(
                rollback, "export_delta", side_effect=AssertionError):
            record = rollback_budgets.run(dict(rpo=0, rto=60_000_000_000, downtime=60_000_000_000))
        self.assertEqual(record["assessment"]["status"], "blocked")
        self.assertEqual(record["assessment"]["failed_at"], "recovered")
        self.assertIsNone(record["assessment"]["recovery_point"])
        self.assertEqual(record["failure"], dict(leg="recovered", discrepancies=[
            dict(store="projects", operation="write-4", kind="duplicate", count=2)]))

    def test_loss_and_replay_with_unchanged_table_sizes(self):
        original = rollback.apply_delta

        def replace(env, *args):
            original(env, *args)
            counts = "SELECT (SELECT count(*) FROM projects), (SELECT count(*) FROM outbox)"
            before = snapshot.sql(env, counts)
            snapshot.sql(env, """DELETE FROM projects WHERE id=3;
                INSERT INTO projects(id,marker,head) OVERRIDING SYSTEM VALUE
                    SELECT 0,marker,head FROM projects WHERE id=4;
                DELETE FROM outbox WHERE id=15;
                INSERT INTO outbox SELECT 11,operation,pending FROM outbox WHERE id=14""")
            self.assertEqual(snapshot.sql(env, counts), before)

        with patch.object(rollback, "apply_delta", replace), self.assertRaises(rollback.Mismatch) as failed:
            rollback.exercise()
        self.assertEqual(failed.exception.leg, "rolled_back")
        self.assertCountEqual(failed.exception.discrepancies, [
            dict(store="projects", operation="write-3", kind="lost"),
            dict(store="projects", operation="write-4", kind="duplicate", count=2),
            dict(store="outbox", operation="write-4", kind="lost"),
            dict(store="outbox", operation="write-3", kind="duplicate", count=2)])

    def test_next_identity_would_reuse_an_acknowledged_id(self):
        original = rollback.apply_delta

        def rewind(env, *args):
            original(env, *args)
            reset = "SELECT setval('projects_id_seq', 5, false)"
            snapshot.sql(env, reset)
            probe = snapshot.sql(env, "INSERT INTO projects DEFAULT VALUES", writer=True, success=False)
            self.assertNotEqual(probe.returncode, 0)
            self.assertIn(b"23505", probe.stderr)
            # The failed insert consumed the bad value. Restore the same fault for reconciliation.
            snapshot.sql(env, reset)

        with patch.object(rollback, "apply_delta", rewind):
            record = rollback_budgets.run(dict(rpo=0, rto=60_000_000_000, downtime=60_000_000_000))
        self.assertEqual(record["assessment"]["status"], "blocked")
        self.assertEqual(record["assessment"]["failed_at"], "read")
        self.assertIsNone(record["assessment"]["recovery_point"])
        self.assertEqual(record["failure"], dict(leg="rolled_back", discrepancies=[
            dict(store="projects_id_seq", operation="next_project_id", kind="changed")]))

    def test_writer_probe_repeats_a_confirmed_effect(self):
        original = rollback.apply_delta

        def replay_on_update(env, *args):
            original(env, *args)
            snapshot.sql(env, """CREATE FUNCTION repeat_project() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO projects(id,marker,head) OVERRIDING SYSTEM VALUE VALUES (0,NEW.marker,NEW.head);
                    RETURN NEW;
                END $$;
                CREATE TRIGGER repeat_write AFTER UPDATE ON projects
                  FOR EACH ROW EXECUTE FUNCTION repeat_project()""")

        targets = dict(rpo=0, rto=60_000_000_000, downtime=60_000_000_000)
        with patch.object(rollback, "apply_delta", replay_on_update):
            record = rollback_budgets.run(targets)
        raw = ledger.encode(record)
        assessment = rollback_budgets.verify(raw, ledger.digest(raw), targets)
        self.assertEqual(assessment["status"], "blocked")
        self.assertEqual(assessment["failed_at"], "verified")
        self.assertIsNone(assessment["actual_ns"])
        self.assertIsNone(assessment["recovery_point"])
        self.assertEqual(record["failure"], dict(leg="rolled_back", discrepancies=[
            dict(store="projects", operation="write-5", kind="duplicate", count=2)]))


if __name__ == "__main__":
    unittest.main()
