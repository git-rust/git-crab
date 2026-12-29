"""Controls for the offline R00 key audit. No application services are started."""
import argparse
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import case_links
import coverage_audit as audit
import inventory
import ledger
import scoring
import selector_inventory
from test_selector_inventory import repository_report


def contract(kind="rest"):
    return dict(kind=kind, id="GET /projects", domain="W02", suite="T02",
                disposition="required", routing_hint="reviewed", scenario_ids=[],
                roles=[], clients=[], data_states=[], required_legs=list(ledger.LEGS),
                exclusion=None, fixture=None)


class CoverageAudit(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = "a" * 40
        self.binary = "b" * 64
        self.summary = dict(reports=[dict(name="projects.json", module="projects", current=True,
                                         source_sha_declared=self.source, binary_sha256=self.binary)])
        self.step = dict(name="projects.json", selector="list", step="http", kind="rest",
                         id="GET /projects", current=True, registered=True,
                         state="called", http_status=200)
        self.key = inventory.key(self.step)
        self.clients = {"projects.json": "direct-http"}

    def index(self, *steps):
        return audit.selectors(self.summary, self.clients,
                               b"".join(ledger.encode(s) for s in steps), self.source, self.binary)

    def test_exact_key_reports_a_call_without_claiming_transfer_read_or_write(self):
        index = self.index(self.step)
        self.assertNotIn("projects", index["empty_modules"])
        item = audit.assess(contract(), index, self.root)
        self.assertEqual(item["local_http"], [dict(case="list", step="http", report="projects.json",
                                                   line=1, client="direct-http")])
        self.assertIn("local_only", item["blockers"])
        self.assertIn("missing_restored_read", item["blockers"])
        self.assertIn("missing_new_write", item["blockers"])
        self.assertIn("no_bound_case", item["blockers"])

    def test_t02_difference_is_a_local_blocker_and_never_uses_an_old_binary(self):
        report = repository_report()
        report.update(outcome="difference", unchanged=False)
        report["reloaded"][0]["differences"] = ["/headers/link"]
        self.assertEqual(audit.adapter("rest", report), "t02-http")
        (self.root / "rest.json").write_bytes(ledger.encode(report))
        routes = dict.fromkeys(report["routes"], "W03")
        summary, _, observations = selector_inventory.collect(routes, self.root, "1" * 40, "2" * 64)
        clients = {"rest.json": "t02-http"}
        raw = b"".join(ledger.encode(row) for row in observations)
        index = audit.selectors(summary, clients, raw, "1" * 40, "2" * 64)
        self.assertEqual(index["current_steps"], {"rest": 110})
        self.assertFalse(case_links.collect(summary, raw, self.root, "1" * 40, "2" * 64,
                                            include_direct=True, include_runner=True, include_legacy=True))
        row = contract() | {"id": report["routes"][0], "domain": "W03"}
        item = audit.assess(row, index, self.root)
        self.assertIn("local_difference", item["blockers"])
        self.assertIn("missing_restored_read", item["blockers"])
        self.assertIn("no_bound_case", item["blockers"])
        self.assertEqual(sum(s["local_difference"] for s in item["local_http"]), 1)
        stale = audit.selectors(summary, clients, raw, "1" * 40, "c" * 64)
        self.assertEqual(stale["live"], {})
        self.assertIn("rest", stale["empty_modules"])
        self.assertNotIn("local_difference", audit.assess(row, stale, self.root)["blockers"])

    def test_t02_dropped_restart_or_substituted_transport_fails(self):
        report = repository_report()
        report["reloaded"].pop()
        with self.assertRaises(ValueError):
            audit.adapter("rest", report)
        report = repository_report()
        report["initial"][0]["mock"] = True
        with self.assertRaises(ValueError):
            audit.adapter("rest", report)

    def test_different_methods_and_kinds_do_not_alias(self):
        for row in (contract("qa"), contract() | {"id": "POST /projects"}):
            item = audit.assess(row, self.index(self.step), self.root)
            self.assertNotIn("local_http", item)
            self.assertIn("missing_executable_selector", item["blockers"])

    def test_historical_evidence_cannot_fill_current_shard(self):
        for field in ("binary_sha256", "source_sha_declared", "current"):
            report = self.summary["reports"][0]
            with patch.dict(report, {field: False if field == "current" else "0" * len(report[field])}):
                index = self.index(self.step)
            self.assertEqual(index["historical"][self.key], 1)
            self.assertNotIn(self.key, index["live"])
            self.assertIn("projects", index["empty_modules"])

    def test_blocked_only_is_empty_even_with_numeric_status(self):
        index = self.index(self.step | {"state": "blocked"})
        self.assertEqual(set(index["empty_modules"]), set(selector_inventory.MODULES))
        self.assertEqual(index["incomplete"][self.key], 1)
        self.assertNotIn(self.key, index["live"])

    def test_untyped_non_response_and_unregistered_steps_rejected(self):
        for updates in (dict(registered=False), dict(http_status=True), dict(http_status=None),
                        dict(kind="graphql_operations")):
            with self.assertRaises(ValueError):
                self.index(self.step | updates)

    def test_duplicate_step_cannot_inflate_current_calls(self):
        with self.assertRaises(ValueError):
            self.index(self.step, self.step)

    def test_disguised_control_and_step_fallback_rejected(self):
        for data in (dict(mode="gitcrab_distribution_control"), dict(standin=True),
                     dict(steps=[{"selector": "list", "fallback": True}]),
                     dict(records=[{"status": 200, "mode": "control"}])):
            with self.assertRaises(ValueError):
                audit.adapter("projects", data)
        with self.assertRaises(ValueError):
            audit.adapter("oci", {"mode": "single_engine"})

    def test_runner_protocol_is_only_http(self):
        data = dict(executor="none", runner="protocol-only")
        self.assertEqual(audit.adapter("runner", data), "direct-http")
        with self.assertRaises(ValueError):
            audit.adapter("runner", data | {"runner": "native"})

    def test_typed_client_requires_nonempty_profile_and_exact_driver(self):
        data = dict(mode="single_engine", profile=[
            dict(case_id="list", role="guest", data_state="fresh", domain="W09",
                 client="rest-v4", config="local", driver="contract", legs=list(ledger.LEGS),
                 steps=[dict(id="read", kind="read")])
        ])
        self.assertEqual(audit.adapter("releases", data), "rest-v4")
        for update in (dict(driver="qa"), dict(client="fake"), dict(domain="W10"),
                       dict(legs=["A"]), dict(steps=[])):
            with self.assertRaises(ValueError):
                audit.adapter("releases", data | {"profile": [data["profile"][0] | update]})
        with self.assertRaises(ValueError):
            audit.adapter("releases", data | {"profile": []})

    def test_graphql_document_is_neither_wire_nor_apollo(self):
        for client in (True, False):
            row = contract("graphql_operations") | {"document_mentions_client": client}
            item = audit.assess(row, self.index(), self.root)
            self.assertIn("missing_wire_document", item["blockers"])
            if client:
                self.assertIn("missing_apollo_evidence", item["blockers"])
            else:
                self.assertNotIn("missing_apollo_evidence", item["blockers"])
        item = audit.assess(contract("graphql_roots"), self.index(), self.root)
        self.assertIn("missing_wire_document", item["blockers"])

    def reviewed(self):
        return inventory.review(contract("ce_method"), dict(
            exclusion=dict(review="#42", evidence="lib/api/api.rb#L2", reason="EE-only"),
        ), {"lib/api/api.rb": "c" * 40})

    def test_review_pins_line_and_does_not_export_source(self):
        with patch.object(audit.subprocess, "check_output", return_value=b"\nfeature condition\n") as show:
            item = audit.assess(self.reviewed(), self.index(), self.root)
        self.assertEqual(show.call_args.args[0][-1], ledger.CE + ":lib/api/api.rb")
        self.assertEqual(item["blockers"], [])
        self.assertEqual(item["proof"]["line_sha256"], ledger.digest(b"feature condition"))
        self.assertNotIn(b"feature condition", ledger.encode(item))

    def test_missing_blank_and_unreviewed_lines_rejected(self):
        for source in (b"short\n", b"\n  \n"):
            with patch.object(audit.subprocess, "check_output", return_value=source):
                with self.assertRaises(ValueError):
                    audit.assess(self.reviewed(), self.index(), self.root)
        row = self.reviewed()
        row["exclusion"]["review"] = "pending"
        with self.assertRaises(ValueError):
            audit.assess(row, self.index(), self.root)

    def test_mapped_exclusion_is_a_conflict(self):
        with self.assertRaises(ValueError):
            audit.assess(self.reviewed() | {"kind": "rest"}, self.index(self.step), self.root)

    def test_pinned_input_cannot_be_substituted(self):
        raw = ledger.encode({"ok": True})
        (self.root / "summary.json").write_bytes(raw)
        digest = ledger.digest(raw)
        self.assertEqual(audit.pinned(self.root, "summary.json", digest), {"ok": True})
        (self.root / "summary.json").write_bytes(b"{}")
        with self.assertRaises(ValueError):
            audit.pinned(self.root, "summary.json", digest)

    def test_snapshot_rejects_moved_or_modified_inputs(self):
        root = self.root / "in"
        root.mkdir()
        (root / "r.json").write_bytes(b"{}")
        for name in ("../in/r.json", "r.json"):
            with self.assertRaises(ValueError):
                audit.copy_input(root, self.root, dict(name=name, sha256="0" * 64))

    def test_rehashed_omission_disagrees_with_regenerated_scope(self):
        lock = dict(gitcrab_sha=self.source, counts={"rest": 1})
        raw = ledger.encode(lock)
        (self.root / "scope.lock.json").write_bytes(raw)
        args = argparse.Namespace(scope=self.root, scope_receipt=ledger.digest(raw),
                                  ce_source=self.root, e8=self.root, reviews=None)
        with patch.object(inventory, "compile_scope", return_value=lock | {"counts": {"rest": 2}}):
            with self.assertRaises(ValueError):
                audit.rebuild(args, self.root / "recreated")

    def test_e8_assignment_is_distinct_from_local_selector(self):
        rows = [contract() | {"e8_assignment": {"scenario": "list"}},
                contract() | {"id": "GET /groups"}]
        lock = dict(plan_sha256=scoring.inventory_digest(rows), counts={"rest": 2},
                    assigned_e8={"rest": 1})
        stream = io.BytesIO()
        with patch.object(inventory, "EXPECTED", {"rest": (2, 1, "T02")}):
            result = audit.audit(rows, lock, self.index(self.step), self.root, stream)
            self.assertEqual(result["e8"]["rest"], dict(assigned=1, unassigned=1, assigned_local_http=1))
            self.assertEqual(result["by_kind"]["rest"], {"blocked": 2})
            self.assertEqual(result["coverage_sha256"], ledger.digest(stream.getvalue()))
            for bad in (rows[:1], rows[::-1], [rows[0], rows[0]]):
                with self.assertRaises(ValueError):
                    audit.audit(bad, lock, self.index(), self.root, io.BytesIO())

    def test_unattached_selector_rejected(self):
        rows = [contract() | {"id": "GET /groups"}]
        lock = dict(plan_sha256=scoring.inventory_digest(rows), counts={"rest": 1}, assigned_e8={})
        with patch.object(inventory, "EXPECTED", {"rest": (1, 0, "T02")}):
            with self.assertRaises(ValueError):
                audit.audit(rows, lock, self.index(self.step), self.root, io.BytesIO())


if __name__ == "__main__":
    unittest.main()
