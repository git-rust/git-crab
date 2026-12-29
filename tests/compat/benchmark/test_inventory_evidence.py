"""Verify the frozen source rows against actual finalized six-leg HTTP ledgers."""
import contextlib
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import inventory
import joined_report
import ledger
import publication
import scoring
import test_direct_b_objects
import test_direct_c_objects
import test_ledger
import test_reproduce
import test_scope_table


def freeze(home, state, *, pending=False, shared=False, hole=False):
    items = test_scope_table.entries()
    profile = test_scope_table.profile()
    if hole:
        items[0]["roles"].append("guest")
    if shared:
        items[1].update({k: items[0][k] for k in ("fixture", "roles", "clients", "data_states",
                                                  "scenario_ids", "implementation")})
    elif not pending:
        items.pop(1)
    if not pending:
        items = [r for r in items if r["disposition"] != "needs_review"]
    run, _, _, _ = test_ledger.fixture()
    root = home / "scope"
    inventory.freeze(root, items, run["gitcrab_sha"], {"e8-plan.tsv": inventory.PLAN})
    frozen = ledger.decode((root / "scope.lock.json").read_bytes())
    run.update(scope_sha256=scoring.digest(frozen), plan_sha256=frozen["plan_sha256"],
               profile_sha256=scoring.digest(profile))
    name = profile[0]["case_id"]
    step = dict(id="read", status=200, effects=0, fields={"/body": dict(op="expect", value={"ok": True})})
    rules = {name: dict(outcome="private-outcome", purpose="behavior", attempts=1,
                        policy=dict(case_id=name, version=1, steps=[step]))}
    records = []
    for leg in ledger.LEGS:
        for side in ledger.SIDES:
            bad = leg == "B" and side == "candidate"
            blocked = bad and state == "blocked"
            event = dict(run_id=run["run_id"], case_id=name, attempt=1, leg=leg, step="read",
                         side=side, state="blocked" if blocked else "observed")
            data = dict(transport=True, fixture_ok=True, status=200, body={"ok": not (bad and state == "difference")},
                        effects=[], headers={"Content-Type": "application/json"})
            if blocked:
                data = {"reason": "canary-private", "detail": {"raw": "canary@example.org"}}
            records.append((event, data))
    (home / "rules").write_bytes(ledger.encode(rules))
    receipt = ledger.seal(home / "ledger", run, frozen, profile, records)
    raw = test_direct_b_objects.fixture()
    other = test_direct_c_objects.ObjectEvidence()
    other.setUp()
    raw["runs"].update(other.archive["runs"])
    (home / "swap").write_bytes(ledger.encode(raw))
    return dict(scope=root, ledger=home / "ledger", receipt=receipt, rules=home / "rules",
                lock=scoring.digest([run, rules]), swap=home / "swap", swap_receipt=ledger.digest(ledger.encode(raw)),
                source=run["gitcrab_sha"], binary=run["binary_sha256"], **test_reproduce.series(run, home, 10, count=400))


class InventoryEvidence(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home / "report"
        self.root = self.out / "inventory"

    def prepare(self, state="match", **options):
        expected = 2 if options.get("shared") or options.get("pending") else 1
        self.enterContext(patch.object(inventory, "EXPECTED", {"rest": (expected, 0, "T02")}))
        self.args = freeze(self.home, state, **options)

    def cli(self, expected, mode="write"):
        flags = [mode, "--inventory", "--out", str(self.out)]
        for key, value in self.args.items():
            flags.extend(["--" + key.replace("_", "-"), str(value)])
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            status = joined_report.main(flags)
        self.assertEqual(status, expected, stream.getvalue())
        result = json.loads(stream.getvalue())
        self.assertEqual(result["verified"], status != 2)
        self.assertFalse(result["release"])

    def rows(self, name):
        return list(csv.DictReader(io.StringIO((self.root / name).read_text())))

    def summary(self):
        info = ledger.decode((self.out / "summary.json").read_bytes())
        evidence = ledger.decode((self.root / "coverage.json").read_bytes())
        self.assertEqual(info["inventory"], evidence)
        self.assertEqual(evidence["receipt"], self.args["receipt"])
        self.assertEqual(evidence["profile_sha256"], info["http"]["profile_sha256"])
        self.assertFalse(evidence["release"])
        return info

    def test_six_leg_profile_requires_its_own_transaction_probes(self):
        self.prepare()
        self.cli(1)
        self.cli(1, "verify")
        totals = self.summary()["inventory"]["totals"]
        self.assertEqual((totals["inventory"], totals["applicable"], totals["untested"]), (3, 1, 1))
        self.assertEqual(len(self.rows("nonvoting.csv")), 2)
        self.assertIn("probes", (self.out / "http/differences.csv").read_text())
        self.assertEqual(self.rows("exclusions.csv"), [])
        self.assertEqual(len(self.rows("outcomes.csv")), 1)
        self.assertIn("inventory/coverage.csv", (self.out / "compat_report.md").read_text())

    def test_blocked_leg_keeps_the_affected_id_unresolved(self):
        self.prepare("blocked")
        self.cli(1)
        self.assertEqual(self.summary()["inventory"]["totals"]["untested"], 1)
        missing = self.rows("untested.csv")
        self.assertEqual(missing[0]["reason"], "unresolved_outcome")
        self.assertEqual(missing[0]["id"], publication.alias(["rest", test_scope_table.PRIVATE]))
        for path in self.root.iterdir():
            for value in ("private-case", "PRIVATE", "private-outcome", "canary"):
                self.assertNotIn(value, path.read_text())

    def test_difference_is_resolved_and_not_a_pass(self):
        self.prepare("difference")
        self.cli(1)
        info = self.summary()
        self.assertEqual(info["inventory"]["totals"]["difference"], 1)
        self.assertEqual(info["http"]["full"]["D"], 1)
        self.assertEqual(self.rows("untested.csv"), [])

    def test_two_ids_sharing_an_outcome_leave_exactly_one_vote(self):
        self.prepare("difference", shared=True)
        self.cli(1)
        info = self.summary()
        self.assertEqual(info["inventory"]["totals"]["difference"], 2)
        self.assertEqual(info["http"]["full"]["D"], 1)
        self.assertEqual(len({r["key"] for r in self.rows("outcomes.csv")}), 1)

    def test_provisional_ids_are_not_lost(self):
        self.prepare("difference", pending=True)
        self.cli(1)
        info = self.summary()
        self.assertEqual(info["http"]["full"]["coverage"]["percent"], "withheld")
        self.assertEqual(info["inventory"]["totals"]["untested"], 2)
        self.assertEqual({r["reason"] for r in self.rows("untested.csv")}, {"needs_disposition", "no_mapping"})

    def test_incomplete_role_matrix_gets_no_id_credit(self):
        self.prepare(hole=True)
        self.cli(1)
        self.assertEqual(self.summary()["inventory"]["totals"]["match"], 0)
        self.assertEqual(self.rows("untested.csv")[0]["reason"], "no_mapping")

    def test_domain_and_kind_counts_agree_after_measuring(self):
        self.prepare("difference", pending=True)
        self.cli(1)
        totals = self.summary()["inventory"]["totals"]
        for file in ("inventory.csv", "coverage.csv"):
            with self.subTest(file=file):
                for key in ("applicable", "match", "difference", "reviewed", "mapped", "untested"):
                    self.assertEqual(sum(int(row[key]) for row in self.rows(file)), totals[key])
        self.assertEqual(totals["untested"], len(self.rows("untested.csv")))

    def test_missing_ledger_entry_cannot_be_filled_from_a_saved_report(self):
        self.prepare()
        self.cli(1)
        profile = self.args["ledger"] / "profile.json"
        profile.write_bytes(profile.read_bytes() + b" ")
        self.cli(2, "verify")

    def test_report_verifier_rejects_replaced_inventory_file(self):
        self.prepare()
        self.cli(1)
        (self.root / "outcomes.csv").write_bytes(b"")
        self.cli(2, "verify")

    def test_missing_source_family_cannot_pass_even_if_ledger_matches(self):
        self.prepare()
        with patch.object(inventory, "EXPECTED", {"rest": (2, 0, "T02")}):
            self.cli(2)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
