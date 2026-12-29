"""Round-trip F01, F02, F05 and F06 through the HTTP report CLI."""
import contextlib
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

import budgets
import ledger
import publication
import report_history
import scoring
import serial_report
import test_budgets
import test_ledger


class Publication(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home / "report"

    def prepare(self, states, *, sealed=True, old=False, drift=False):
        run, scope, _, _ = test_ledger.fixture()
        if old:
            run.update(run_id="historical", gitcrab_sha="6"*40, binary_sha256="7"*64)
            scope.update(gitcrab_sha=run["gitcrab_sha"])
        if drift:
            run["fixture_sha256"] = "9" * 64
        rules, cases, inventory, records = {}, [], [], []
        for i, status in enumerate(states):
            name = f"canary-{i}"
            cases.append(dict(case_id=name, domain="W02", driver="contract", client="rest",
                              role="owner", config="private", data_state="full", legs=["A"],
                              steps=[dict(id="read", kind="read")]))
            inventory.append(dict(id=name, kind="rest", exclusion=None, implementation="needs_tests",
                                  disposition="required", scenario_ids=[name], roles=["owner"],
                                  clients=["rest"], data_states=["full"], required_legs=["A"]))
            step = dict(id="read", status=200, effects=0, fields={"/body": dict(op="expect", value={"ok": True})})
            rules[name] = dict(outcome=name, purpose="behavior", attempts=1,
                               policy=dict(case_id=name, version=1, steps=[step]))
            for side in ledger.SIDES:
                candidate = side == "candidate"
                state = "blocked" if candidate and status == "blocked" else "observed"
                event = dict(run_id=run["run_id"], case_id=name, attempt=1, leg="A", step="read",
                             side=side, state=state)
                wrong = status == ("difference" if candidate else "invalid")
                data = dict(transport=True, fixture_ok=True, status=200, body={"ok": not wrong},
                            effects=[], headers={"Content-Type": "application/json"})
                if state == "blocked":
                    data = {"reason": "canary-private", "detail": {"raw": "canary@example.org"}}
                records.append((event, data))
        raw = b"".join(ledger.encode(row) for row in inventory)
        scope.update(counts={"rest": len(cases)}, approved=sealed, blockers={} if sealed else {"review": 1},
                     plan_sha256=ledger.digest(raw))
        run.update(profile_sha256=scoring.digest(cases), scope_sha256=scoring.digest(scope),
                   plan_sha256=scope["plan_sha256"])
        (self.home / "inventory.jsonl").write_bytes(raw)
        (self.home / "scope.lock.json").write_bytes(ledger.encode(scope))
        (self.home / "rules").write_bytes(ledger.encode(rules))
        root = self.home / "ledger"
        receipt = ledger.seal(root, run, scope, cases, records)
        self.args = ["--ledger", str(root), "--receipt", receipt, "--out", str(self.out),
                     "--scope", str(self.home), "--rules", str(self.home / "rules"),
                     "--lock", scoring.digest([run, rules])]

    def command(self, mode, expected):
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            code = publication.main([mode, *self.args])
        self.assertEqual(code, expected, stream.getvalue())
        result = json.loads(stream.getvalue())
        self.assertFalse(result["release"])
        self.assertEqual(result["verified"], expected != 2)
        return result

    def test_scoped_positive_and_no_release(self):
        self.prepare(["match"])
        self.assertEqual(self.command("write", 0)["compatibility"]["percent"], "100%")
        self.command("verify", 0)
        self.assertIn("HTTP profile only", (self.out / "compat_report.md").read_text())

    def baseline(self, old, current, *, drift=False):
        root = self.home
        self.home = root / "prior"
        self.home.mkdir()
        self.prepare(old, old=True, drift=drift)
        prior = []
        for key, value in zip(self.args[::2], self.args[1::2]):
            if key != "--out":
                prior.extend(["--previous-" + key[2:], value])
        self.home = root
        self.prepare(current)
        self.args.extend(prior)

    def test_historical_rows_do_not_supply_current_evidence(self):
        self.baseline(
            ["difference", "match", "match", "match"],
            ["match", "difference", "blocked"],
        )
        self.command("write", 1)
        self.command("verify", 1)
        data = json.loads((self.out / "summary.json").read_text())
        self.assertEqual(data["full"]["P"], 1)
        self.assertEqual(data["full"]["N"], 3)
        history = data["history"]
        self.assertTrue(history["historical"])
        self.assertEqual(history["gitcrab_sha"], "6" * 40)
        self.assertEqual(
            history["counts"], dict(resolved=1, regressed=1, inconclusive=1, removed=1)
        )
        rows = list(csv.DictReader((self.out / "history.csv").read_text().splitlines()))
        self.assertEqual(len(rows), 4)
        self.assertEqual({row["transition"] for row in rows}, set(history["counts"]))
        self.assertIn("| removed | 1 |", (self.out / "compat_report.md").read_text())
        for path in self.out.iterdir():
            self.assertNotIn("canary", path.read_text())
        (self.out / "history.csv").write_bytes(b"")
        self.command("verify", 2)

    def test_changed_definition_is_never_a_resolution(self):
        old = dict(status="difference", definition="older")
        new = dict(status="match", definition="revised")
        self.assertEqual(report_history.transition(old, new, True), "changed_scope")

    def test_smaller_green_scope_requires_review(self):
        self.baseline(["match", "difference"], ["match"])
        result = self.command("write", 1)
        self.assertFalse(result["unchanged_scope_pass"])
        self.assertEqual(result["compatibility"]["percent"], "100%")

    def test_new_and_incomparable_are_not_resolutions(self):
        self.baseline(["difference"], ["match", "match"], drift=True)
        self.command("write", 1)
        data = json.loads((self.out / "summary.json").read_text())
        self.assertEqual(data["history"]["counts"], dict(added=1, incomparable=1))

    def test_recheck_prior_receipt_and_require_all_inputs(self):
        self.baseline(["difference"], ["match"])
        self.assertTrue(self.command("write",0)["unchanged_scope_pass"])
        self.command("verify",0)
        (self.home/"prior"/"rules").write_bytes(b"{}")
        self.command("verify",2)
        self.args=self.args[:-2]
        self.command("verify",2)

    def test_mixed_preserves_all_outcomes_and_hides_payloads(self):
        self.prepare(["match"] * 7 + ["difference", "invalid", "blocked"])
        self.assertEqual(self.command("write", 1)["compatibility"]["percent"], "70%")
        self.command("verify", 1)
        self.assertIn("| 10 | 7 | 1 | 2 | 70% | 80% | 87.5% |", (self.out / "compat_report.md").read_text())
        rows = list(csv.DictReader((self.out / "cases.csv").read_text().splitlines()))
        self.assertEqual(len(rows), 10)
        self.assertEqual(sum(r["status"] == "match" for r in rows), 7)
        for file in self.out.iterdir():
            self.assertNotIn("canary", file.read_text())

    def test_first_failure_links_to_bound_artifacts_and_excludes_payloads(self):
        self.prepare(["match", "difference", "invalid", "blocked"])
        self.command("write", 1)
        rows = list(csv.DictReader((self.out / "differences.csv").read_text().splitlines()))
        self.assertEqual([r["result"] for r in rows], ["difference", "invalid_oracle", "blocked"])
        self.assertEqual(len({r["selector"] for r in rows}), 3)
        events = json.loads((self.home / "ledger" / "events.json").read_text())
        for row, name in zip(rows, ("canary-1", "canary-2", "canary-3"), strict=True):
            self.assertEqual(row["case"], publication.alias(name))
            for event in [e for e in events if e["case_id"] == name]:
                self.assertEqual(row[event["side"]], "sha256-" + event["artifact_sha256"])
        self.assertEqual((rows[0]["field"], rows[0]["diagnostic"]), ("/body/*", "value"))
        self.assertEqual(rows[2]["side"], "candidate")
        self.assertEqual(rows[2]["field"], "unspecified")
        detail = (self.out / "details.html").read_text()
        self.assertEqual(detail.count("<details>"), 3)
        self.assertIn(rows[1]["selector"], detail)
        self.assertNotIn("canary", detail)
        self.assertNotIn("<script", detail)
        self.assertNotIn("/body/ok", detail)
        self.command("verify", 1)

    def test_empty_detail_table_never_claims_release(self):
        self.prepare(["match"])
        self.command("write", 0)
        self.assertEqual(len((self.out / "differences.csv").read_text().splitlines()), 1)
        self.assertIn("Check scope", (self.out / "details.html").read_text())
        self.assertIn("details.html", (self.out / "compat_report.md").read_text())

    def test_unreviewed_scope_withholds_percentages(self):
        self.prepare(["match"], sealed=False)
        self.assertEqual(self.command("write", 1)["compatibility"]["percent"], "withheld")
        for file in self.out.iterdir():
            self.assertNotIn("100%", file.read_text())

    def test_boot_refusal_stays_unresolved(self):
        self.prepare(["blocked"])
        self.command("write", 1)
        self.assertIn("| 1 | 0 | 0 | 1 | 0% | 0% | N/A |", (self.out / "compat_report.md").read_text())

    def test_edited_projection_fails_even_with_intact_ledger(self):
        self.prepare(["match"])
        self.command("write", 0)
        for file in self.out.iterdir():
            original = file.read_bytes()
            file.write_bytes(original + b" ")
            self.command("verify", 2)
            file.write_bytes(original)
        (self.out / "unexpected").write_text("extra")
        self.command("verify", 2)

    def test_reject_stale_lock_and_preserve_existing_output(self):
        self.prepare(["match"])
        self.command("write", 0)
        self.command("write", 2)
        self.command("verify", 0)
        self.args[-1] = "a" * 64
        self.command("verify", 2)

    def test_reject_substituted_inventory(self):
        self.prepare(["match"])
        (self.home / "inventory.jsonl").write_bytes(b"")
        self.command("write", 2)
        self.assertFalse(self.out.exists())

    def test_reject_substituted_artifact(self):
        self.prepare(["match"])
        next((self.home / "ledger/artifacts").iterdir()).write_bytes(b"{}")
        self.command("write", 2)
        self.assertFalse(self.out.exists())

    def serial(self, *, block=None, slow=False):
        self.prepare(["match"])
        run = ledger.verify(self.home / "ledger", self.args[3])[0]
        plans, results = {}, {}
        for leg in serial_report.LEGS:
            fixture = test_budgets.example(comparison=leg, memory=12 if slow and leg == "B" else 10)
            plan = plans[leg] = fixture["plan"]
            plan["environment"].update(host=run["machine_sha256"], fixture=run["fixture_sha256"])
            ce, rust = run["image_sha256"], run["binary_sha256"]
            plan["builds"] = dict(baseline=rust if leg == "C" else ce, candidate=ce if leg == "C" else rust)
            if leg == block:
                results[leg] = {"blocked":"transfer_failed"}
                continue
            results[leg] = fixture["trials"]
            for trial in results[leg]:
                trial.update(plan_sha256=budgets.freeze(plan), environment=plan["environment"],
                             build=plan["builds"][trial["side"]])
        lock = serial_report.pin(run, plans)
        path = self.home / "series"
        data = {"plans":plans, "results":results, "lock":lock}
        path.write_bytes(ledger.encode(data))
        self.args.extend(["--serial", str(path), "--serial-lock", lock,
                          "--serial-receipt", ledger.digest(path.read_bytes())])
        return data, path, run

    def test_exact_trials_in_three_views(self):
        self.serial()
        self.assertTrue(self.command("write", 0)["serial_budget_met"])
        self.command("verify", 0)
        stats = json.loads((self.out / "summary.json").read_text())["performance"]
        rows = list(csv.DictReader((self.out / "performance.csv").read_text().splitlines()))
        self.assertEqual(len(rows), 54)
        self.assertFalse(stats["capacity_verified"])
        for row in rows:
            metric = stats["legs"][row["leg"]]["metrics"][row["metric"]]
            self.assertEqual(float(row["delta"]), metric["delta"])
            self.assertEqual(float(row["candidate"]), metric["candidate"])
            self.assertEqual(row["unstable"], "False")
        self.assertIn("| A | all.p95_ns | 1000000000.0 |", (self.out / "compat_report.md").read_text())
        (self.out / "performance.csv").write_bytes(b"")
        self.command("verify", 2)

    def test_missing_leg_and_regression_leave_the_behavior_score_intact(self):
        self.serial(block="C",slow=True)
        result = self.command("write", 1)
        self.assertFalse(result["serial_budget_met"])
        self.assertEqual(result["compatibility"]["percent"], "100%")
        self.command("verify", 1)
        report = (self.out / "compat_report.md").read_text()
        self.assertIn("| C | rust → C | blocked | transfer_failed |",report)
        self.assertIn("| B | mean_mib | 10.0 | 12.0 | 2.0 | 20.0 |", report)
        rows = list(csv.DictReader((self.out / "performance.csv").read_text().splitlines()))
        self.assertEqual(len(rows),37)
        self.assertEqual(rows[-1]["blockers"],"transfer_failed")
        self.assertEqual(rows[-1]["baseline"],"")
        self.assertIn("miss.mean_mib", rows[18]["blockers"])

    def test_external_pins_and_missing_trials_fail_closed(self):
        data, path, run = self.serial(block="C")
        data["results"]["C"]["blocked"]="canary-private"
        path.write_bytes(ledger.encode(data))
        self.command("write",2)
        self.args[-1] = ledger.digest(path.read_bytes())
        self.command("write",2)
        data["results"]["C"]["blocked"]="not_run"
        data["results"]["A"].pop()
        path.write_bytes(ledger.encode(data))
        self.args[-1] = ledger.digest(path.read_bytes())
        self.command("write",2)
        for field in ("machine_sha256","fixture_sha256","image_sha256","binary_sha256"):
            with self.assertRaises(ValueError):
                serial_report.pin({**run,field:"7"*64},data["plans"])
        self.assertNotEqual(data["lock"],serial_report.pin({**run,"run_id":"rerun"},data["plans"]))
        self.args=self.args[:-2]
        self.command("write",2)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
