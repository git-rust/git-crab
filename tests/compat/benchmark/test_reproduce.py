"""Independent synthetic HTTP runs. No service is contacted or credited."""

import contextlib
from dataclasses import replace
import io
from pathlib import Path
import tempfile
import unittest

import budgets
import ledger
import publication
import reproduce
import scoring
import serial_report
import test_budgets
import test_ledger


def series(run, directory, memory, *, block=None, count=8):
    plans, results = {}, {}
    ce, rust = run["image_sha256"], run["binary_sha256"]
    for leg in serial_report.LEGS:
        data = test_budgets.example(count=count, comparison=leg, memory=memory if leg == "A" else 10)
        plan = plans[leg] = data["plan"]
        plan["environment"].update(host=run["machine_sha256"], fixture=run["fixture_sha256"])
        plan["builds"] = dict(baseline=rust if leg == "C" else ce, candidate=ce if leg == "C" else rust)
        if leg == block:
            results[leg] = dict(blocked="transfer_failed")
            continue
        results[leg] = data["trials"]
        for trial in results[leg]:
            trial.update(plan_sha256=budgets.freeze(plan), environment=plan["environment"],
                         build=plan["builds"][trial["side"]])
    lock = serial_report.pin(run, plans)
    raw = ledger.encode(dict(plans=plans, results=results, lock=lock))
    path = directory / "series"
    path.write_bytes(raw)
    return dict(serial=path, serial_lock=lock, serial_receipt=ledger.digest(raw))


class Reproduce(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.scope = self.home / "scope"
        self.scope.mkdir()
        self.rules = {}
        self.cases = []
        self.inventory = []
        self.legs = ["A"]

    def prepare(self, attempts=1, approved=True, legs=None):
        self.legs = legs or self.legs
        self.attempts = attempts
        for i in range(2):
            name = f"private-case-{i}"
            self.cases.append(dict(case_id=name, domain="W02", driver="contract", client="rest",
                                   role="owner", config="private", data_state="full", legs=self.legs,
                                   steps=[dict(id="read", kind="read")]))
            self.inventory.append(dict(id=name, kind="rest", exclusion=None, implementation="needs_tests",
                                       disposition="required", scenario_ids=[name], roles=["owner"],
                                       clients=["rest"], data_states=["full"], required_legs=self.legs))
            fields = {"/body/id": dict(op="bind", name="issue", domain="issue"),
                      "/body/ready": dict(op="expect", value=True)}
            step = dict(id="read", status=200, effects=0, fields=fields)
            self.rules[name] = dict(outcome=name, purpose="behavior", attempts=attempts,
                                    policy=dict(case_id=name, version=1, steps=[step]))
        raw = b"".join(ledger.encode(r) for r in self.inventory)
        self.run, self.lock, _, _ = test_ledger.fixture()
        self.lock.update(counts={"rest": 2}, plan_sha256=ledger.digest(raw),
                         approved=approved, blockers={} if approved else {"mapping": 1})
        self.run.update(plan_sha256=self.lock["plan_sha256"], scope_sha256=scoring.digest(self.lock))
        (self.scope / "inventory.jsonl").write_bytes(raw)
        (self.scope / "scope.lock.json").write_bytes(ledger.encode(self.lock))
        (self.home / "rules").write_bytes(ledger.encode(self.rules))

    def capture(self, name, *, override=None, change=None, received=None, role=None, serial=None):
        folder = self.home / name
        folder.mkdir()
        cases = [dict(c, role=role) if role else c for c in self.cases]
        run = dict(self.run, run_id=name, profile_sha256=scoring.digest(cases))
        run.update(override or {})
        records = []
        for i, case in enumerate(cases):
            for leg in self.legs:
                for attempt in range(1, (received or self.attempts) + 1):
                    for side in ledger.SIDES:
                        event = dict(case_id=case["case_id"], run_id=run["run_id"], attempt=attempt,
                                     leg=leg, step="read", side=side, state="observed")
                        identity = (70 if name == "left" else 90) + int(side == "candidate")
                        data = dict(transport=True, fixture_ok=True, status=200, effects=[],
                                    body={"ready": True, "id": identity, "other": "private-value"},
                                    headers={"Content-Type": "application/json"})
                        if change:
                            change(i, event, data)
                        records.append((event, data))
        bundle = folder / "bundle"
        receipt = ledger.seal(bundle, run, self.lock, cases, records if name == "left" else records[::-1])
        lock = scoring.digest([run, self.rules])
        report = folder / "report"
        report.mkdir()
        options = series(run, folder, **serial) if serial else {}
        for file, raw in publication.rebuild(bundle, receipt, self.scope, self.rules, lock, **options).items():
            (report / file).write_bytes(raw)
        return reproduce.Experiment(bundle, receipt, lock, report, **options)

    def cli(self, first, second, expected):
        args = ["--scope", str(self.scope), "--rules", str(self.home / "rules")]
        for label, item in (("first", first), ("second", second)):
            for key, value in vars(item).items():
                if value is not None:
                    args.extend([f"--{label}-" + key.replace("_", "-"), str(value)])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = reproduce.main(args)
        raw = output.getvalue()
        self.assertEqual(result, expected, raw)
        self.assertNotIn("private-", raw)
        self.assertNotIn(str(self.home), raw)
        data = ledger.decode(raw)
        self.assertEqual(data["report_reproducible"], expected == 0)
        self.assertFalse(data["release"])
        self.assertFalse(data["benchmark_ready"])
        self.assertFalse(data["product_ready"])
        self.assertEqual(set(data["gates"].values()), {"blocked"})
        return data

    def test_reordered_events_and_bound_ids(self):
        self.prepare(attempts=2)
        left, right = self.capture("left"), self.capture("right")
        self.assertNotEqual(left.receipt, right.receipt)
        self.assertNotEqual(left.lock, right.lock)
        data = self.cli(left, right, 0)
        self.assertEqual(data["first"]["counts"], dict(N=2, P=2, D=0, unresolved=0))
        self.assertEqual(data["second"]["execution"]["expected"], 8)
        self.assertEqual(data["changes"], {})

    @staticmethod
    def fail(index):
        def change(i, event, data):
            if i == index and event["side"] == "candidate":
                data["body"]["other"] = "private-wrong"
        return change

    def test_red_report_can_reproduce(self):
        self.prepare()
        left = self.capture("left", change=self.fail(0))
        right = self.capture("right", change=self.fail(0))
        self.assertEqual(self.cli(left, right, 0)["first"]["counts"]["D"], 1)

    def test_same_score_and_distinct_failed_case(self):
        self.prepare()
        data = self.cli(self.capture("left", change=self.fail(0)), self.capture("right", change=self.fail(1)), 1)
        self.assertEqual(data["first"]["counts"], data["second"]["counts"])
        self.assertEqual(data["changes"]["attempt_outcome"], 2)
        self.assertIn("cases.csv", data["changes"])

    def test_both_engines_can_drift_together(self):
        self.prepare()

        def move(_, event, data):
            data["body"]["other"] = "private-new"

        result = self.cli(self.capture("left"), self.capture("right", change=move), 1)
        self.assertEqual(result["changes"], {"normalized_observation": 4})
        self.assertEqual(result["first"]["counts"]["P"], 2)

    def test_changed_failing_status_under_same_outcome(self):
        self.prepare()

        def refusal(status):
            def change(_, event, data):
                if event["side"] == "candidate":
                    data.update(status=status, body={})
            return change

        result = self.cli(self.capture("left", change=refusal(409)), self.capture("right", change=refusal(422)), 1)
        self.assertEqual(result["first"]["counts"]["D"], 2)
        self.assertEqual(result["changes"], {"unprojected_observation": 2})

    def test_explicit_blockers_remain_blocked(self):
        self.prepare(approved=False, legs=["A", "B", "C"])

        def blocked(_, event, data):
            if event["leg"] != "A":
                event["state"] = "blocked"
                data.clear()
                data.update(reason="private-failure")

        result = self.cli(self.capture("left", change=blocked), self.capture("right", change=blocked), 0)
        self.assertEqual(result["first"]["execution"]["blocked"], 8)
        self.assertEqual(result["first"]["counts"]["unresolved"], 2)
        self.assertTrue(result["first"]["provisional"])

    def test_changed_observation_state(self):
        self.prepare()

        def skip(_, event, data):
            event["state"] = "skipped"

        data = self.cli(self.capture("left"), self.capture("right", change=skip), 1)
        self.assertEqual(data["changes"]["event_state"], 4)
        self.assertIn("summary.execution", data["changes"])

    def test_reused_evidence_or_run_id(self):
        self.prepare()
        left = self.capture("left")
        right = self.capture("right", override=dict(run_id="left", runtime="other"))
        self.assertEqual(self.cli(left, left, 2)["rejection"], "pair.reused_evidence")
        self.assertEqual(self.cli(left, right, 2)["rejection"], "pair.reused_run_id")

    def test_wrong_trusted_pins_and_substituted_artifact(self):
        self.prepare()
        left, right = self.capture("left"), self.capture("right")
        self.assertEqual(self.cli(left, replace(right, lock="a" * 64), 2)["rejection"], "second.scoring_lock")
        self.assertEqual(self.cli(replace(left, receipt="b" * 64), right, 2)["rejection"], "first.ledger")
        path = next((right.bundle / "artifacts").iterdir())
        path.write_bytes(b"{}")
        self.assertEqual(self.cli(left, right, 2)["rejection"], "second.ledger")

    def test_unreferenced_artifact_rejected(self):
        self.prepare()
        left, right = self.capture("left"), self.capture("right")
        (left.bundle / "artifacts" / "orphan").write_bytes(b"{}")
        self.assertEqual(self.cli(left, right, 2)["rejection"], "first.artifacts")

    def test_both_reports_omit_final_planned_attempt(self):
        self.prepare(attempts=2)
        data = self.cli(self.capture("left", received=1), self.capture("right", received=1), 2)
        self.assertEqual(data["rejection"], "first.coverage")

    def test_run_alias_checked_before_cross_run_comparison(self):
        self.prepare()
        left, right = self.capture("left"), self.capture("right")
        path = right.report / "summary.json"
        raw = ledger.decode(path.read_bytes())
        raw["provenance"]["run_id"] = publication.alias("left")
        path.write_bytes(ledger.encode(raw))
        self.assertEqual(self.cli(left, right, 2)["rejection"], "second.export")

    def test_controlled_build_and_environment_must_match(self):
        self.prepare()
        left = self.capture("left")
        for field in ("binary_sha256", "driver_sha", "machine_sha256", "config_sha256", "fixture_seed"):
            right = self.capture(field, override={field: "7" * len(self.run[field])})
            self.assertEqual(self.cli(left, right, 2)["rejection"], "pair." + field)

    def test_changed_role_or_profile(self):
        self.prepare(approved=False)
        data = self.cli(self.capture("left"), self.capture("right", role="reader"), 2)
        self.assertEqual(data["rejection"], "pair.profile_sha256")

    def test_forged_export_or_extra_file(self):
        self.prepare()
        left, right = self.capture("left"), self.capture("right")
        for path in right.report.iterdir():
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            self.assertEqual(self.cli(left, right, 2)["rejection"], "second.export")
            path.write_bytes(original)
        (left.report / "extra").touch()
        self.cli(left, right, 2)

    def test_same_blocked_serial_series_is_not_acceptance(self):
        self.prepare()
        params = dict(memory=10, block="C")
        result = self.cli(self.capture("left", serial=params), self.capture("right", serial=params), 0)
        self.assertEqual(result["first"]["serial"]["C"], "blocked")

    def test_measured_serial_drift_is_independent_of_http(self):
        self.prepare()
        left = self.capture("left", serial=dict(memory=10))
        right = self.capture("right", serial=dict(memory=12))
        result = self.cli(left, right, 1)
        self.assertEqual(result["first"]["counts"], result["second"]["counts"])
        self.assertEqual(result["changes"]["serial_leg"], 1)
        self.assertIn(dict(reason="serial_leg", leg="A"), result["examples"])

    def test_serial_profile_or_presence_changed(self):
        self.prepare()
        left = self.capture("left", serial=dict(memory=10))
        self.assertEqual(self.cli(left, self.capture("right"), 2)["rejection"], "pair.serial_presence")
        other = self.capture("other", serial=dict(memory=10, count=12))
        self.assertEqual(self.cli(left, other, 2)["rejection"], "pair.serial_plan")

    def test_serial_receipt_is_independent(self):
        self.prepare()
        left = self.capture("left", serial=dict(memory=10))
        right = self.capture("right", serial=dict(memory=10))
        self.assertEqual(self.cli(left, replace(right, serial_receipt=left.serial_receipt), 2)["rejection"],
                         "second.serial_inputs")
        self.cli(replace(left, serial_lock=None), right, 2)


if __name__ == "__main__":
    unittest.main()
