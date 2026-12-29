"""Exercise the T03 callout sequence without a server or credentials."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_callouts as calls
import ledger

BINARY = "a" * 64
SOURCE = "c" * 40


def inventory():
    ops, roots = {}, {}
    for name, root in calls.OPERATIONS.items():
        kind, field = root.split(".")
        arguments = "($input: Example!)" if kind == "Mutation" else ""
        query = f"{kind.lower()} {name}{arguments} {{ {field} }}"
        ops[name] = dict(selection="server", kind=kind.lower(), roots=[root], source_validation="valid",
                         candidate_validation="valid", projected=query, projected_sha256=ledger.digest(query.encode()))
        roots[root] = dict(status="changed", differences=["nullability"])
    enum = dict(kind="ENUM", members=[dict(name=key.upper()) for key in (calls.INLINE, calls.PIPELINE)])
    return dict(operations=ops, roots=roots, inputs={"UserCalloutFeatureNameEnum": enum},
                candidate_inputs={"UserCalloutFeatureNameEnum": dict(kind="ENUM", members=enum["members"][:1])})


def baseline():
    return dict(source_sha=SOURCE, binary_sha256=BINARY, schema_sha256="b" * 64, scope_receipt="d" * 64,
                plan_sha256="e" * 64, inventory_receipt="f" * 64, requests_executed=dict(ce=0, forge=32),
                pending=dict(graphql_operations=[calls.DISMISS, calls.DELETE, calls.NOTICE, "untried"],
                             graphql_roots=["Mutation.userCalloutDelete", "Mutation.userCalloutCreate", "Query.todo"]),
                counts=dict(failed_requests=12))


def success(step):
    field = calls.OPERATIONS[step.name].split(".")[1]
    if step.role == "anonymous":
        return dict(data=None, errors=[dict(message=calls.reads.DENIED, path=[field])])
    if step.name == calls.READ:
        nodes = [] if not step.feature else [dict(featureName=step.feature.upper())]
        value = dict(id="gid://gitlab/User/7", callouts=dict(nodes=nodes))
    else:
        value = dict(errors=[])
        if step.name == calls.DISMISS:
            value["userCallout"] = dict(featureName=step.feature.upper(), dismissedAt="2026-03-01T04:05:06.000Z")
        if step.name == calls.DELETE:
            value["userCallout"] = dict(featureName=step.feature.upper()) if step.expect == "removed" else None
    return dict(data={field: value})


class Callouts(unittest.TestCase):
    def setUp(self):
        self.report, self.base = inventory(), baseline()
        self.docs = calls.documents(self.report)
        self.steps = list(calls.schedule())
        self.rows = [self.observe(step, success(step)) for step in self.steps]

    def observe(self, step, body, actor=7, status=200, media="application/json"):
        seen = calls.observe(step, status, media, body, actor)
        return calls.record(step, self.docs[step.name], seen)

    def report_rows(self):
        return calls.summarize(self.report, self.base, self.docs, self.rows)

    def change(self, label, update, **kwargs):
        index = next(i for i, step in enumerate(self.steps) if step.label == label)
        step = self.steps[index]
        body = success(step)
        update(body)
        self.rows[index] = self.observe(step, body, **kwargs)
        return self.report_rows()["differences"]

    def test_schedule_keeps_old_failures_and_six_blockers(self):
        result = self.report_rows()
        self.assertEqual(len(self.rows), 38)
        self.assertEqual(result["requests_executed"], {"ce": 0, "forge": 70})
        self.assertEqual(result["counts"]["failed_requests"], 12)
        self.assertEqual(result["counts"]["writes"], 12)
        self.assertEqual(result["counts"]["denials"], 3)
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["pending"], dict(graphql_roots=["Query.todo"], graphql_operations=["untried"]))
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))
        self.assertEqual(result["schema"]["missing_features"], [calls.PIPELINE])

    def test_variables_follow_both_ce_document_signatures(self):
        for step in self.steps:
            body = ledger.decode(calls.payload(step, self.docs[step.name]))
            self.assertEqual(body["operationName"], step.name)
            if step.name == calls.READ:
                self.assertEqual(body["variables"], {})
            elif step.name == calls.NOTICE:
                self.assertEqual(body["variables"], {"featureName": "pipeline_needs_hover_tip"})
            else:
                self.assertEqual(body["variables"], {"input": {"featureName": step.feature}})

    def test_mixed_document_different_root_and_schema_rejected(self):
        op = self.report["operations"][calls.DELETE]
        for update in (dict(selection="mixed"), dict(kind="query"), dict(roots=["Mutation.other"]),
                       dict(projected="wrong"), dict(source_validation="invalid")):
            with patch.dict(op, update), self.assertRaises(ValueError):
                calls.documents(self.report)
        self.report["inputs"]["UserCalloutFeatureNameEnum"]["members"].pop()
        with self.assertRaises(ValueError):
            calls.documents(self.report)

    def test_wrong_role_variables_order_or_missing_request_rejected(self):
        original = self.rows
        for rows in (original[:-1], original + original[-1:], original[::-1]):
            self.rows = rows
            with self.assertRaises(ValueError):
                self.report_rows()
        for change in (dict(role="peer"), dict(request_sha256="9"*64), dict(phase="C"), dict(data_state="stale")):
            self.rows = [dict(original[0], **change)] + original[1:]
            with self.assertRaises(ValueError):
                self.report_rows()

    def test_prior_attempts_cannot_be_subtracted_twice(self):
        self.base["pending"]["graphql_operations"].remove(calls.DISMISS)
        with self.assertRaises(ValueError):
            self.report_rows()

    def test_unknown_feature_and_empty_delete_require_present_null(self):
        for label in ("unknown", "again"):
            self.assertTrue(self.change(label, lambda b: b["data"]["userCalloutDelete"].pop("userCallout")))
            self.assertTrue(self.change(label, lambda b: b["data"]["userCalloutDelete"].update(errors=["private"])))
        self.assertNotIn(b"private", ledger.encode(self.rows))

    def test_timestamp_and_feature_are_checked_together(self):
        for update in (dict(dismissedAt="not-time"), dict(dismissedAt=True), dict(dismissedAt="2025-01-01"),
                       dict(featureName="WRONG"), dict(dismissedAt="2026-02-31T01:02:03Z")):
            self.assertTrue(self.change("create", lambda b: b["data"]["userCalloutCreate"]["userCallout"].update(update)))

    def test_anonymous_requires_denial_on_that_root_without_partial_data(self):
        for update in (dict(errors=[]), dict(data={"userCalloutCreate": None}),
                       dict(errors=[dict(message=calls.reads.DENIED, path=["wrong"])])):
            self.assertTrue(self.change("anon-create", lambda b: b.update(update)))

    def test_wrong_identity_missing_write_and_cross_account_leak(self):
        for label in ("create.owner", "delete.peer", "pipeline.owner"):
            self.assertTrue(self.change(label, lambda b: b["data"]["currentUser"]["callouts"].update(nodes=[])))
        self.assertTrue(self.change("initial.peer", lambda b: None, actor=8))
        self.assertNotIn(b"gid://", ledger.encode(self.rows))

    def test_failure_retained_after_successful_readback_and_error_redacted(self):
        bad = dict(data=None, errors=[dict(message="private", path=["userCalloutCreate", "private"])])
        self.assertEqual(self.change("create", lambda b: b.update(bad)), ["create"])
        self.assertEqual(self.report_rows()["counts"]["failed_requests"], 13)
        self.assertNotIn(b"private", ledger.encode(self.rows))

    def test_wrong_http_or_media_fails(self):
        for args in (dict(status=400), dict(media="text/plain")):
            self.assertEqual(self.change("create", lambda b: None, **args), ["create"])

    def test_ce_validation_includes_all_variable_maps_with_shared_roots(self):
        with patch.object(calls.graphql_plan, "validate_documents") as check:
            calls.validate(None, self.docs)
        probes = [doc for call in check.call_args_list for doc in call.args[1].values()]
        self.assertCountEqual([doc["name"] for doc in probes], self.docs)
        for doc in probes:
            expected = [ledger.decode(calls.payload(step, doc["query"]))["variables"]
                        for step in self.steps if step.name == doc["name"]]
            self.assertEqual(doc["examples"], expected)

    def test_both_users_verified_and_anonymous_never_gets_a_token(self):
        tokens = dict(owner="fixture1", peer="fixture2")
        identities = [dict(id=7, username="tester"), dict(id=8, username="peer")]
        issued = []

        def exchange(origin, token, body):
            step = self.steps[len(issued)]
            self.assertEqual(token, tokens.get(step.role, ""))
            self.assertEqual(body, calls.payload(step, self.docs[step.name]))
            issued.append(step.label)
            result = success(step)
            if step.role == "peer" and step.name == calls.READ:
                result["data"]["currentUser"]["id"] = "gid://gitlab/User/8"
            return 200, "application/json", result

        with (patch.object(calls.reads, "collect") as preflight,
              patch.object(calls.reads.lab, "api", side_effect=identities),
              patch.object(calls.reads, "post", side_effect=exchange)):
            self.assertEqual(calls.collect(None, tokens, self.docs, self.report), self.rows)
            preflight.assert_called_once_with(None, tokens["owner"], {}, self.report)
        self.assertEqual(issued, [step.label for step in self.steps])
        self.assertNotIn(b"fixture", ledger.encode(self.rows))

    def test_wrong_accounts_block_before_any_mutation(self):
        for peer in (dict(id=7, username="peer"), dict(id=8, username="tester"),
                     dict(id=8, username="peer", is_admin=True)):
            identities = [dict(id=7, username="tester"), peer]
            with (patch.object(calls.reads, "collect"),
                  patch.object(calls.reads.lab, "api", side_effect=identities),
                  patch.object(calls.reads, "post") as send, self.assertRaises(ValueError)):
                calls.collect(None, dict(owner="fixture1", peer="fixture2"), self.docs, self.report)
            send.assert_not_called()

    def test_unknown_feature_error_is_preserved_and_replay_rejects_raw_paths(self):
        error = dict(message="Invalid callout feature name", path=["userCalloutDelete"])
        self.assertEqual(self.change("unknown", lambda b: b.update(data=None, errors=[error])), ["unknown"])
        row = next(r for r in self.rows if r["label"] == "unknown")
        classified, = row["observation"]["errors"]
        self.assertEqual(classified, dict(kind="invalid_feature", path=["userCalloutDelete"]))
        classified["path"] = ["private"]
        with self.assertRaises(ValueError):
            self.report_rows()

    def test_wrong_binary_or_existing_target_rejected_before_cluster(self):
        with tempfile.TemporaryDirectory() as work, patch.object(calls.fixtures_local, "cluster") as start:
            binary = Path(work)/"binary"
            binary.write_bytes(b"fixture")
            with self.assertRaises(ValueError):
                calls.capture(binary, BINARY, self.docs, self.report)
            with patch.dict("os.environ", BASE_URL="https://example.invalid"), self.assertRaises(ValueError):
                calls.capture(binary, ledger.digest(binary.read_bytes()), self.docs, self.report)
            start.assert_not_called()

    def test_replay_recomputes_bytes_and_pins_prior_report(self):
        with tempfile.TemporaryDirectory() as work:
            args = SimpleNamespace(mode="replay", out=Path(work)/"result", reads=Path(work)/"reads",
                                   scope=Path(work)/"scope", ce_source=Path(work)/"ce", binary=None,
                                   inventory=Path(work)/"inventory", inventory_receipt="f"*64)
            captured = self.report_rows()
            args.reads_receipt = ledger.digest(ledger.encode(self.base))
            args.inventory.write_bytes(ledger.encode(self.report))
            args.inventory_receipt = ledger.digest(args.inventory.read_bytes())
            with patch.object(calls.reads, "run", return_value=self.base), patch.object(calls, "validate"):
                for altered in (False, True):
                    copy = deepcopy(captured)
                    if altered:
                        copy["counts"]["writes"] = 0
                    args.out.write_bytes(ledger.encode(copy))
                    args.receipt = ledger.digest(args.out.read_bytes())
                    if altered:
                        with self.assertRaises(ValueError):
                            calls.run(args)
                    else:
                        self.assertEqual(calls.run(args), captured)


if __name__ == "__main__":
    unittest.main()
