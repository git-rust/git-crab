"""Offline D07 controls. No PostgreSQL or service is started here."""
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import unittest

import ledger
import rollback
import rollback_budgets as budgets
import snapshot


def control():
    events = []
    entries = []
    for i in rollback.IDS:
        entry = dict(operation=f"write-{i}", project=i, receipt=i+11, pending=True,
                     parent=str(i-1)*40, head=str(i)*40, payload_sha256=ledger.digest(bytes([i])*4096))
        entries.append(entry)
        events.append(dict(status="intent", value=entry))
        events.append(dict(status="response_discarded" if i == 5 else "acknowledged", value=entry))
    events.append(dict(status="confirmed_by_read", value=entries[-1]))
    hashes = rollback.compare(entries, entries, "accepted")
    return dict(profile="synthetic-pg-bare-git", live_ce="not_run", execution=dict.fromkeys(rollback.PHASES, "not_run"),
                accepted=hashes, recovered=hashes.copy(), rolled_back=hashes.copy(), post_write=hashes.copy(),
                write_probe=dict(returned_xmin="789", observed_xmin="789"),
                client_sha256=ledger.digest(b"".join(map(ledger.encode, events))), client_events=events,
                implementation_sha256=budgets.source(rollback), postgres="170012", checkpoint="e"*64,
                delta=dict(bundle=dict(bytes=10, sha256="f"*64), database="a"*64, deleted_refs=["refs/heads/topic"]),
                explicit_acknowledgements=2, confirmed_by_read=1, independent_clusters=3,
                measured_ns=dict(source_freeze=20, initial_copy=30, receiver_fence=10,
                                 rollback_to_read=60, rollback_to_write=70, rollback_verified=80),
                rpo_target="unset", rto_target="unset", readiness="unresolved")


def success(timeline):
    for index, name in enumerate(budgets.STAGES):
        timeline[name] = 100 + 10*index
    timeline["started"] = 1
    return control()


class Budgets(unittest.TestCase):
    def setUp(self):
        self.target = dict(rpo=0, rto=80, downtime=70)
        with patch.object(rollback, "exercise", success):
            self.record = budgets.run(self.target)

    def verify(self, record, target=None):
        raw = ledger.encode(record)
        return budgets.verify(raw, ledger.digest(raw), self.target if target is None else target)

    def test_exact_limits_overlap_and_no_live_credit(self):
        result = self.verify(self.record)
        self.assertEqual(result["status"], "met")
        self.assertEqual(result["readiness"], "unresolved")
        self.assertEqual(result["actual_ns"], self.target)
        self.assertEqual(result["recovery_point"], "write-5")
        self.assertEqual(result["response_age_ns"], 10)
        self.assertEqual(result["checks"], dict.fromkeys(self.target, "met"))

    def test_independent_miss_and_unset_are_both_visible(self):
        target = dict(rpo=None, rto=79, downtime=70)
        with patch.object(rollback, "exercise", success):
            result = self.verify(budgets.run(target), target)
            self.assertEqual(result["checks"], dict(rpo="unset", rto="exceeded", downtime="met"))
            self.assertEqual(result["status"], "exceeded")
            for key in target:
                partial = dict(self.target, **{key: None})
                self.assertEqual(self.verify(budgets.run(partial), partial)["status"], "unresolved")
            tight = dict(self.target, downtime=69)
            self.assertEqual(self.verify(budgets.run(tight), tight)["checks"]["downtime"], "exceeded")

    def test_invalid_budget_refused_before_scratch(self):
        with patch.object(rollback, "exercise", side_effect=AssertionError):
            for value in (True, False, -1, 0.1, "1"):
                with self.assertRaises(ValueError):
                    budgets.run(dict(self.target, rpo=value))
            with self.assertRaises(ValueError):
                budgets.run(dict(rto=10))

    def test_budget_and_receipt_are_external_inputs(self):
        with self.assertRaises(ValueError):
            self.verify(self.record, dict(self.target, rto=90))
        with self.assertRaises(ValueError):
            budgets.verify(ledger.encode(self.record), "a"*64, self.target)
        stale = deepcopy(self.record)
        stale["sources"]["rollback"] = "0"*64
        with self.assertRaises(ValueError):
            self.verify(stale)

    def test_timings_and_verdict_recalculated(self):
        for key in ("read", "write", "verified", "interrupted", "stopped", "refenced"):
            edited = deepcopy(self.record)
            edited["timeline_ns"][key] = True
            with self.assertRaises(ValueError):
                self.verify(edited)
        for key in ("rollback_verified", "rollback_to_write", "rollback_to_read", "receiver_fence"):
            edited = deepcopy(self.record)
            edited["trial"]["measured_ns"][key] += 1
            with self.assertRaises(ValueError):
                self.verify(edited)
        edited = deepcopy(self.record)
        edited["assessment"]["actual_ns"]["rpo"] = False
        with self.assertRaises(ValueError):
            self.verify(edited)

    def test_ledger_damage_or_live_claim_cannot_be_budgeted(self):
        for key, value in (("live_ce", "passed"), ("confirmed_by_read", True),
                           ("independent_clusters", 2), ("client_sha256", "0"*64),
                           ("execution", {}), ("readiness", "ready"),
                           ("write_probe", dict(returned_xmin="789", observed_xmin="788"))):
            edited = deepcopy(self.record)
            edited["trial"][key] = value
            with self.assertRaises(ValueError):
                self.verify(edited)
        for leg in ("accepted", "recovered", "rolled_back", "post_write"):
            edited = deepcopy(self.record)
            edited["trial"][leg][1] = edited["trial"][leg][0]
            with self.assertRaises(ValueError):
                self.verify(edited)
        edited = deepcopy(self.record)
        trial = edited["trial"]
        trial["client_events"][-1]["value"] = trial["client_events"][0]["value"]
        trial["client_sha256"] = ledger.digest(b"".join(map(ledger.encode, trial["client_events"])))
        with self.assertRaises(ValueError):
            self.verify(edited)

    def test_mismatch_blocks_even_a_generous_rpo(self):
        def lose_write(timeline):
            success(timeline)
            for key in budgets.STAGES[budgets.STAGES.index("read"):]:
                del timeline[key]
            raise rollback.Mismatch("rolled_back", [dict(operation="write-4", kind="lost")])

        target = dict(self.target, rpo=999_999)
        with patch.object(rollback, "exercise", lose_write):
            record = budgets.run(target)
        result = self.verify(record, target)
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["actual_ns"])
        self.assertIn("write", result["blocked"])
        self.assertEqual(record["failure"]["discrepancies"], [dict(operation="write-4", kind="lost")])
        record["failure"]["leg"] = "recovered"
        with self.assertRaises(ValueError):
            self.verify(record, target)

    def test_private_cli_replays_without_a_cluster_or_raw_journal(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/"receipt.json"
            for limit, status, code in ((80, "met", 0), (79, "exceeded", 1), (None, "unresolved", 1)):
                target = dict(self.target, rto=limit)
                with patch.object(rollback, "exercise", success):
                    raw = ledger.encode(budgets.run(target))
                path.write_bytes(raw)
                args = [sys.executable, "-B", budgets.__file__, "--verify", path, "--sha256", ledger.digest(raw),
                        "--rpo-ns", "0", "--downtime-ns", "70"]
                if limit is not None:
                    args.extend(["--rto-ns", str(limit)])
                result = subprocess.run(args, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, code)
                self.assertEqual(ledger.decode(result.stdout)["status"], status)
                self.assertNotIn(b"client_events", result.stdout)
            path.write_bytes(raw+b" ")
            failed = subprocess.run(args, capture_output=True, timeout=10)
            self.assertEqual(failed.returncode, 2)
            self.assertFalse(failed.stdout)

    def test_failed_receiver_blocks_writes_without_zero_loss_claim(self):
        checkpoint = dict(witness=dict(sql=dict(relation=["marker", "base"])), system="source")
        with patch.object(rollback.shutil, "disk_usage") as usage, patch.object(snapshot, "Checkpoint") as origin, \
                patch.object(rollback, "receiver", side_effect=snapshot.CheckpointError("private")), \
                patch.object(rollback, "submit", side_effect=AssertionError), \
                patch.object(rollback, "apply_delta", side_effect=AssertionError):
            origin.return_value.verify.return_value = checkpoint
            usage.return_value.free = 700*1024**2
            record = budgets.run(self.target)
        self.assertNotIn(b"private", ledger.encode(record))
        result = self.verify(record)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failed_at"], "receiver")
        self.assertIn("verified", result["blocked"])
        self.assertIsNone(result["actual_ns"])
        self.assertIsNone(result["recovery_point"])
        record["timeline_ns"]["read"] = 99
        with self.assertRaises(ValueError):
            self.verify(record)


if __name__ == "__main__":
    unittest.main()
