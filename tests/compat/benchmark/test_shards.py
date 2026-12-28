"""Replay a complete private ledger and mutate its scheduling envelope."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import ingest
import ledger
import shards
import test_ledger


def fixture():
    run, scope, profile, events = test_ledger.fixture()
    cases, bindings, batches = [], {}, []
    for key, needs in (("prepare", []), ("rest", ["prepare"]), ("git", ["prepare"]),
                       ("readback", ["rest"]), ("perf", ["prepare"])):
        case = dict(profile[0], case_id=key, driver="capacity" if key == "perf" else "contract")
        cases.append(case)
        bindings[key] = dict(needs=needs, issues=[853 + len(cases)], attempts=2, timeout_s=60,
                             inputs=[f"src/{key}.rs"])
    run["profile_sha256"] = shards.digest(cases)
    plan = shards.schedule(run, scope, cases, bindings)
    for case in cases:
        key = case["case_id"]
        records = [(dict(event, case_id=key, attempt=i), data) for i in (1, 2) for event, data in events]
        batches.append(shards.envelope(plan, key, ingest.shard(run, case["driver"], records)))
    return (run, scope, cases, bindings), plan, batches


class Schedule(unittest.TestCase):
    def setUp(self):
        self.args, self.plan, self.batches = fixture()
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sealed"
        self.trusted = shards.digest(self.plan)

    def verify(self, batches=None):
        return shards.finalize(self.out, *self.args, self.batches if batches is None else batches,
                               parallel=3, trusted_plan=self.trusted)

    def test_schedule(self):
        self.assertEqual(self.plan, shards.schedule(*self.args))
        self.assertEqual(self.plan["deadline_s"], 240)
        self.assertEqual([[j["case_id"] for j in w] for w in self.plan["waves"]],
                         [["prepare"], ["git", "rest"], ["perf"], ["readback"]])
        self.assertTrue(self.plan["waves"][2][0]["dedicated"])

    def test_issue_inputs_and_selectors(self):
        for focus in (dict(issues=[855]), dict(changed=["src/rest.rs"]), dict(selectors=["rest"])):
            plan = shards.schedule(*self.args, **focus)
            self.assertFalse(plan["full"])
            self.assertFalse(plan["historical_accepted"])
            self.assertEqual(plan["omitted"], ["git", "perf"])
            with self.assertRaises(ValueError):
                shards.finalize(self.out, *self.args, self.batches, parallel=3, trusted_plan=shards.digest(plan))

    def test_shared_or_unknown_path_reruns_everything(self):
        shared = ("tests/compat/benchmark/oracle.py", "tests/compat/benchmark/clients.tsv",
                  "tests/compat/benchmark/ce-19.6.2-routing.jsonl", "tests/scenarios.tsv",
                  "tests/fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json", "tools/e8/coverage.json",
                  "scripts/compat.py", "migrations/1.sql", "Cargo.lock")
        # A mapped shared input must still invalidate more than its named consumer.
        self.args[-1]["rest"]["inputs"].extend(shared)
        for name in (*shared, "unknown.json"):
            with self.subTest(path=name):
                plan = shards.schedule(*self.args, selectors=["rest"], changed=[name])
                self.assertTrue(plan["full"])
                self.assertEqual(plan["omitted"], [])
                self.assertFalse(plan["historical_accepted"])

    def test_reject_invalid_selectors_and_paths(self):
        for focus in (dict(issues=[0]), dict(selectors=["unknown"]), dict(changed=["../outside"]),
                      dict(changed=["Cargo.lock", "../outside"]), dict(parallel=True)):
            with self.assertRaises(ValueError):
                shards.schedule(*self.args, **focus)

    def test_reject_dropped_binding_and_cycles(self):
        for key in ("missing", "unknown", "cycle", "budget"):
            args = deepcopy(self.args)
            bindings = args[-1]
            if key == "missing":
                del bindings["git"]
            elif key == "budget":
                bindings["git"]["attempts"] = True
            else:
                bindings["prepare"]["needs"] = ["git" if key == "cycle" else "unknown"]
            with self.assertRaises(ValueError):
                shards.schedule(*args)

    def test_verified_round_trip_is_arrival_order_independent(self):
        receipt = self.verify(self.batches[::-1])
        summary = ledger.summary(self.out, receipt)
        self.assertEqual(summary["observations"]["blocked"], 20)
        self.assertEqual(summary["observations"]["observed"], 60)
        self.assertNotIn("passed", summary)
        again = shards.finalize(self.out.parent / "other", *self.args, self.batches,
                                parallel=3, trusted_plan=self.trusted)
        self.assertEqual(receipt, again)

    def test_missing_shard_is_named(self):
        missing, _ = shards.reconcile(self.plan, self.batches[:-1], trusted_plan=self.trusted)
        self.assertEqual(missing, ["perf"])
        with self.assertRaises(ValueError):
            self.verify(self.batches[:-1])
        self.assertFalse(self.out.exists())

    def test_old_build_or_mixed_manifest_rejected(self):
        for target in ("schedule_sha256", "run_sha256"):
            batches = deepcopy(self.batches)
            item = batches[0] if target == "schedule_sha256" else batches[0]["batch"]
            item[target] = "f" * 64
            with self.assertRaises(ValueError):
                self.verify(batches)
        self.args[0]["machine_sha256"] = "1" * 64
        with self.assertRaises(ValueError):
            self.verify()

    def test_disabled_module_or_timeout_change(self):
        self.args[-1]["git"]["timeout_s"] = 61
        with self.assertRaises(ValueError):
            self.verify()

    def test_duplicate_wrong_case_and_selective_retry(self):
        with self.assertRaises(ValueError):
            self.verify(self.batches * 2)
        for drop in (1, 8):
            batches = deepcopy(self.batches)
            del batches[0]["batch"]["records"][-drop:]
            with self.assertRaises(ValueError):
                self.verify(batches)
        self.batches[0]["batch"]["records"][0]["event"]["case_id"] = "git"
        with self.assertRaises(ValueError):
            self.verify()


if __name__ == "__main__":
    unittest.main()
