"""Viewer expectations, request completeness and proposed F01 bindings."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_viewer as viewer
import ledger


class Viewer(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(source_sha="b"*40, binary_sha256="c"*64, inventory_receipt="d"*64,
                                    scope_receipt="e"*64)
        self.report = dict(plan_sha256="a"*64, local=dict(schema_sha256="f"*64), operations={})
        self.keys = {}
        for name in viewer.OPERATIONS:
            query = f"query {name} {{ currentUser {{ id }} }}"
            self.report["operations"][name] = dict(projected=query, projected_sha256=ledger.digest(query.encode()),
                kind="query", selection="server", variables=[], source_validation="valid",
                domain="W01", source=name+".graphql", line=1, blob="1"*40, roots=["Query.currentUser"])
            family = viewer.review.OPS
            self.keys[family, name] = dict(id=name, kind=family, suite="T03", domain="W01",
                ce_blob="1"*40, ce_source=name+".graphql#L1", disposition="required", exclusion=None,
                fixture=None, required_legs=list(ledger.LEGS), roles=[], clients=[], scenario_ids=[], data_states=[])
        self.docs = viewer.documents(self.report)
        self.rows = []
        for phase in viewer.PHASES:
            for name, role in viewer.schedule(phase):
                value = viewer.response(name, role, phase, 8)
                if value is not None:
                    value["id"] = "gid://gitlab/User/4"
                seen = self.observe(value)
                self.rows.append(viewer.record(self.docs[name], role, phase, seen))

    def observe(self, value):
        return viewer.reads.observe("currentUser", 200, "application/json", dict(data=dict(currentUser=value)), 4)

    def result(self):
        return viewer.summarize(self.report, self.args, self.docs, 8, self.rows)

    def lookup(self, name, role="owner", phase="restart"):
        return next(r for r in self.rows if (r["operation_id"], r["role"], r["phase"]) == (name, role, phase))

    def test_count_calls_without_awarding_parity(self):
        value = self.result()
        self.assertEqual(value["requests_executed"], dict(ce=0, forge=38))
        self.assertEqual(value["differences"], [])
        self.assertEqual(value["outcome"], "local_match")
        self.assertEqual(value["behavioral_passes"], 0)
        self.assertIs(value["paired"], False)
        self.assertEqual(value["blocked_legs"], list(ledger.LEGS))

    def test_status_rest_fields_have_graphql_enum_and_unbounded_lifetime(self):
        self.assertEqual(viewer.BUSY["availability"], "busy")
        for phase in ("edited", "restart"):
            self.assertEqual(viewer.response("UserStatus", "owner", phase, 8),
                             dict(id="owner", status=dict(message="Review in progress", emoji="tada",
                                                         availability="BUSY", clearStatusAt=None)))
            self.assertIsNone(viewer.response("UserStatus", "anonymous", phase, 8))
        self.assertIsNone(viewer.response("UserStatus", "owner", "fresh", 8)["status"])

    def test_success_status_cannot_mask_the_wrong_actor_or_namespace(self):
        self.lookup("UserStatus")["observation"] = self.observe(dict(id="gid://gitlab/User/5", status=None))
        self.lookup("currentUserNamespace")["observation"] = self.observe(dict(id="gid://gitlab/User/4",
            namespace=dict(id="gid://gitlab/Namespaces::UserNamespace/4", fullName="tester", fullPath="tester")))
        self.lookup("UserStatus", "anonymous")["observation"] = self.observe(dict(id="gid://gitlab/User/4"))
        result = self.result()
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual([(d["name"], d["role"]) for d in result["differences"]],
                         [("UserStatus", "owner"), ("UserStatus", "anonymous"), ("currentUserNamespace", "owner")])

    def test_lost_status_after_restart_only(self):
        self.lookup("UserStatus")["observation"] = self.lookup("UserStatus", phase="fresh")["observation"]
        self.assertEqual(self.result()["differences"], [dict(name="UserStatus", role="owner", phase="restart")])

    def test_partial_reply_keeps_failed_role_without_error_text(self):
        seen = viewer.reads.observe("currentUser", 200, "application/json",
            dict(data=dict(currentUser=None), errors=[dict(message="private detail", path=["currentUser", "hidden"])]), 4)
        self.lookup("getSavedReplies", "anonymous")["observation"] = seen
        result = self.result()
        self.assertEqual(result["differences"], [dict(name="getSavedReplies", role="anonymous", phase="restart")])
        self.assertEqual(seen["errors"], [dict(kind="other", path=["currentUser", "*"])])
        self.assertNotIn(b"private detail", ledger.encode(result))

    def test_wrong_media_or_redirect_or_missing_key(self):
        for http, media, body in [(200, "text/plain", dict(data=dict(currentUser=None))),
                                  (302, "application/json", {}), (200, "application/json", dict(data={}))]:
            self.rows[1]["observation"] = viewer.reads.observe("currentUser", http, media, body, 4)
            self.assertEqual(len(self.result()["differences"]), 1)

    def test_missing_duplicate_reordered_and_extra_calls(self):
        original = self.rows
        for rows in (original[1:], original[:-1], original + original[:1], original[::-1], [original[1]]+original[1:]):
            self.rows = rows
            with self.assertRaises(ValueError):
                self.result()

    def test_wrong_field_error_data_type_or_injected_credit(self):
        row = self.rows[0]
        for override in (dict(http=True), dict(errors=[dict(kind="other", path=["raw"])]),
                         dict(data="absent"), dict(value_sha256=None), dict(paired=True)):
            self.rows[0] = dict(row, observation=row["observation"] | override)
            with self.assertRaises(ValueError):
                self.result()

    def test_changed_or_local_document_refused(self):
        source = self.report["operations"]
        for override in (dict(selection="mixed"), dict(variables=["a"]), dict(source_validation="invalid"),
                         dict(projected_sha256="a"*64), dict(kind="mutation"), dict(roots=["Query.currentUser", "b"])):
            report = deepcopy(self.report)
            report["operations"]["UserStatus"] = source["UserStatus"] | override
            with self.assertRaises(ValueError):
                viewer.documents(report)

    def test_propose_operations_only_and_a_single_owner_write(self):
        patches, cases = viewer.propose(self.report, self.keys)
        self.assertEqual(len(patches), 9)
        self.assertEqual({p["kind"] for p in patches}, {"graphql_operations"})
        self.assertEqual(len(cases), 18)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 234)
        self.assertEqual([c["case_id"] for c in cases if any(step["kind"] == "write" for step in c["steps"])],
                         ["t03.viewer.UserStatus.owner"])

    def test_wrong_owner_changed_anchor_or_previous_mapping_refused(self):
        for override in (dict(ce_source="other#L1"), dict(ce_blob="2"*40), dict(domain="W02"), dict(roles=["owner"])):
            rows = deepcopy(self.keys)
            rows[viewer.review.OPS, "UserStatus"].update(override)
            with self.assertRaises(ValueError):
                viewer.propose(self.report, rows)

    def test_rest_setup_and_restart_both_require_persisted_value(self):
        wrong = dict(viewer.BUSY, message="other", clear_status_at=None)
        with (patch.object(viewer.reads.client, "resource_exchange", return_value=(200, {}, ledger.encode(viewer.BUSY))),
              patch.object(viewer.reads.lab, "api", return_value=wrong)):
            for edit in (False, True):
                with self.assertRaises(ValueError):
                    viewer.status(None, None, edit)
