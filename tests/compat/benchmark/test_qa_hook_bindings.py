"""Reject copied, stale and misclassified local QA webhook observations."""
from copy import deepcopy
import unittest

import ledger
import qa_hook_bindings as bindings


def evidence():
    pins = dict(unchanged=True, paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                stage="done", cases={k: dict(id=k) for k in bindings.STEPS})
    runs = []
    for i in (0, 1):
        rows = {}
        for kind in bindings.STEPS:
            deploy = kind == "deployment"
            rows[kind] = dict(deliveries=2 if deploy else 1, journal=ledger.digest(ledger.encode([kind, i])),
                              differences=["status_changed_at"] if deploy else [])
        runs.append(dict(pins, initial=rows, restart=deepcopy(rows), outcome="difference"))
    return pins, runs


class HookReview(unittest.TestCase):
    def test_six_legs_with_commit_and_journal_readback(self):
        pins, runs = evidence()
        deltas = bindings.validate(runs, pins)
        self.assertEqual(deltas, {"deployment": ["status_changed_at"]})
        qa = {kind: dict(kind="qa", id=kind, disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                         fixture=None, clients=[], scenario_ids=[], roles=[], data_states=[]) for kind in bindings.STEPS}
        patches, cases = bindings.propose(qa, pins["cases"])
        self.assertEqual(len(patches), 3)
        self.assertEqual(len(set(ledger.plan_steps(cases))), 126)
        self.assertEqual([p["scenario_ids"] for p in patches], [[case["case_id"]] for case in cases])
        for patch in patches:
            qa[patch["id"]]["fixture"] = patch["fixture"]
            with self.assertRaises(ValueError):
                bindings.propose(qa, pins["cases"])
            qa[patch["id"]]["fixture"] = None

    def test_fixed_candidate_can_match_without_changing_source_cases(self):
        pins, runs = evidence()
        for run in runs:
            run["outcome"] = "local_match"
            for phase in ("initial", "restart"):
                run[phase]["deployment"]["differences"] = []
        self.assertEqual(bindings.validate(runs, pins), {})

    def test_receipt_reuse_and_split_journal(self):
        pins, runs = evidence()
        for pair in ([runs[0]], [runs[0], runs[0]], runs+runs):
            with self.assertRaises(ValueError):
                bindings.validate(pair, pins)
        for other in bindings.STEPS:
            changed = deepcopy(runs)
            for phase in ("initial", "restart"):
                changed[1][phase]["tag_push"]["journal"] = runs[0][phase][other]["journal"]
            with self.assertRaises(ValueError):
                bindings.validate(changed, pins)

    def test_changes_under_one_phase_are_rejected(self):
        pins, runs = evidence()
        for phase in ("initial", "restart"):
            for kind in bindings.STEPS:
                for key, value in (("deliveries", True), ("deliveries", 3), ("journal", "x"*64),
                                   ("journal", "c"*64), ("new", None)):
                    changed = deepcopy(runs)
                    changed[0][phase][kind][key] = value
                    with self.assertRaises(ValueError):
                        bindings.validate(changed, pins)

    def test_consistent_rewrite_cannot_grant_credit_or_change_target(self):
        pins, runs = evidence()
        for key, value in (("behavioral_passes", False), ("paired", True), ("blocked_legs", []),
                           ("cases", {}), ("outcome", "local_match"), ("unchanged", 1), ("unknown", None)):
            with self.assertRaises(ValueError):
                bindings.validate([r | {key: value} for r in runs], pins)

    def test_unknown_duplicate_and_unstable_differences(self):
        pins, runs = evidence()
        for kind, value in (("tag_push", ["created_at"]), ("deployment", ["status_changed_at"]*2),
                            ("release", ["commit.timestamp", "released_at"]), ("release", ["other"])):
            changed = deepcopy(runs)
            for run in changed:
                for phase in ("initial", "restart"):
                    run[phase][kind]["differences"] = value
            with self.assertRaises(ValueError):
                bindings.validate(changed, pins)
        for phase in ("initial", "restart"):
            runs[0][phase]["release"]["differences"] = ["released_at"]
        with self.assertRaises(ValueError):
            bindings.validate(runs, pins)


if __name__ == "__main__":
    unittest.main()
