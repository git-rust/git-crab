"""Protect T03 branch diagnostics and keep synthetic inputs separate from HTTP evidence."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_plan as plan
import graphql_variables as variables
import ledger
import test_graphql_plan as fixtures


class Variables(unittest.TestCase):
    def setUp(self):
        report = self.report = fixtures.sample()
        report.update(local=None, requests_executed=dict(ce=0, forge=0))
        report["operations"]["getStates"]["variables"] = [dict(name="scope", type="DeployKeysScope", default=None)]
        for name, row in report["operations"].items():
            if row["source_validation"] == "valid":
                query = f"query {name} {{ currentUser }}"
                row.update(projected=query, projected_sha256=ledger.digest(query.encode()))
        report["operations"]["currentUser"]["variables"] = [dict(name="show", type="Boolean", default="false")]
        report["inputs"]["TagCreateInput"]["members"] = [fixtures.member("ref", fixtures.named("String"))]
        self.queue = plan.schedule(report, {})
        self.docs, self.blocked = variables.documents(report, self.queue)
        self.proofs = {}
        for name, doc in self.docs.items():
            self.proofs[name] = dict(variables=doc["declared"], initial=doc["roots"],
                                     enable={k: {} for k in doc["roots"]}, switches=[], rejected={}, opaque=[])
        self.proofs["getStates"].update(variables=[])
        self.proofs["currentUser"].update(initial=[], enable={"Query.currentUser": {"show": True}},
                                          switches=["show"], rejected={"scalar": 1})

    def result(self):
        return variables.summarize(self.report, self.queue, self.docs, self.blocked, self.proofs)

    def test_selected_branch_and_regression_keep_generated_document_identity(self):
        result = self.result()
        self.assertEqual(result["roots"]["Query.currentUser"]["overrides"], {"show": True})
        tag = result["roots"]["Mutation.tagCreate"]
        self.assertEqual(tag, dict(document="T03_Mutation_tagCreate", regressions=[825], overrides={}))
        probe = result["documents"][tag["document"]]
        self.assertEqual(probe["required_inputs"], {"input": "TagCreateInput!", "input.ref": "String!"})
        self.assertEqual(probe["route"], "generated")
        self.assertEqual(result["counts"]["queued_overrides"], 1)
        self.assertEqual(result["counts"]["empty_initial"], 1)
        self.assertEqual(result["counts"]["defaults"], 1)
        self.assertEqual(result["counts"]["rejected"], {"scalar": 1})

    def test_skipped_projections_and_opaque_inputs_never_gain_credit(self):
        self.proofs["getUser"]["opaque"] = ["UserID"]
        result = self.result()
        self.assertEqual(result["blocked"], dict(invalid="review_validation", external="review_import",
                                                 getPageInfo="apollo_local"))
        self.assertEqual(result["counts"]["custom_scalars"], 1)
        self.assertEqual(result["requests_executed"], {"ce": 0, "forge": 0})
        self.assertFalse(result["paired"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))

    def test_only_mixed_documents_can_drop_source_variables(self):
        wire = self.result()["documents"]["getStates"]
        self.assertEqual(wire["removed"], ["scope"])
        self.assertEqual(wire["variables"], [])
        self.docs["getStates"]["route"] = "server"
        with self.assertRaises(ValueError):
            self.result()

    def test_default_type_and_name_changes_and_duplicate_variables_block(self):
        entry = self.proofs["currentUser"]
        original = entry["variables"][0]
        for edit in (dict(name="other"), dict(type="Boolean!"), dict(default="true")):
            entry["variables"] = [original | edit]
            with self.assertRaises(ValueError):
                self.result()
        entry["variables"] = [original, original]
        with self.assertRaises(ValueError):
            self.result()

    def test_hidden_root_cannot_be_substituted_by_another_operation(self):
        self.proofs["currentUser"]["enable"] = {}
        result = self.result()
        self.assertIsNone(result["roots"]["Query.currentUser"]["overrides"])
        self.assertEqual(result["documents"]["currentUser"]["unreachable"], ["Query.currentUser"])
        self.assertEqual(result["counts"]["unreachable"], 1)
        self.queue["roots"]["Query.currentUser"]["document"] = "getStates"
        with self.assertRaises(ValueError):
            self.result()

    def test_branch_keys_values_and_control_counts_are_checked(self):
        for edit in (dict(initial=["Query.currentUser"]), dict(enable={"Query.other": {}}),
                     dict(enable={"Query.currentUser": {"show": 1}}), dict(switches=[]),
                     dict(rejected={"null": True}), dict(rejected={"opaque": 1})):
            with patch.dict(self.proofs["currentUser"], edit), self.assertRaises(ValueError):
                self.result()

    def test_missing_or_unexpected_proof_fails(self):
        with patch.dict(self.proofs, foreign={}), self.assertRaises(ValueError):
            self.result()
        self.proofs.pop("getStates")
        with self.assertRaises(ValueError):
            self.result()

    def test_source_digest_and_probe_name_are_pinned(self):
        with patch.dict(self.report["operations"]["getStates"], projected="altered"), self.assertRaises(ValueError):
            variables.documents(self.report, self.queue)
        self.queue["documents"]["Mutation.tagCreate"]["name"] = "getStates"
        with self.assertRaises(ValueError):
            variables.documents(self.report, self.queue)

    def test_verify_rejects_replaced_switch_even_with_same_totals(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            scope = root/"scope"
            scope.mkdir()
            lock = ledger.encode(dict(plan_sha256=self.report["plan_sha256"]))
            (scope/"scope.lock.json").write_bytes(lock)
            args = SimpleNamespace(mode="write", out=root/"plan.json", scope=scope, scope_receipt=ledger.digest(lock),
                                   ce_source=root/"ce", graphql_module=root/"graphql")
            self.report["scope_sha256"] = args.scope_receipt
            with (patch.object(variables.gi, "compile_report", return_value=self.report),
                  patch.object(variables, "inspect", return_value=deepcopy(self.proofs))):
                first = variables.run(args)
                args.mode = "verify"
                self.assertEqual(variables.run(args), first)
                result = ledger.decode(args.out.read_bytes())
                result["roots"]["Query.currentUser"]["overrides"]["show"] = False
                args.out.write_bytes(ledger.encode(result))
                with self.assertRaises(ValueError):
                    variables.run(args)


if __name__ == "__main__":
    unittest.main()
