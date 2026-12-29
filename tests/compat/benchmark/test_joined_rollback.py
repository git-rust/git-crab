"""Reconcile the E8 operator's two rollback trials with one converted exchange."""
from copy import deepcopy
import csv
import time
import unittest
from unittest.mock import patch

import ledger
import test_joined_conversion
import test_capacity
import candidate


def private_record(first, final, report):
    profile, capacity = test_capacity.fixture(run_id=final["run_id"])
    env = profile["environment"]
    env["clients"].update(curl="curl fixture", ssh="ssh fixture")
    env["forge"].update(first["environment"]["forge"])
    env["driver_revision"] = first["environment"]["driver_revision"]
    for doc in (first, final, report):
        doc["environment"] = deepcopy(env)
        for side in ("ce", "forge"):
            doc["rounds"]["A"]["state"][side].update(
                projects=dict(git=21, registry=22, ci=23, ui=24), work_item=1,
                marker=dict(id=91, iid=2, project_id=24, deleted=3, retried=True, outsider=404))
    recovery = dict(target_ms=1200, initial_copy_ms=2000)
    for count, phase in enumerate(candidate.ROLLBACKS, 1):
        writes = {}
        for direction in candidate.capacity.DIRECTIONS:
            ids = [candidate.digest([direction, i]) for i in range(count)]
            writes[direction] = dict(accepted=ids, recovered=ids[::-1], rolled_back=ids.copy())
        recovery[phase] = dict(rollback_ms=count * 350, acknowledgments=writes)
    now = int(time.time())
    lab = dict(candidate=candidate.identity(final), input_sha256=candidate.digest(final), recovery=recovery,
               started=now-300, finished=now-30, expires=now+3600)
    capacity["host"]["network"] = "private.example.invalid"
    capacity["candidate"].update(revision=env["forge"]["revision"], binary_sha256=env["forge"]["sha256"])
    capacity.update(input_sha256=ledger.digest(ledger.encode(final)), **deepcopy(recovery["after_writes"]))
    return lab, capacity


class JoinedRollback(unittest.TestCase):
    def setUp(self):
        self.case = test_joined_conversion.Conversion()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.lab, self.capacity = private_record(self.case.first, self.case.final, self.case.report)
        self.recovery = self.lab["recovery"]
        self.args = self.case.args
        self.bundle = self.case.bundle

    def pin(self):
        self.case.pin()
        raw = ledger.encode(self.lab)
        path = self.bundle.home / "lab.json"
        path.write_bytes(raw)
        self.args.update(conversion_lab=path, conversion_lab_receipt=ledger.digest(raw))

    def test_two_trials_four_directional_counts_and_distinct_clocks(self):
        self.bundle.prepare()
        self.bundle.recovery()
        self.lab["capacity"] = self.capacity
        self.capacity["acknowledgments"]["ce_to_forge"]["accepted"].reverse()
        self.pin()
        data = self.bundle.command(expected=0)
        self.assertEqual(self.bundle.command("verify", 0), data)
        self.assertEqual(data["version"], 5)
        self.assertIs(data["release"], False)
        self.assertIn("rollback", data["pending"])
        self.assertEqual(data["http"]["full"]["N"], 3)
        self.assertEqual(data["recovery"]["intervals_ns"]["rollback_to_write"], 70)
        rollback = data["conversion"]["rollback"]
        self.assertIs(rollback["checks_met"], True)
        self.assertIs(rollback["capacity_trial_matched"], True)
        self.assertEqual(rollback["downtime"], "met")
        self.assertEqual(rollback["target_margin_ms"], 0)
        self.assertEqual(rollback["fence_to_writes_ms"], 1200)
        self.assertEqual(data["conversion"]["receipts"]["lab"], self.args["conversion_lab_receipt"])
        rows = self.case.rows("rollback.csv")
        self.assertEqual(len(rows), 4)
        for row in rows:
            count = 1 if row["phase"] == "before_writes" else 2
            self.assertEqual(int(row["accepted"]), count)
            self.assertEqual(int(row["verified"]), count)
            self.assertEqual(int(row["trial_rollback_ms"]), count * 350)
            self.assertEqual((row["lost"], row["unexpected"]), ("0", "0"))
        self.assertEqual({row["direction"] for row in rows}, set(candidate.capacity.DIRECTIONS))
        self.assertEqual({r["downtime_ns"] for r in
                          csv.DictReader((self.bundle.out/"transfer.csv").read_text().splitlines())}, {"unverified"})
        markdown = (self.bundle.out/"compat_report.md").read_text()
        self.assertIn("conversion/rollback.csv", markdown)
        self.assertIn("target 1200 ms, margin 0 ms", markdown)
        private = self.recovery["after_writes"]["acknowledgments"]["ce_to_forge"]["accepted"][0]
        for path in self.bundle.out.rglob("*"):
            if path.is_file():
                for marker in (private, "private.example.invalid", self.case.final["run_id"], "ssh fixture"):
                    self.assertNotIn(marker.encode(), path.read_bytes())

    def test_rehashed_missing_or_extra_write_is_visible_once_in_the_correct_direction(self):
        self.bundle.prepare()
        row = self.recovery["after_writes"]["acknowledgments"]["forge_to_ce"]
        for key in ("recovered", "rolled_back"):
            row[key] = [row["accepted"][0], "9"*64]
        self.pin()
        data = self.bundle.command()
        self.assertEqual(self.bundle.command("verify"), data)
        self.assertIs(data["conversion"]["complete"], True)
        self.assertIs(data["conversion"]["rollback"]["checks_met"], False)
        actual = [(r["phase"], r["direction"], r["verified"], r["lost"], r["unexpected"])
                  for r in self.case.rows("rollback.csv") if r["lost"] != "0"]
        self.assertEqual(actual, [("after_writes", "forge_to_ce", "1", "1", "1")])

    def test_equal_ids_across_directions_keep_independent_readbacks(self):
        self.bundle.prepare(serial=False)
        for phase in candidate.ROLLBACKS:
            rows = self.recovery[phase]["acknowledgments"]
            rows["forge_to_ce"] = deepcopy(rows["ce_to_forge"])
        rows["forge_to_ce"]["recovered"].pop()
        self.pin()
        trial = self.bundle.command()["conversion"]["rollback"]["after_writes"]
        self.assertEqual(trial["verified_acknowledgments"], dict(ce_to_forge=2, forge_to_ce=1))
        self.assertEqual(trial["lost_acknowledgments"], dict(ce_to_forge=0, forge_to_ce=1))

    def test_one_ms_miss_is_not_a_rollback_failure(self):
        self.bundle.prepare()
        self.recovery["target_ms"] = 1199
        self.pin()
        result = self.bundle.command()["conversion"]["rollback"]
        self.assertEqual((result["downtime"], result["target_margin_ms"]), ("missed", -1))
        self.assertEqual(result["before_writes"]["rollback_ms"], 350)
        self.assertIs(result["checks_met"], False)

    def test_unset_target_cannot_credit_recovery(self):
        self.bundle.prepare()
        self.recovery["target_ms"] = None
        self.pin()
        result = self.bundle.command()["conversion"]["rollback"]
        self.assertEqual(result["downtime"], "open")
        self.assertIsNone(result["target_margin_ms"])
        self.assertIsNone(result["capacity_trial_matched"])

    def test_rehashed_ledger_must_preserve_existing_writes_and_add_a_new_one(self):
        self.bundle.prepare(serial=False)
        after = self.recovery["after_writes"]["acknowledgments"]
        for values in (["8"*64, "9"*64], after["ce_to_forge"]["accepted"][:1], ["9"*64]*2, []):
            after["ce_to_forge"] = dict.fromkeys(("accepted", "recovered", "rolled_back"), values)
            self.pin()
            self.bundle.command(expected=2)
        self.assertIs(self.bundle.out.exists(), False)

    def test_raw_receipt_is_distinct_from_canonical_operator_binding(self):
        self.bundle.prepare(serial=False)
        self.pin()
        self.lab["input_sha256"] = self.args["conversion_final_receipt"]
        self.pin()
        self.bundle.command(expected=2)
        self.lab["input_sha256"] = candidate.digest(self.case.final)
        self.case.final["rounds"]["B"]["state"]["ce"]["new_deleted_iid"] += 1
        self.case.report["rounds"] = self.case.final["rounds"]
        self.pin()
        self.bundle.command(expected=2)

    def test_rehashed_wrong_run_fixture_clients_or_expired_receipt(self):
        self.bundle.prepare(serial=False)
        for key in ("run_id", "revision", "binary_sha256", "fixtures_sha256", "clients_sha256"):
            with patch.dict(self.lab["candidate"], {key: "9" * len(self.lab["candidate"][key])}):
                self.pin()
                self.bundle.command(expected=2)
        for key, value in (("expires", self.lab["finished"]), ("started", True), ("finished", self.lab["expires"])):
            with patch.dict(self.lab, {key: value}):
                self.pin()
                self.bundle.command(expected=2)

    def test_edited_capacity_or_rollback_capture_cannot_substitute_another_trial(self):
        self.bundle.prepare(serial=False)
        self.lab["capacity"] = self.capacity
        for key, value in (("input_sha256", self.lab["input_sha256"]), ("target_ms", 1201), ("rollback_ms", 701)):
            with patch.dict(self.capacity, {key: value}):
                self.pin()
                self.bundle.command(expected=2)
        for values in self.capacity["acknowledgments"]["ce_to_forge"].values():
            values[0] = "7"*64
        self.pin()
        self.bundle.command(expected=2)

    def test_new_hashes_cannot_make_mismatched_marker_ids_valid(self):
        self.bundle.prepare(serial=False)
        for doc in (self.case.first, self.case.final, self.case.report):
            doc["rounds"]["A"]["state"]["ce"]["marker"]["project_id"] = 23
        self.lab.update(candidate=candidate.identity(self.case.final), input_sha256=candidate.digest(self.case.final))
        self.pin()
        self.bundle.command(expected=2)

    def test_expired_evidence_cannot_be_verified_as_current(self):
        self.bundle.prepare(serial=False)
        self.pin()
        self.bundle.command()
        with patch.object(time, "time", return_value=self.lab["expires"]):
            self.bundle.command("verify", 2)

    def test_before_write_loss_survives_a_successful_later_trial(self):
        self.bundle.prepare()
        trial = self.recovery["before_writes"]["acknowledgments"]["ce_to_forge"]
        trial["rolled_back"] = ["6"*64]
        self.pin()
        info = self.bundle.command()["conversion"]["rollback"]
        self.assertEqual(info["before_writes"]["lost_acknowledgments"]["ce_to_forge"], 1)
        self.assertEqual(info["after_writes"]["lost_acknowledgments"]["ce_to_forge"], 0)
        self.assertIs(info["checks_met"], False)

    def test_skipped_workload_cannot_claim_rollback(self):
        self.bundle.prepare(serial=False)
        self.case.report["budgets"]["B"] = dict(skipped=True, passed=False)
        self.pin()
        self.bundle.command(expected=2)

    def test_measured_budget_failure_keeps_the_rollback_counts(self):
        self.bundle.prepare()
        self.case.report["budgets"]["B"] = dict(passed=False, misses=["private.example.invalid"])
        self.case.report.update(passed=False, failures=["private.example.invalid"])
        self.pin()
        data = self.bundle.command()
        rollback = data["conversion"]["rollback"]
        self.assertEqual(rollback["evaluator_budgets"], {"A": "passed", "B": "failed"})
        self.assertIs(rollback["checks_met"], True)
        self.assertNotIn(b"private.example.invalid", ledger.encode(data))

    def test_missing_or_changed_receipt_and_tampered_table(self):
        self.bundle.prepare(serial=False)
        self.pin()
        for key in ("conversion_lab", "conversion_lab_receipt", "conversion_final", "conversion_report"):
            saved = self.args.pop(key)
            self.bundle.command(expected=2)
            self.args[key] = saved
        with patch.dict(self.args, conversion_lab_receipt="9"*64):
            self.bundle.command(expected=2)
        data = self.bundle.command()
        path = self.bundle.out/"conversion"/"rollback.csv"
        path.write_bytes(path.read_bytes().replace(b"700", b"701"))
        data["artifacts"]["conversion/rollback.csv"] = ledger.digest(path.read_bytes())
        (self.bundle.out/"summary.json").write_bytes(ledger.encode(data))
        self.bundle.command("verify", 2)
