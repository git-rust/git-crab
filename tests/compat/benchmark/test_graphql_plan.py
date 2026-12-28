"""Offline controls for the T03 queue. Requests and resolutions stay distinct."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_inventory as gi
import graphql_plan as plan
import ledger

BINARY = "b" * 64
COMMON = dict(domain="W01", blob="b" * 40, line=7, source="fixture.graphql",
              required_legs=list(ledger.LEGS), scenario_ids=[])


def operation(key, selection="server", valid="valid", kind="query"):
    row = dict(COMMON, kind=kind, selection=selection, variables=[], source_validation=valid,
               candidate_validation=valid, roots=[key] if key else [], source_sha256="1"*64)
    if key:
        row.update(projected_sha256="2"*64, page_info=False)
    return row


def root(names, kind="OBJECT", **arguments):
    return dict(COMMON, ce=dict(kind=kind, type="User", arguments=arguments),
                selected_by=names, status="match", forge=dict(kind=kind), differences=[], regressions=[])


def sample():
    roots = {
        "Query.currentUser": root(["currentUser", "getUser"]),
        "Query.page": root(["getStates"]),
        "Mutation.tagCreate": root([], input=dict(type="TagCreateInput!", default=None)),
        "Subscription.tick": root(["invalid"], "SCALAR"),
    }
    roots["Mutation.tagCreate"].update(regressions=[825], status="missing", forge=None)
    del roots["Mutation.tagCreate"]["differences"]
    operations = dict(currentUser=operation("Query.currentUser"), getUser=operation("Query.currentUser"),
                      getPageInfo=operation(None, "local_only", "not_applicable"),
                      getStates=dict(operation("Query.page", "mixed"), page_info=True),
                      external=operation(None, "unresolved_ee_import", "not_applicable"),
                      invalid=operation("Subscription.tick", valid="invalid", kind="subscription"))
    user = {k: "hidden" for k in gi.USER_FIELDS}
    user["id"] = "gid://gitlab/User/7"
    calls = [gi.observe(200, {"data": {"currentUser": user}}, "owner", "hidden"),
             gi.observe(200, {"data": {"currentUser": None}}, "anonymous", "hidden")]
    local = dict(binary_sha256=BINARY, client="local.graphql", data_state="fresh_owner", name="currentUser",
                 phase="A", query_sha256="2"*64, results=calls, schema_sha256="5"*64)
    return dict(operations=operations, roots=roots, local=local, browser=None, requests_executed=dict(ce=0, forge=2),
                inputs={"TagCreateInput": dict(kind="INPUT_OBJECT", members=[])}, behavioral_passes=0,
                scope_sha256="f"*64, ce_sha=ledger.CE, plan_sha256="d"*64, version=1,
                root_status=dict(match=3, missing=1), candidate_validation=dict(valid=3, not_applicable=2, invalid=1),
                selection=dict(server=3, mixed=1, local_only=1, unresolved_ee_import=1),
                source_validation=dict(valid=3, not_applicable=2, invalid=1), candidate_inputs={})


def named(name, kind="SCALAR"):
    return dict(kind=kind, name=name, ofType=None)


def wrapper(kind, inner):
    return dict(kind=kind, name=None, ofType=inner)


def member(name, ref, default=None):
    return dict(name=name, type=wrapper("NON_NULL", ref), defaultValue=default)


class Queue(unittest.TestCase):
    def setUp(self):
        self.data = sample()

    def schedule(self):
        return plan.schedule(self.data, plan.observations(self.data, BINARY))

    def test_two_roles_one_document_one_referenced_root_without_credit(self):
        queue = self.schedule()
        self.assertEqual(queue["counts"]["operations_without_requests"], 5)
        self.assertEqual(queue["counts"]["roots_without_requests"], 3)
        self.assertEqual(queue["counts"]["roots_without_selection"], 1)
        self.assertEqual(queue["counts"]["generated_documents"], 3)
        self.assertEqual(queue["pending"]["graphql_roots"][0], "Mutation.tagCreate")
        self.assertNotIn("currentUser", queue["pending"]["graphql_operations"])
        self.assertIn("getUser", queue["pending"]["graphql_operations"])
        self.assertEqual(queue["requests_executed"], {"ce": 0, "forge": 2})
        self.assertFalse(queue["paired"])
        self.assertEqual(queue["behavioral_passes"], 0)
        self.assertEqual(queue["roots"]["Query.currentUser"]["document"], "currentUser")
        attempts = queue["operations"]["currentUser"]["attempts"]
        self.assertEqual([row["role"] for row in attempts], ["owner", "anonymous"])
        self.assertEqual(queue["operations"]["getUser"]["attempts"], [])
        self.assertEqual(queue["operations"]["currentUser"]["required_legs"], list(ledger.LEGS))

    def test_schema_or_source_validation_never_becomes_a_request(self):
        self.data.update(local=None, requests_executed=dict(ce=0, forge=0))
        schedule = plan.schedule(self.data, plan.observations(self.data, None))
        self.assertEqual(schedule["counts"]["roots_without_requests"], 4)
        self.assertEqual(schedule["counts"]["operations_without_requests"], 6)
        self.assertEqual(schedule["behavioral_passes"], 0)

    def test_apollo_and_unresolved_imports_do_not_enter_the_server_queue(self):
        operations = self.schedule()["operations"]
        self.assertEqual(operations["getPageInfo"]["route"], "apollo_local")
        self.assertEqual(operations["getStates"]["route"], "apollo_network")
        self.assertIn("cursor_followup", operations["getStates"]["needs"])
        self.assertEqual(operations["external"]["route"], "review_import")
        self.assertEqual(operations["invalid"]["route"], "review_validation")
        self.assertNotIn("document_sha256", operations["getPageInfo"])

    def test_generated_document_only_when_no_ordinary_valid_server_operation(self):
        queue = self.schedule()
        self.assertEqual(set(queue["documents"]), {"Mutation.tagCreate", "Subscription.tick", "Query.page"})
        mutation = queue["documents"]["Mutation.tagCreate"]
        self.assertIn("mutation T03_Mutation_tagCreate($input: TagCreateInput!)", mutation["query"])
        self.assertIn("tagCreate(input: $input) { __typename }", mutation["query"])
        self.assertNotIn("__typename", queue["documents"]["Subscription.tick"]["query"])
        self.assertIn("event", queue["roots"]["Subscription.tick"]["needs"])
        self.assertIn("fresh_read", queue["roots"]["Mutation.tagCreate"]["needs"])
        self.assertEqual(queue["roots"]["Mutation.tagCreate"]["regressions"], [825])
        self.assertEqual(queue["roots"]["Mutation.tagCreate"]["schema"], "missing")

    def test_optional_defaulted_and_nested_input_requirements(self):
        t = named("Child", "INPUT_OBJECT")
        inputs = {
            "Payload": dict(kind="INPUT_OBJECT", members=[
                member("children", wrapper("LIST", wrapper("NON_NULL", t))),
                member("optional", named("Int"), "0"),
                dict(name="omit", type=t, defaultValue=None),
            ]),
            "Child": dict(kind="INPUT_OBJECT", members=[
                member("project", named("ProjectID")), member("state", named("Choice", "ENUM"))]),
            "Choice": dict(kind="ENUM", members=[dict(name="OPEN")]),
        }
        variables = [dict(name="input", type="Payload!", default=None),
                     dict(name="ids", type="[ID!]!", default="[]")]
        required = plan.requirements(variables, inputs)
        self.assertEqual(required, {"input": "Payload!", "input.children": "[Child!]!",
                                    "input.children[].project": "ProjectID!", "input.children[].state": "Choice!"})
        self.data["inputs"] = inputs
        self.data["operations"]["getUser"]["variables"] = variables
        self.assertEqual(self.schedule()["operations"]["getUser"]["required_inputs"], required)

    def test_required_input_cycles_fail_closed(self):
        node = dict(kind="INPUT_OBJECT", members=[member("node", named("Node", "INPUT_OBJECT"))])
        with self.assertRaises(ValueError):
            plan.requirements([dict(name="x", type="Node!", default=None)], {"Node": node})

    def test_defaulted_arguments_are_omitted_from_synthetic_probe(self):
        row = root([], "SCALAR", sort=dict(type="Sort!", default="ASC"), first=dict(type="Int", default=None))
        self.assertEqual(plan.probe("Query.size", row["ce"])["query"], "query T03_Query_size { size }")

    def test_wrong_role_digest_count_or_binary_cannot_hide_a_fallback(self):
        local = self.data["local"]
        for field, value in dict(name="getUser", query_sha256="f"*64, phase="B", data_state="unknown",
                                 binary_sha256="e"*64, results=local["results"][:1],
                                 client="browser").items():
            with patch.dict(local, {field: value}), self.assertRaises(ValueError):
                self.schedule()
        with patch.dict(local["results"][-1], role="owner"), self.assertRaises(ValueError):
            self.schedule()
        for change in (dict(requests_executed=dict(ce=2, forge=2)), dict(behavioral_passes=True),
                       dict(browser={"page_queries": 2})):
            with patch.dict(self.data, change), self.assertRaises(ValueError):
                self.schedule()

    def test_failed_response_keeps_its_error_path_and_all_legs(self):
        local = self.data["local"]
        response = dict(data={"currentUser": None}, errors=[dict(path=["currentUser", "id"], message="secret")])
        local["results"][0] = gi.observe(200, response, "owner", "hidden")
        queue = self.schedule()
        row = queue["operations"]["currentUser"]["attempts"][0]
        self.assertEqual(row["status"], "unexpected")
        self.assertEqual(row["error_paths"], [["currentUser", "id"]])
        self.assertEqual(queue["counts"]["failed_requests"], 1)
        self.assertNotIn(b"secret", ledger.encode(queue))
        self.assertEqual(queue["behavioral_passes"], 0)

    def test_successful_rebuild_preserves_the_failure_exit(self):
        for failures, code in ((0, 0), (1, 1), (2, 1)):
            with (patch.object(plan.argparse.ArgumentParser, "parse_args"), patch.dict(plan.os.environ),
                  patch.object(plan, "run", return_value=dict(failed_requests=failures)),
                  patch("builtins.print")):
                self.assertEqual(plan.main(), code)

    def test_bad_owner_shape_or_missing_anonymous_value_is_not_success(self):
        owner, anonymous = self.data["local"]["results"]
        for row, update in ((owner, dict(shape={})), (anonymous, dict(present=False)),
                            (anonymous, dict(shape={})), (owner, dict(error_paths=[None]))):
            with patch.dict(row, **update), self.assertRaises(ValueError):
                self.schedule()

    def test_reordered_inputs_produce_the_same_plan(self):
        snapshot = ledger.encode(self.schedule())
        for key in ("operations", "roots"):
            self.data[key] = dict(reversed(self.data[key].items()))
        self.data["roots"]["Query.currentUser"]["selected_by"].reverse()
        self.assertEqual(ledger.encode(self.schedule()), snapshot)

    def test_missing_leg_and_ownership_drift_fail(self):
        with patch.dict(self.data["operations"]["getUser"], required_legs=["A"]), self.assertRaises(ValueError):
            self.schedule()
        with patch.dict(self.data["roots"]["Query.currentUser"], selected_by=["getUser"]), self.assertRaises(ValueError):
            self.schedule()

    def test_candidate_schema_totals_and_operation_status_must_agree(self):
        plan.check_candidate(self.data)
        for row, update in (
            (self.data["roots"]["Query.currentUser"], dict(status="missing")),
            (self.data["roots"]["Mutation.tagCreate"], dict(forge={})),
            (self.data["operations"]["getPageInfo"], dict(candidate_validation="valid")),
            (self.data["operations"]["getUser"], dict(candidate_validation="executed")),
            (self.data, dict(root_status=dict(match=4))),
            (self.data, dict(candidate_validation=dict(valid=6))),
        ):
            with patch.dict(row, **update), self.assertRaises(ValueError):
                plan.check_candidate(self.data)

    def test_browser_requires_every_role_and_keeps_a_failed_mutation(self):
        names = [entry["name"] for entry in gi.CONTROL["browser"]["observed_operations"]]
        mutation = "mergeRequestSetSubscription"
        rows = [dict(name=mutation, role=role, status="match")
                for role in ("reporter", "reporter", "reporter", "revoked")]
        rows += [dict(name=name, role=role, status="match") for name in names for role in ("owner", "revoked")]
        rows[0]["status"] = "different"
        self.data.update(local=None, browser=dict(rows=rows, differences=1),
                         requests_executed=dict(ce=len(rows), forge=len(rows)))
        calls = plan.observations(self.data, None)
        self.assertEqual(len(calls), len(names) + 1)
        self.assertEqual(calls[mutation][0]["status"], "different")
        for update in (dict(rows=rows[:-1]), dict(rows=rows[:2]), dict(differences=0)):
            with patch.dict(self.data["browser"], **update), self.assertRaises(ValueError):
                plan.observations(self.data, None)
        with patch.dict(rows[-1], role="owner"), self.assertRaises(ValueError):
            plan.observations(self.data, None)

    def test_client_only_id_cannot_be_chosen_for_a_server_probe(self):
        self.data["operations"]["getPageInfo"]["roots"] = ["Query.page"]
        self.data["roots"]["Query.page"]["selected_by"].append("getPageInfo")
        with self.assertRaises(ValueError):
            self.schedule()

    def test_rebuilt_source_and_receipts_before_writing(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            scope = root / "scope"
            scope.mkdir()
            lock = ledger.encode({"plan_sha256": self.data["plan_sha256"]})
            (scope / "scope.lock.json").write_bytes(lock)
            self.data["scope_sha256"] = ledger.digest(lock)
            args = SimpleNamespace(mode="write", out=root / "queue.json", inventory=root / "live.json",
                                   scope=scope, scope_receipt=ledger.digest(lock), binary_sha256=BINARY,
                                   ce_source=root / "ce", graphql_module=root / "graphql", pair=None)
            source = plan.source_view(self.data)
            with (patch.object(gi, "compile_report", return_value=deepcopy(source)) as build,
                  patch.object(plan, "validate_documents") as validate):
                def pin():
                    raw = ledger.encode(self.data)
                    args.inventory.write_bytes(raw)
                    args.inventory_receipt = ledger.digest(raw)

                pin()
                original = plan.run(args)
                self.assertFalse(build.call_args.args[0].local)
                validate.assert_called_once()
                args.mode = "verify"
                self.assertEqual(plan.run(args), original)
                args.out.write_bytes(b"{}")
                with self.assertRaises(ValueError):
                    plan.run(args)
                args.mode, args.out = "write", root / "changed"
                for field, value in (("inventory_receipt", "e"*64), ("scope_receipt", "f"*64)):
                    with patch.object(args, field, value), self.assertRaises(ValueError):
                        plan.run(args)
                for target, change in (
                    (self.data["operations"]["getStates"], dict(selection="server")),
                    (self.data["roots"]["Mutation.tagCreate"], dict(regressions=[])),
                    (self.data, dict(operations={"currentUser": {}, "getUser": {}})),
                ):
                    with patch.dict(target, **change), self.assertRaises(ValueError):
                        pin()
                        plan.run(args)
                self.assertFalse(args.out.exists())


if __name__ == "__main__":
    unittest.main()
