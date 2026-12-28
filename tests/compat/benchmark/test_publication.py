"""Round-trip F01, F02, F05 and F06 through the HTTP report CLI."""
import contextlib
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

import ledger
import publication
import scoring
import test_ledger


class Publication(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home / "report"

    def prepare(self, states, *, sealed=True):
        run, scope, _, _ = test_ledger.fixture()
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


if __name__ == "__main__":
    unittest.main()
