"""Small synthetic contracts exercise the decision without a live exchange."""
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
from itertools import product
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import candidate
import registry_checkpoint as registry
import test_capacity
import test_capacity_sample


class PairedPreflight(unittest.TestCase):
    def check_script(self, script):
        run = subprocess.run(
            ["bash", "tools/e8/" + script], cwd=Path(__file__).resolve().parents[2],
            env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_candidate_before_lab_setup(self):
        self.check_script("test-paired-schema.sh")

    def test_round_a_exit_status(self):
        self.check_script("test-exchange-exit.sh")

    def test_round_b_exit_status(self):
        self.check_script("test-resume-exit.sh")

    def test_forward_source_queries(self):
        self.check_script("test-forward-source.sh")

    def test_reverse_review_receipts(self):
        self.check_script("test-review-options.sh")
        self.check_script("test-reverse-project-maps.sh")


def access_evidence(bound):
    comparator = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/compare-effective-access.py"))
    evidence = {"candidate": bound.copy()}
    for phase in ("source", "converted", "restored"):
        observations = []
        for case, allowed in comparator["plan"]().items():
            _, transport, action = case
            row = comparator["expected"](phase, case, allowed)
            git = transport in ("git_http", "ssh")
            write = action in comparator["WRITES"]
            status = (0 if allowed else 128) if git else (200 if allowed else 403)
            if write and allowed and not git:
                status = 201
            observations.append(dict(row, actual=row["expected"], status=status,
                                     representation=comparator["VISIBLE_FORM"][transport] if allowed else "denied",
                                     effect=("persisted" if allowed else "unchanged") if write
                                     else ("visible" if allowed else "hidden"),
                                     observer="owner" if write else None))
        provider = "gitlab-foss-19.6.2" if phase == "source" else "gitcrab"
        evidence[phase] = {"provider": provider, "observations": observations}
    return evidence


class VerifiedAttempts(unittest.TestCase):
    @staticmethod
    def digest(value):
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256((raw + "\n").encode("ascii")).hexdigest()

    def setUp(self):
        scope = dict(format_version=1, ce_version="19.6.2", ce_sha=candidate.CE, gitcrab_sha="1" * 40,
                     plan_sha256="2" * 64, approved=True, blockers={}, behavioral_passes=0)
        case = dict(case_id="move.project", role="owner", data_state="populated", config="private",
                    domain="W02", driver="contract", client="rest-v4", legs=["A", "B"],
                    steps=[dict(id="move", kind="write"), dict(id="reload", kind="readback")])
        profile = [case, dict(case, case_id="read.issue", legs=["A"], steps=[dict(id="get", kind="read")])]
        self.run = dict(version=1, run_id="run-1", ce_sha=scope["ce_sha"], gitcrab_sha=scope["gitcrab_sha"],
                        source_dirty=False, driver_sha="3" * 40, runtime="python3", clock="monotonic_ns",
                        fixture_seed="seed-42", plan_sha256=scope["plan_sha256"], scope_sha256=self.digest(scope),
                        profile_sha256=self.digest(profile), binary_sha256="4" * 64, machine_sha256="5" * 64,
                        config_sha256="6" * 64, fixture_sha256="7" * 64,
                        image_sha256="926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba")
        previous, current = [], []
        for item in profile:
            for leg, step, side in product(item["legs"], item["steps"], ("reference", "candidate")):
                event = dict(run_id=self.run["run_id"], case_id=item["case_id"], leg=leg,
                             step=step["id"], side=side, attempt=1, state="observed")
                if item["case_id"] == "move.project" and leg == "A":
                    previous.append((event, {"status": 200}))
                    event = dict(event, attempt=2)
                    if side == "candidate" and step["id"] == "reload":
                        self.missing = {"reason": "no readback"}
                        current.append((dict(event, state="missing"), self.missing))
                        continue
                current.append((event, {"status": 200}))
        self.rows = previous + current
        self.expected = deepcopy(current)
        self.record = dict(receipt="8" * 64, run_sha256=self.digest(self.run), expires=101, attempts=[
            dict(case_id="move.project", leg="A", attempt=2),
            dict(case_id="move.project", leg="B", attempt=1),
            dict(case_id="read.issue", leg="A", attempt=1),
        ])
        self.ledger = Mock(spec=["verify"])
        self.ledger.verify.return_value = (self.run, scope, profile, self.rows)
        self.directory = Path("bundle")

    def select(self, **changes):
        record = self.record | changes if changes else self.record
        return candidate.verified_attempts(self.ledger, self.directory, record, 100)

    def test_latest_attempt_preserves_missing_readback_and_other_targets_in_any_order(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                if reverse:
                    self.rows.reverse()
                before = deepcopy((self.record, self.ledger.verify.return_value))
                selected = self.select()
                self.ledger.verify.assert_called_once_with(self.directory, self.record["receipt"])
                self.ledger.verify.reset_mock()
                self.assertIsInstance(selected, list)
                self.assertCountEqual(selected, self.expected)
                self.assertEqual((self.record, self.ledger.verify.return_value), before)

    def test_replay_orders_latest_observations_by_profile_without_changing_payloads(self):
        run, scope, (move, issue), _ = deepcopy(self.ledger.verify.return_value)
        profile = [issue, move]
        move["legs"] = ["B", "A"]
        move["steps"][0]["id"] = "write"
        run["profile_sha256"] = self.digest(profile)
        previous, expected = [], []
        for case in profile:
            for leg, step, side in product(case["legs"], case["steps"], ("reference", "candidate")):
                event = dict(run_id=run["run_id"], case_id=case["case_id"], leg=leg,
                             step=step["id"], side=side, attempt=1, state="observed")
                observation = {"status": 200, "body": {"items": ["z", "a", "z"]}}
                if case is move and leg == "A":
                    previous.append((event.copy(), {"status": 200}))
                    event["attempt"] = 2
                    if (step["id"], side) == ("write", "reference"):
                        event["state"], observation = "invalid_oracle", {"reason": "control setup failed"}
                    if (step["id"], side) == ("reload", "candidate"):
                        event["state"], observation = "missing", {"reason": "no readback"}
                expected.append((event, observation))

        rows = expected[1::2] + previous + expected[::2]
        self.ledger.verify.return_value = (run, scope, profile, rows)
        before = deepcopy(self.ledger.verify.return_value)
        expected = deepcopy(expected)
        self.assertEqual(self.select(run_sha256=self.digest(run)), expected)
        self.assertEqual(self.ledger.verify.return_value, before)

    def test_absent_declared_retry_cannot_fall_back_to_success(self):
        self.rows[:] = [row for row in self.rows if row[0]["attempt"] == 1]
        with self.assertRaises(ValueError):
            self.select()

    def test_missing_requires_a_reason(self):
        for change in ({"stage": "reload"}, {"reason": ""}, {"reason": "  "}, {"reason": 1}):
            with self.subTest(change=change), patch.dict(self.missing, change, clear=True), self.assertRaises(ValueError):
                self.select()

    def test_skipped_and_blocked_keep_their_state_and_require_an_explanation(self):
        event = next(event for event, body in self.rows if body is self.missing)
        others = [row for row in self.expected if row[0]["state"] != "missing"]
        for state, field, value in (("skipped", "reason", "not scheduled"),
                                    ("blocked", "reason", "service unavailable"), ("blocked", "stage", "boot")):
            with self.subTest(state=state, field=field), patch.dict(event, state=state):
                with patch.dict(self.missing, {field: value}, clear=True):
                    expected = deepcopy((event, self.missing))
                    self.assertCountEqual(self.select(), [*others, expected])
                    self.assertEqual((event, self.missing), expected)
                for body in ({"status": 200}, {field: ""}, {field: "  "}):
                    with self.subTest(body=body), patch.dict(self.missing, body, clear=True), self.assertRaises(ValueError):
                        self.select()

    def test_attempts_must_match_each_case_and_leg_exactly_once(self):
        a, b, issue = self.record["attempts"]
        for targets in ([], [a, b], [a, b, issue, a], [a, b, issue, dict(a, leg="C")],
                        [a, b, dict(issue, case_id="other")], [dict(a, attempt=1), b, issue],
                        [a, dict(b, leg="invalid"), issue], [a, b, dict(issue, extra=True)]):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                self.select(attempts=targets)
        for number in (True, 1.0, "1", 0, -1, None, 2):
            with self.subTest(number=number), self.assertRaises(ValueError):
                self.select(attempts=[a, dict(b, attempt=number), issue])

    def test_record_binds_the_complete_run_and_expires(self):
        for field in ("run_id", "binary_sha256", "profile_sha256", "scope_sha256", "fixture_sha256"):
            with self.subTest(field=field), patch.dict(self.run, {field: "f" * 64}), self.assertRaises(ValueError):
                self.select()
        for change in ({"expires": 100}, {"expires": 99}, {"expires": 101.0}, {"extra": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select(**change)

    def test_failed_receipt_verification_stops_selection(self):
        self.ledger.verify.side_effect = ValueError("unexpected receipt")
        with self.assertRaises(ValueError):
            self.select()
        self.ledger.verify.assert_called_once_with(self.directory, self.record["receipt"])


class Evidence(unittest.TestCase):
    def setUp(self):
        def state(ce, forge):
            return {"state": {side: {"origin": name, "projects": [1], "marker": {"id": 2}}
                              for side, name in (("ce", ce), ("forge", forge))}}

        manifests = {"ce_to_forge": "c" * 64, "forge_to_ce": "d" * 64}
        exchange = {name: {"direct": {"source_sha256": sha}} for name, sha in manifests.items()}
        exchange.update(checkpoint={"attempt": "e" * 32, "fence_start_ms": 1000, "freeze_and_storage_ms": 2,
                                    "dump_and_direct_ms": 1, "conversion_ms": 1},
                        resume={"attempt": "e" * 32, "reads_verified_ms": 1005, "writes_verified_ms": 1010,
                                "conversion_and_restart_ms": 1}, round_b="completed")
        self.raw = {
            "exchange": exchange, "error": "",
            "run_id": "e7aa55bb66",
            "environment": {"ce": {"revision": candidate.CE},
                            "forge": {"revision": "a" * 40, "sha256": "b" * 64},
                            "clients": {"runner": "19.6.0"}},
            "rounds": {"A": state("left", "right"), "B": state("right", "left")}}
        self.bound = candidate.identity(self.raw)
        self.recovery = {"target_ms": 10, "initial_copy_ms": 50}
        for count, phase in enumerate(("before_writes", "after_writes"), 1):
            ledgers = {}
            for name in manifests:
                ids = [candidate.digest([name, i]) for i in range(count)]
                ledgers[name] = {key: ids.copy() for key in ("accepted", "recovered", "rolled_back")}
            self.recovery[phase] = {"rollback_ms": count * 5, "acknowledgments": ledgers}
        self.receipt = {"candidate": self.bound, "input_sha256": candidate.digest(self.raw),
                        "effective_access": access_evidence(self.bound),
                        "started": 1, "finished": 2, "expires": 4, "recovery": self.recovery}
        self.report = {"run_id": self.raw["run_id"], "failures": [], "passed": True,
                       "error": "", "environment": deepcopy(self.raw["environment"]), "exchange": deepcopy(exchange),
                       "transfer_modes": {"ce_to_forge": "direct", "forge_to_ce": "direct"},
                       "budgets": {key: {"passed": True, "misses": []} for key in "AB"},
                       "recovery": {"interval": {"fence_to_reads_ms": 5, "fence_to_writes_ms": 10},
                                    "verified_manifest_sql_sha256": manifests},
                       "coverage": {"missing": [], "inventory": {"rest": {"contracts": {"GET /": {}}}}}}
        self.rows = [("rest", "GET /", "covered", "covered", "read", "guest", 200, "cli")]

    def admit(self, now=3):
        return candidate.check_identity(self.raw, self.receipt, now)

    def verdict(self, measured=None):
        actual = self.rows if measured is None else measured
        return candidate.summary(self.report, self.admit(), self.rows, actual, self.recovery,
                                 self.receipt["effective_access"], capacity_status="within_profile")

    def test_matched(self):
        result = self.verdict()
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(dict(result["rounds"]["B"]), {"covered": 1, "missing": 0, "failed": 0, "skipped": 0})
        timing = result["recovery"]
        self.assertEqual(timing["fence_to_writes_ms"], 10)
        self.assertEqual(timing["before_writes"]["rollback_ms"], 5)
        self.assertEqual(timing["after_writes"]["verified_acknowledgments"]["forge_to_ce"], 2)
        self.assertNotIn(candidate.digest(["forge_to_ce", 0]), json.dumps(result))

    def test_no_credit_for_legacy_receipt_or_unmeasured_target(self):
        self.assertEqual(self.verdict()["verdict"], "GO")
        legacy = candidate.summary(self.report, self.bound, self.rows, self.rows,
                                   access=self.receipt["effective_access"], capacity_status="within_profile")
        self.assertFalse(legacy["checks"]["recovery"])
        self.assertEqual(legacy["verdict"], "NO-GO")
        for target, expected in ((None, "open"), (9, "missed")):
            self.recovery["target_ms"] = target
            result = self.verdict()
            self.assertEqual(result["verdict"], "NO-GO")
            self.assertEqual(result["recovery"]["downtime"], expected)

    def test_missing_manifest_inconsistent_interval_or_wrong_checkpoint(self):
        saved = self.report["recovery"]
        for field, value in (
            ("verified_manifest_sql_sha256", {"ce_to_forge": "c" * 64}),
            ("verified_manifest_sql_sha256", {"ce_to_forge": "c" * 64, "forge_to_ce": "a" * 64}),
            ("verified_manifest_sql_sha256", {"ce_to_forge": "d" * 64, "forge_to_ce": "c" * 64}),
            ("interval", {"fence_to_reads_ms": 5, "fence_to_writes_ms": 5}),
            ("interval", {"fence_to_reads_ms": True, "fence_to_writes_ms": 5}),
            ("interval", None),
        ):
            self.report["recovery"] = {**saved, field: value}
            self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_candidate_requires_the_same_attempt_and_observed_recovery_interval(self):
        exchange = self.report["exchange"]
        for field, change in (
            ("checkpoint", {"attempt": "z" * 32}),
            ("checkpoint", {"fence_start_ms": 999}),
            ("checkpoint", {"conversion_ms": 2}),
            ("resume", {"conversion_and_restart_ms": 2}),
            ("resume", {"attempt": "f" * 32}),
            ("resume", {"reads_verified_ms": 1006}),
            ("resume", {"writes_verified_ms": 1011}),
            ("resume", {"writes_verified_ms": None}),
        ):
            with self.subTest(field=field, change=change), patch.dict(exchange[field], change):
                result = self.verdict()
                self.assertEqual(result["verdict"], "NO-GO")
                self.assertEqual(result["recovery"], {"downtime": "unverified"})
        with patch.dict(exchange, {"round_b": "interrupted"}):
            self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_missing_registry_layer_blocks_an_otherwise_passing_recovery(self):
        self.attach_capacity()
        identity = registry.Identity("lab", "freeze", "metadata", "blobs", "filesystem")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / "checkpoint"
            approved = registry.fixture(root, identity, "owner/demo")
            self.assertEqual(registry.check(root, identity, approved)["unique_layers"], 1)
            self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
            tag = registry.load(root / "metadata.json")["distribution"]["tags"]["latest"]
            manifest = registry.load(registry.blob(root, tag))
            registry.blob(root, manifest["layers"][0]["digest"]).unlink()
            with self.assertRaisesRegex(registry.Blocked, "missing_blob") as blocked:
                registry.restore(root, identity, approved, Path(work) / "restored")

        # Bind the driver failure to both receipts. No stale digest or budget
        # miss should be responsible for rejecting this candidate.
        self.raw["error"] = str(blocked.exception)
        self.bind_input()
        with self.assertRaisesRegex(ValueError, "inconsistent evaluator output"):
            self.evaluate_receipt()
        self.report["error"] = self.raw["error"]
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertFalse(result["checks"]["recovery"])
        self.assertEqual(result["capacity"], "unverified")
        self.assertTrue(result["checks"]["resource_budgets"])
        self.assertNotIn("missing_blob", json.dumps(result))

    def test_both_rollbacks_preserve_every_acknowledgment(self):
        self.attach_capacity()
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        for phase, direction in product(("before_writes", "after_writes"), ("ce_to_forge", "forge_to_ce")):
            ledger = self.recovery[phase]["acknowledgments"][direction]
            for key in ("accepted", "recovered", "rolled_back"):
                ids = ledger[key]
                for change, entries in (("loss", ids[:-1]), ("duplicate", ids + ids[-1:])):
                    with (self.subTest(phase=phase, direction=direction, key=key, change=change),
                          patch.dict(ledger, {key: entries})):
                        result = self.evaluate_receipt()
                        self.assertFalse(result["checks"]["recovery"])
                        self.assertEqual(result["verdict"], "NO-GO")

    def test_loss_counts_keep_verified_timings_and_exclude_private_ids(self):
        capacity = self.attach_capacity()
        phase = self.recovery["after_writes"]["acknowledgments"]
        direction, peer = phase
        trial = phase[direction]
        old, lost = trial["accepted"]
        extra = candidate.digest(["unexpected"])
        for readback, rollback, losses, extras in (
                ([old], [old, lost], 1, 0), ([old, lost], [old], 1, 0),
                ([old], [old], 1, 0), ([old, extra], [old, extra], 1, 1),
                ([old, lost, extra], [old, lost], 0, 1)):
            with self.subTest(readback=readback, rollback=rollback), patch.dict(
                    trial, recovered=readback, rolled_back=rollback):
                result = self.evaluate_receipt()
                self.assertEqual(result["verdict"], "NO-GO")
                self.assertFalse(result["checks"]["recovery"])
                self.assertTrue(result["checks"]["capacity"])
                timing = result["recovery"]
                self.assertEqual(timing["downtime"], "met")
                self.assertEqual(timing["fence_to_reads_ms"], 5)
                self.assertEqual(timing["fence_to_writes_ms"], 10)
                self.assertEqual(timing["before_writes"]["lost_acknowledgments"][direction], 0)
                after = timing["after_writes"]
                self.assertEqual(after["rollback_ms"], 10)
                self.assertEqual(after["lost_acknowledgments"], {direction: losses, peer: 0})
                self.assertEqual(after["unexpected_acknowledgments"], {direction: extras, peer: 0})
                self.assertEqual(after["verified_acknowledgments"][direction], 2 - losses)
                for digest in (old, lost, extra):
                    self.assertNotIn(digest, json.dumps(result))
                with patch.dict(capacity["acknowledgments"], {direction: trial}):
                    self.assertEqual(self.evaluate_receipt()["capacity"], "unverified")

    def test_unusable_readbacks_never_report_zero_loss(self):
        trial = self.recovery["before_writes"]["acknowledgments"]["forge_to_ce"]
        for invalid in (None, [], ["malformed"], trial["accepted"] * 2):
            with patch.dict(trial, rolled_back=invalid):
                self.assertEqual(self.verdict()["recovery"], {"downtime": "unverified"})

    def test_post_write_rollback_includes_prior_and_new_writes(self):
        # Even a self-consistent trial must retain the old writes and prove a new one.
        trial = self.recovery["after_writes"]["acknowledgments"]["ce_to_forge"]
        for values in trial.values():
            values[0] = candidate.digest(["replacement"])
        self.assertEqual(self.verdict()["verdict"], "NO-GO")
        self.recovery["after_writes"] = deepcopy(self.recovery["before_writes"])
        self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_same_logical_write_still_needs_two_independent_readbacks(self):
        for phase in ("before_writes", "after_writes"):
            for ledger in self.recovery[phase]["acknowledgments"].values():
                for entries in ledger.values():
                    entries[0] = candidate.digest({"id": "issue-1-title", "value": "Ready"})
        self.assertEqual(self.verdict()["verdict"], "GO")
        trial = self.recovery["after_writes"]["acknowledgments"]["forge_to_ce"]
        trial["rolled_back"][0] = candidate.digest({"id": "issue-1-title", "value": "Draft"})
        self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_an_absent_trial_or_rollback_time_blocks_recovery(self):
        for phase in ("before_writes", "after_writes"):
            for replacement in (None, {"rollback_ms": 0}, {"rollback_ms": False}):
                trial = self.recovery[phase]
                with patch.dict(self.recovery, {phase: None if replacement is None else {**trial, **replacement}}):
                    self.assertEqual(self.verdict()["verdict"], "NO-GO")

    def test_blocked_direction_and_skipped_budget_survive_redaction(self):
        self.attach_capacity()
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        self.report.update(passed=False, failures=["private transfer detail", "private round detail"])
        self.report["rounds"]["B"] = None
        self.report["budgets"]["B"] = {"passed": False, "skipped": True}
        row = self.rows[0]
        self.rows = [(*row[:3], "skipped", *row[4:])]
        for first, second in (("blocked", "direct"), ("direct", "blocked"), ("blocked", "blocked")):
            modes = {"ce_to_forge": first, "forge_to_ce": second}
            self.report["transfer_modes"] = modes
            result = self.evaluate_receipt()
            self.assertEqual(result["verdict"], "NO-GO")
            self.assertEqual(result["rounds"]["B"]["skipped"], 1)
            self.assertEqual(result["e8"]["transfer_modes"], modes)
            self.assertEqual(result["e8"]["blocked_transfers"], (first, second).count("blocked"))
            self.assertEqual(result["e8"]["budgets"], {"A": "passed", "B": "skipped"})
            self.assertEqual(result["e8"]["failure_count"], 2)
            self.assertNotIn("private", json.dumps(result))

    def test_blocked_transfer_or_skipped_round_cannot_credit_a_rollback(self):
        self.attach_capacity()
        # A measured budget miss leaves the recovery observations usable.
        self.report.update(passed=False, failures=["resource budget"])
        self.report["budgets"]["B"] = {"passed": False, "misses": ["B.load.cpu_ms"]}
        for mode in ("direct", "converted"):
            modes = self.report["transfer_modes"] = dict.fromkeys(candidate.capacity.DIRECTIONS, mode)
            self.assertTrue(self.evaluate_receipt()["checks"]["recovery"])
            # Keep the prior timings and both complete ledgers to isolate
            # the transfer or round that makes them inapplicable.
            for key in (*modes, "A", "B"):
                if key in modes:
                    section, change = modes, "blocked"
                else:
                    section, change = self.report["budgets"], {"passed": False, "skipped": True}
                with self.subTest(mode=mode, key=key), patch.dict(section, {key: change}):
                    result = self.evaluate_receipt()
                    self.assertEqual(result["verdict"], "NO-GO")
                    self.assertFalse(result["checks"]["recovery"])
                    self.assertEqual(result["recovery"], {"downtime": "unverified"})

    def test_invalid_skip_flag_cannot_credit_recovery(self):
        for label, flag in product("AB", (0, 1, 0.0, "true", None)):
            with self.subTest(label=label, flag=flag), patch.dict(self.report["budgets"][label], skipped=flag):
                with self.assertRaisesRegex(ValueError, "invalid round skip flag"):
                    self.verdict()

    def test_unrecognized_evaluator_data_cannot_enter_the_summary(self):
        for section, change in [(self.report["transfer_modes"], {"ce_to_forge": "private detail"}),
                                (self.report, {"failures": "private detail"})]:
            with patch.dict(section, change), self.assertRaises(ValueError):
                self.verdict()

    def test_budget_miss_or_skipped_round_overrules_a_pass_bit(self):
        self.assertEqual(self.verdict()["verdict"], "GO")
        for label in "AB":
            for change in ({"misses": [f"{label}.ci"]}, {"skipped": True}):
                with self.subTest(label=label, change=change), patch.dict(self.report["budgets"][label], change):
                    result = self.verdict()
                    self.assertEqual(result["verdict"], "NO-GO")
                    self.assertEqual(result["e8"]["budgets"][label], "skipped" if "skipped" in change else "failed")

    def input_bytes(self):
        return (json.dumps(self.raw, indent=2) + "\n").encode()

    def bind_input(self):
        data = self.input_bytes()
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        self.receipt["capacity"]["input_sha256"] = hashlib.sha256(data).hexdigest()

    def attach_capacity(self):
        # Use the capacity suite's full synthetic channels, including the raw
        # queue and Registry samples. The evaluator itself stays mocked.
        measured, observations = test_capacity.fixture(run_id=self.raw["run_id"])
        driver = measured["environment"]["driver_revision"]
        self.raw["exchange"]["resume"]["driver_revision"] = driver
        self.report["exchange"]["resume"]["driver_revision"] = driver
        measured["exchange"] = self.raw["exchange"]
        measured["environment"]["forge"].update(self.raw["environment"]["forge"])
        client = test_capacity.client_input(measured)
        for key in "AB":
            for side, state in self.raw["rounds"][key]["state"].items():
                client["rounds"][key]["state"][side].update(state)
            self.raw["rounds"][key].update(client["rounds"][key])
        self.raw["environment"] = measured["environment"]
        self.report.update(rounds=measured["rounds"], environment=deepcopy(self.raw["environment"]))
        self.bound = candidate.identity(self.raw)
        self.receipt.update(candidate=self.bound, effective_access=access_evidence(self.bound))
        observations.update(candidate={k: self.bound[k] for k in ("run_id", "revision", "binary_sha256")},
                            target_ms=self.recovery["target_ms"], initial_copy_ms=self.recovery["initial_copy_ms"],
                            **deepcopy(self.recovery["after_writes"]))
        self.receipt["capacity"] = observations
        self.bind_input()
        return observations

    def test_candidate_rechecks_collected_windows(self):
        # Share the sampler's four synthetic windows. Only the E8 evaluator is mocked.
        with tempfile.TemporaryDirectory() as directory:
            windows = test_capacity_sample.Sampling()
            windows.root = Path(directory)
            windows.record = self.attach_capacity()
            windows.report = self.raw
            manual = windows.root / "manual.json"
            manual.write_text(json.dumps(windows.write_windows()))
            (windows.root / "b/results/final.json").write_bytes(self.input_bytes())
            sampler = Path(__file__).with_name("capacity_sample.py")
            output = subprocess.check_output([sys.executable, "-B", sampler, "--collect", windows.root,
                                              "--record", manual])
        record = self.receipt["capacity"] = json.loads(output)
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        # The checksum binds the window but cannot make an automated poll omit its own connection.
        with patch.dict(record["rounds"]["A"]["load"], database_includes_observer=False):
            sha = candidate.capacity.windows_digest(record["input_sha256"], record["rounds"])
            with patch.dict(record, windows_sha256=sha):
                self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        record["rounds"]["B"] = record["rounds"]["A"]
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")

    def test_clean_budget_flags_cannot_replace_supplemental_observations(self):
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        self.receipt["capacity"] = {"status": "within_profile"}
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        record = self.attach_capacity()
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(result["capacity"], "within_profile")
        self.assertNotIn("synthetic NVMe", json.dumps(result))
        with self.assertRaisesRegex(ValueError, "unverified transfer"):
            candidate.capacity.assess(self.report, record, record["input_sha256"])
        for section, changes in [
            (record["acknowledgments"], {"ce_to_forge": record["acknowledgments"]["forge_to_ce"]}),
            (record, {"input_sha256": "a" * 64}), (record, {"profile_sha256": "f" * 64}),
            (record, {"initial_copy_ms": 1}), (record, {"target_ms": 1000}), (record, {"rollback_ms": 1}),
            (record["rounds"]["A"]["idle"]["cgroup"], {"lost_samples": 1}),
            (record["rounds"]["B"]["load"]["cgroup"], {"oom_kill": 1}),
            (record["rounds"]["B"]["load"]["database"]["forge"], {"lost_samples": 1}),
            (record["rounds"]["B"]["load"]["database"]["forge"], {"max_connections": 41}),
            (record["rounds"], {"B": None}),
            (self.report["transfer_modes"], {"ce_to_forge": "converted", "forge_to_ce": "converted"}),
        ]:
            with self.subTest(change=changes), patch.dict(section, changes):
                self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")

    def test_replacing_the_restored_round_with_the_first_cannot_hide_a_failure(self):
        record = self.attach_capacity()
        rounds = record["rounds"]
        for label, windows in rounds.items():
            for name, window in windows.items():
                window.update(round=label, window=name, database_includes_observer=True)
        record["windows_sha256"] = candidate.capacity.windows_digest(record["input_sha256"], rounds)
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        clean = deepcopy(rounds["B"]["load"])
        rounds["B"]["load"]["cgroup"]["oom_kill"] = 1
        record["windows_sha256"] = candidate.capacity.windows_digest(record["input_sha256"], rounds)
        self.assertEqual(self.evaluate_receipt()["capacity"], "failed")
        with patch.dict(rounds["B"], load=clean):
            self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        with patch.dict(record, windows_sha256=None):
            self.assertEqual(self.evaluate_receipt()["capacity"], "unverified")
        rounds["B"] = deepcopy(rounds["A"])
        result = self.evaluate_receipt()
        self.assertEqual(result["capacity"], "unverified")
        self.assertEqual(result["verdict"], "NO-GO")

    def test_independent_ledger_order_does_not_change_the_decision(self):
        record = self.attach_capacity()
        after = record["acknowledgments"]["ce_to_forge"]
        for key in ("accepted", "recovered", "rolled_back"):
            after[key].reverse()
            self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        after["rolled_back"].append(after["rolled_back"][0])
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        after["rolled_back"].pop()
        for values in after.values():
            values[0] = "0" * 64
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")

    def test_restored_round_cannot_reuse_the_first_registry_timeline(self):
        self.attach_capacity()
        rounds = self.raw["rounds"]
        for side in candidate.SIDES:
            for stage in ("warm", "load"):
                before = rounds["A"]["raw"][side][stage]
                after = rounds["B"]["raw"][side][stage]
                for original, restored in zip(before, after, strict=True):
                    if original["op"].startswith("registry."):
                        restored["start_us"] = original["start_us"]
        self.bind_input()
        result = self.evaluate_receipt()
        self.assertEqual(result["capacity"], "unverified")
        self.assertEqual(result["verdict"], "NO-GO")

    def test_changed_raw_queue_needs_independent_verification(self):
        self.attach_capacity()
        rows = self.raw["rounds"]["B"]["raw"]["forge"]["load"]
        next(row for row in rows if row["op"] == "ci.pipeline")["queue_ms"] = 99
        self.bind_input()
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")

    def test_regression_in_one_round_blocks_the_full_decision(self):
        self.attach_capacity()
        self.report["rounds"]["B"]["load"]["forge"]["git.https.clone"]["p95_ms"] = 12
        result = self.evaluate_receipt()
        self.assertTrue(result["checks"]["resource_budgets"])
        self.assertEqual(result["capacity"], "failed")
        self.assertEqual(result["verdict"], "NO-GO")

    def evaluate_receipt(self, times=(3, 3), access_log=None):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "final.json"
            source.write_bytes(self.input_bytes())
            receipt = Path(tmp) / "receipt.json"
            receipt.write_text(json.dumps(self.receipt))

            def run(command, **options):
                if command[-1] == "--inventory":
                    return subprocess.CompletedProcess(command, 0, json.dumps({"kind": "inventory", "coverage": {}}))
                self.assertEqual(Path(command[-1]).read_bytes(), source.read_bytes())
                return subprocess.CompletedProcess(command, int(not self.report["passed"]), json.dumps(self.report))

            with patch("candidate.time.time", side_effect=times), patch("candidate.subprocess.run", side_effect=run):
                return candidate.evaluate(source, receipt, Path(__file__), lambda *_: self.rows, {"rest": ["GET /"]},
                                          access_log=access_log)

    def test_evaluator_receives_exact_bytes_and_cannot_replace_a_run(self):
        self.attach_capacity()
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(result["input_sha256"], self.receipt["input_sha256"])
        for field in ("environment", "exchange"):
            with patch.dict(self.report, {field: {"other": "private"}}), self.assertRaises(ValueError):
                self.evaluate_receipt()

    def test_decision_rechecks_expiry_after_the_evaluator_returns(self):
        with self.assertRaisesRegex(ValueError, "expired"):
            self.evaluate_receipt(times=(3, 4))

    def workflow(self, change=None, mutate=None, timestamp=""):
        docs = access_evidence(self.bound)
        phases = ("source", "converted", "restored")
        rows = [row for phase in phases for row in docs[phase]["observations"]]
        result = candidate.effective_access(self.bound, docs)
        result.update(phases=result.pop("phase_count"), ce="19.6.2", ce_revision=candidate.CE[:11],
                      missing_per_phase=dict.fromkeys(phases, 0), candidate=self.bound["revision"],
                      binary_sha256=self.bound["binary_sha256"])
        if mutate:
            mutate(rows)
        lines = [{"stage": "source", "confirmed": 92}, *rows, result | (change or {})]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "step.txt"
        path.write_text("Isolated CE cleanup verified\n" + "".join(timestamp + json.dumps(row) + "\n" for row in lines))
        self.receipt["effective_access"] = {"candidate": deepcopy(self.bound),
                                            "log_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        return path

    def test_access_log_accepts_the_pinned_driver_output_only(self):
        self.attach_capacity()
        path = self.workflow(timestamp="2026-12-26T21:24:00.1234567Z ")
        verdict = self.evaluate_receipt(access_log=path)
        self.assertEqual(verdict["verdict"], "GO")
        self.assertNotIn("revoked_token", json.dumps(verdict))
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            self.evaluate_receipt(access_log=path)
        for field, value in (("ce_revision", candidate.CE[:10]), ("ce_revision", "a" * 11),
                             ("candidate", "d" * 40), ("binary_sha256", "d" * 64),
                             ("status_differences", 1), ("representation_differences", True)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.evaluate_receipt(access_log=self.workflow({field: value}))

    def test_downloaded_access_step_keeps_runner_markers_and_exact_bytes(self):
        self.attach_capacity()
        path = self.workflow()
        lines = ["##[group]Run export PATH=...", "\x1b[36;1mpython3 -B deploy/ce_access.py\x1b[0m",
                 "shell: /usr/bin/bash -e {0}", "env:", "  LAB_ENVIRONMENT: github-hosted", "##[endgroup]",
                 *path.read_text().splitlines(), "##[debug]Finishing: Compare one private project"]
        log = "".join(f"2026-12-26T21:24:00.{index:07d}Z {line}\r\n" for index, line in enumerate(lines))
        path.write_bytes(log.encode("utf-8-sig"))
        self.receipt["effective_access"]["log_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(self.evaluate_receipt(access_log=path)["verdict"], "GO")
        path.write_bytes(log.replace("\r\n", "\n").encode("utf-8-sig"))
        with self.assertRaises(ValueError):
            self.evaluate_receipt(access_log=path)

    def test_access_step_streams_short_reads_and_hashes_ignored_lines(self):
        self.attach_capacity()
        path = self.workflow(timestamp="2026-12-26T21:24:00.1234567Z ")
        marker = "##[debug]" + "ä" * 50000
        log = (marker + "\r\n" + path.read_text().replace("\n", "\r\n") + marker).encode("utf-8-sig")
        self.receipt["effective_access"]["log_sha256"] = hashlib.sha256(log).hexdigest()

        class ShortReads(io.BytesIO):
            def readinto(self, buf):
                # Split the BOM, multibyte text and records across reads.
                return super().readinto(memoryview(buf)[:1 if self.tell() < 3 else 37])

            def read(self, size=-1):
                if size < 0:
                    raise AssertionError("whole-file read")
                return super().read(size)

        def stream(data):
            step = Mock(spec=Path)
            step.read_bytes.side_effect = AssertionError("whole-file read")
            step.open.return_value = io.BufferedReader(ShortReads(data))
            return step

        self.assertEqual(self.evaluate_receipt(access_log=stream(log))["verdict"], "GO")
        with self.assertRaises(ValueError):
            self.evaluate_receipt(access_log=stream(log + b" "))

    def test_access_step_limits_each_phase_to_the_comparison_plan(self):
        path = self.workflow()
        with patch.dict(candidate.access_contract(), plan=lambda: {"one_case": True}):
            with self.assertRaisesRegex(ValueError, "too many access observations"):
                candidate.access_from_log(path, self.bound, self.receipt["effective_access"])

    def test_access_comparator_loads_only_when_needed_and_is_shared(self):
        self.attach_capacity()
        path = self.workflow()
        access = self.receipt.pop("effective_access")
        candidate.access_contract.cache_clear()
        with patch("candidate.runpy.run_path", wraps=runpy.run_path) as loader:
            result = self.evaluate_receipt()
            self.assertEqual(result["capacity"], "within_profile")
            self.assertEqual(result["verdict"], "NO-GO")
            loader.assert_not_called()
            self.receipt["effective_access"] = access
            self.assertEqual(self.evaluate_receipt(access_log=path)["verdict"], "GO")
            loader.assert_called_once()

    def test_access_step_rejects_duplicate_fields_and_missing_records(self):
        self.attach_capacity()
        path = self.workflow()
        lines = path.read_bytes().splitlines(keepends=True)
        duplicate = lines[2].replace(b"{", b'{"phase":"source",', 1)
        for data in (b"".join(lines[:-1]), b"".join(lines[:2] + [duplicate] + lines[3:])):
            path.write_bytes(data)
            self.receipt["effective_access"]["log_sha256"] = hashlib.sha256(data).hexdigest()
            with self.assertRaises(ValueError):
                self.evaluate_receipt(access_log=path)

    def test_access_log_cannot_override_a_revocation_or_fill_missing_rows(self):
        def regrant(rows):
            row = next(r for r in rows if r["phase"] == "restored" and r["action"] == "revoked_token")
            row.update(actual="allow", status=200, representation="object", effect="visible")

        for corrupt in (regrant, lambda rows: rows.pop(), lambda rows: rows.append(rows[0])):
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                self.evaluate_receipt(access_log=self.workflow(mutate=corrupt))
        path = self.workflow()
        self.receipt["effective_access"]["candidate"]["run_id"] = "other"
        with self.assertRaises(ValueError):
            self.evaluate_receipt(access_log=path)

    def test_requires_access_from_all_three_phases_on_the_same_candidate(self):
        self.attach_capacity()
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")

        def check_rejection():
            result = self.evaluate_receipt()
            self.assertEqual(result["capacity"], "within_profile")
            self.assertFalse(result["checks"]["effective_access"])
            self.assertEqual(result["verdict"], "NO-GO")

        complete = self.receipt.pop("effective_access")
        with self.subTest(missing="effective_access"):
            check_rejection()
        for key in ("run_id", "revision", "binary_sha256", "fixtures_sha256", "clients_sha256", "ce_revision"):
            with self.subTest(key=key):
                evidence = deepcopy(complete)
                self.receipt["effective_access"] = evidence
                evidence["candidate"][key] = "other"
                check_rejection()
        for phase in ("source", "converted", "restored"):
            evidence = deepcopy(complete)
            self.receipt["effective_access"] = evidence
            evidence[phase]["observations"].pop()
            with self.subTest(phase=phase, missing="observation"):
                check_rejection()
            del evidence[phase]
            with self.subTest(phase=phase, missing="phase"):
                check_rejection()

    def test_recomputes_revocation_without_publishing_private_observations(self):
        self.attach_capacity()
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        rows = self.receipt["effective_access"]["restored"]["observations"]
        row = next(r for r in rows if r["action"] == "revoked_token")
        row.update(actual="allow", status=200, representation="object", effect="visible")
        self.explain_access()
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertFalse(result["checks"]["effective_access"])
        self.assertEqual(result["effective_access"]["extra_permissions"], 1)
        self.assertNotIn("revoked_token", json.dumps(result))
        row["role"] = "private-note"
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertNotIn("private-note", json.dumps(result))

    def test_access_drift_is_counted_separately_from_a_changed_grant(self):
        self.attach_capacity()
        matched = self.evaluate_receipt()
        self.assertEqual(matched["verdict"], "GO")
        self.assertNotIn("access_differences_explained", matched["checks"])
        rows = self.receipt["effective_access"]["converted"]["observations"]
        outsider = next(r for r in rows if r["actor"] == "outsider" and r["transport"] == "graphql")
        outsider.update(status=200, representation="masked")
        result = self.evaluate_receipt()
        self.assertTrue(result["checks"]["effective_access"])
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertFalse(result["checks"]["access_differences_explained"])
        self.assertEqual(result["effective_access"]["cases_per_phase"], 92)
        self.assertEqual(result["effective_access"]["phase_count"], 3)
        for key in ("status_differences", "representation_differences"):
            self.assertEqual(result["effective_access"][key], 1)
        self.explain_access()
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        member = next(r for r in rows if r["role"] == "inherited_reporter")
        member.update(actual="deny", status=403, representation="denied", effect="hidden")
        self.explain_access()
        result = self.evaluate_receipt()
        self.assertFalse(result["checks"]["effective_access"])
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertEqual(result["effective_access"]["lost_permissions"], 1)

    def explain_access(self):
        self.receipt["access_review"] = {
            "evidence_sha256": candidate.digest(self.receipt["effective_access"]),
            "explanation": "Private review of the masked project response",
        }

    def test_access_review_is_private_and_bound_to_the_exact_observations(self):
        self.attach_capacity()
        rows = self.receipt["effective_access"]["restored"]["observations"]
        row = next(r for r in rows if r["actor"] == "outsider" and r["transport"] == "rest")
        row["status"] = 404
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        self.explain_access()
        review = self.receipt["access_review"]
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "GO")
        self.assertTrue(result["checks"]["access_differences_explained"])
        for value in review.values():
            self.assertNotIn(value, json.dumps(result))
        for change in ({"explanation": True}, {"explanation": "  "}, {"evidence_sha256": "a" * 64}):
            with self.subTest(change=change), patch.dict(review, change):
                self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        with patch.dict(self.receipt, blocking_issues=[55]):
            self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")
        # The number of differences stays the same.
        row["status"] = 401
        self.assertEqual(self.evaluate_receipt()["verdict"], "NO-GO")

    def test_access_review_tracks_the_approved_log_digest(self):
        self.attach_capacity()

        def change(rows):
            target = next(r for r in rows if r["phase"] == "converted" and r["actor"] == "outsider"
                          and r["transport"] == "rest")
            target["status"] = 404

        counts = {"status_differences": 1}
        log = self.workflow(counts, change)
        self.assertEqual(self.evaluate_receipt(access_log=log)["verdict"], "NO-GO")
        self.explain_access()
        self.assertEqual(self.evaluate_receipt(access_log=log)["verdict"], "GO")
        replacement = self.workflow(counts, change, timestamp="2026-12-26T21:24:00Z ")
        self.assertEqual(self.evaluate_receipt(access_log=replacement)["verdict"], "NO-GO")

    def test_public_blockers_prevent_approval_and_do_not_echo_private_text(self):
        self.attach_capacity()
        self.receipt["blocking_issues"] = [55, 53]
        self.receipt["notes"] = "private-note"
        result = self.evaluate_receipt()
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertEqual(result["blocking_issues"], [
            "https://github.com/git-rust/git-crab/issues/53",
            "https://github.com/git-rust/git-crab/issues/55",
        ])
        self.assertNotIn("private-note", json.dumps(result))
        for invalid in (None, "private-note", [True], [0], [-1], [55, 55], ["private-note"]):
            self.receipt["blocking_issues"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.evaluate_receipt()

    def test_candidate_reports_a_skipped_qa_suite_separately_from_passing_rest(self):
        qa = ("qa", "private-case", "covered", "covered", "scenario", "owner", 200, "client")
        self.rows.append(qa)
        self.assertEqual(self.verdict()["verdict"], "GO")
        for status in ("skipped", "missing"):
            result = self.verdict([self.rows[0], (*qa[:3], status, *qa[4:])])
            self.assertEqual(result["verdict"], "NO-GO")
            self.assertEqual(result["families"]["qa"]["B"][status], 1)
            self.assertEqual(result["families"]["qa"]["A"]["covered"], 1)
            self.assertEqual(result["families"]["rest"]["B"]["covered"], 1)
            self.assertNotIn("private-case", json.dumps(result))

    def test_stale_or_future(self):
        for now in (1, 4):
            with self.assertRaises(ValueError):
                self.admit(now)

    def test_wrong_build(self):
        self.attach_capacity()
        self.assertEqual(self.evaluate_receipt()["verdict"], "GO")
        self.receipt["candidate"] = self.bound | {"binary_sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "unexpected build"):
            self.evaluate_receipt()
        # A stale approval must fail before invoking the evaluator. Exercise
        # the CLI's fail-closed output with the same unexpired receipt.
        with tempfile.TemporaryDirectory() as work:
            source, receipt = (Path(work) / name for name in ("source", "receipt"))
            source.write_bytes(self.input_bytes())
            receipt.write_text(json.dumps(self.receipt))
            cli = Path(__file__).with_name("contract-report.py")
            args = [str(cli), "--candidate", str(receipt), "--evaluator", __file__, str(source)]
            with patch.object(sys, "argv", args), patch("candidate.time.time", return_value=3), \
                    patch("candidate.subprocess.run") as run, redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runpy.run_path(str(cli))["main"](), 2)
            run.assert_not_called()
            self.assertEqual(json.loads(output.getvalue())["verdict"], "NO-GO")

    def test_only_one_round(self):
        del self.raw["rounds"]["B"]
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_origin_did_not_move(self):
        self.raw["rounds"]["B"] = self.raw["rounds"]["A"]
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_client_or_fixture_drift(self):
        self.raw["environment"]["clients"]["runner"] = "different"
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()
        self.raw["environment"]["clients"]["runner"] = "19.6.0"
        self.raw["rounds"]["A"]["state"]["forge"]["projects"] = []
        self.receipt["input_sha256"] = candidate.digest(self.raw)
        with self.assertRaises(ValueError):
            self.admit()

    def test_duplicate_key(self):
        with self.assertRaises(ValueError):
            json.loads('{"rest":1,"rest":2}', object_pairs_hook=candidate.unique)

    def test_reject_incomplete_unknown_or_duplicate(self):
        for rows in ([], self.rows * 2, [("rest", "GET /other", *self.rows[0][2:])]):
            with self.assertRaises(ValueError):
                candidate.summary(self.report, self.bound, self.rows, rows)

    def test_no_credit_for_skips_or_one_sided_results(self):
        self.assertEqual(self.verdict()["verdict"], "GO")
        for status in ("skipped", "failed", "missing"):
            row = self.rows[0]
            actual = [(*row[:3], status, *row[4:])]
            result = self.verdict(actual)
            self.assertEqual(result["verdict"], "NO-GO")

    def test_conversion_is_distinct_from_direct_boot(self):
        self.report["transfer_modes"] = dict.fromkeys(self.report["transfer_modes"], "converted")
        result = self.verdict()
        self.assertTrue(result["checks"]["conversion"])
        self.assertFalse(result["checks"]["direct_boot"])
        self.assertEqual(result["verdict"], "NO-GO")

    def test_local_only_report_is_rejected_without_leaking_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private.json"
            path.write_text('{"passed":true,"private":"fixture-value"}')
            cli = Path(__file__).with_name("contract-report.py")
            run = subprocess.run([sys.executable, "-B", cli, "--candidate", path,
                                  "--evaluator", "absent", path], capture_output=True, check=False)
        self.assertEqual(run.returncode, 2)
        result = json.loads(run.stdout)
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["scope"], "full CE replacement")
        self.assertNotIn("rounds", result)
        self.assertNotIn("candidate", result)
        self.assertNotIn(b"fixture-value", run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
