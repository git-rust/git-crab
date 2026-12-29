"""Replay a synthetic issue through the scope, ledger, oracle and scorer."""

from functools import partial
from pathlib import Path
import tempfile
import unittest

import ingest
import inventory
import ledger
import oracle
import scoring
from test_ledger import fixture
from test_oracle import ORIGINS, POLICY, observations


class EvidencePipeline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan = self.root / "plan"
        self.bundle = self.root / "bundle"
        self.run = fixture()[0]
        case = POLICY["case_id"]
        row = inventory.contract("rest", "POST /projects/:id/issues", "lib/api/issues.rb#L1", "W04")
        row.update(
            scenario_ids=[case],
            fixture="project",
            roles=["owner"],
            clients=["rest"],
            data_states=["existing"],
            implementation="needs_tests",
        )
        self.row = row
        self.profile = [
            dict(
                case_id=case,
                driver="contract",
                domain=row["domain"],
                config="private",
                role="owner",
                client="rest",
                data_state="existing",
                legs=list(ledger.LEGS),
                steps=[
                    dict(id="create", kind="write"),
                    dict(id="reload", kind="readback"),
                    dict(id="denied", kind="read"),
                ],
            )
        ]
        self.rules = {
            case: dict(outcome="issue.create", attempts=1, purpose="behavior", policy=POLICY)
        }
        self.compare = partial(
            oracle.compare_events,
            origins=ORIGINS,
            probes={"read": ["transaction completed"], "write": ["transaction completed"]},
        )

    def seal(self, *, change_author=False, block_read=False, bad_control=False):
        scope = inventory.freeze(self.plan, [self.row], self.run["gitcrab_sha"], {})
        self.run.update(
            plan_sha256=scope["plan_sha256"],
            scope_sha256=scoring.digest(scope),
            profile_sha256=scoring.digest(self.profile),
        )
        self.lock = scoring.digest([self.run, self.rules])
        events = []
        for case, leg, step in ledger.plan_steps(self.profile):
            for side in ledger.SIDES:
                event = dict(
                    run_id=self.run["run_id"],
                    case_id=case,
                    leg=leg,
                    step=step,
                    attempt=1,
                    side=side,
                    state="observed",
                )
                body = observations(side)[step]
                if change_author and (leg, step, side) == ("B", "reload", "candidate"):
                    body["body"]["author"] = 44
                if block_read and (leg, step, side) == ("C", "reload", "candidate"):
                    event["state"] = "blocked"
                    body = {"reason": "unavailable"}
                if bad_control and (leg, step, side) == ("A", "create", "reference"):
                    body["fixture_ok"] = False
                events.append((event, body))
        shard = ingest.shard(self.run, "contract", events)
        for name, data in (("run", self.run), ("profile", self.profile), ("shard", shard)):
            (self.root / name).write_bytes(ledger.encode(data))
        self.receipt = ingest.pack(
            self.plan, self.root / "run", self.root / "profile", [self.root / "shard"], self.bundle
        )

    def replay(self, expected=None):
        return scoring.recompute(
            ledger.verify(self.bundle, self.receipt),
            self.rules,
            self.compare,
            lock_sha256=self.lock,
            inventory=inventory.previous(self.plan),
            expected=expected,
        )

    def assert_counts(self, report, *, passed, different, unresolved):
        counts = report["full"]
        self.assertEqual(
            (counts["N"], counts["P"], counts["D"], counts["unresolved"]),
            (1, passed, different, unresolved),
        )

    def test_six_legs_one_vote_and_independent_release_decision(self):
        self.seal()
        report = self.replay()
        self.assertEqual(report["execution"]["observed"], 36)
        self.assert_counts(report, passed=1, different=0, unresolved=0)
        self.assertTrue(report["decisions"]["compatibility"])
        self.assertFalse(report["decisions"]["release"])
        self.assertEqual(self.replay(report), report)
        report["full"]["P"] = True  # Equal to 1 in Python but invalid in an integer field.
        with self.assertRaisesRegex(ValueError, "summary does not reproduce"):
            self.replay(report)

    def test_changed_author_and_blocked_leg_keep_both_causes(self):
        self.seal(change_author=True, block_read=True)
        report = self.replay()
        self.assert_counts(report, passed=0, different=1, unresolved=0)
        causes = {(b["leg"], b["step"], b["reason"]) for b in report["blockers"] if "leg" in b}
        self.assertEqual(causes, {("B", "reload", "difference"), ("C", "reload", "blocked")})
        events = ledger.verify(self.bundle, self.receipt)[3]
        result = self.compare(events, POLICY, leg="B", attempt=1)
        self.assertEqual(
            result["diff"], [{"step": "reload", "path": "/body/author", "reason": "identity"}]
        )

    def test_bad_reference_keeps_vote_unresolved(self):
        self.seal(bad_control=True)
        report = self.replay()
        self.assert_counts(report, passed=0, different=0, unresolved=1)
        self.assertIn("invalid_oracle", {b["reason"] for b in report["blockers"]})
        self.assertFalse(report["decisions"]["compatibility"])

    def test_unsealed_inventory_blocks_all_decisions_even_on_matching_evidence(self):
        self.row["fixture"] = None
        self.seal()
        report = self.replay()
        self.assertEqual(report["execution"]["observed"], 36)
        self.assertTrue(report["provisional"])
        self.assertIn("unsealed_scope", {b["reason"] for b in report["blockers"]})
        self.assertFalse(any(report["decisions"].values()))
