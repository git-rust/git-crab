"""Simulate wire responses and replay without starting a server."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_reads as reads
import ledger

BINARY = "b" * 64
SOURCE = "c" * 40


def sample():
    roots, ops = {}, {}
    for name, field in reads.OPERATIONS.items():
        key = "Query." + field
        query = f"query {name} {{ {field} }}"
        ops[name] = dict(kind="query", selection="server", roots=[key], variables=[],
                         projected=query, projected_sha256=ledger.digest(query.encode()), source_validation="valid")
    for field in set(reads.OPERATIONS.values()) | set(reads.EXTRA):
        kind = "SCALAR" if field == "restrictedVisibilityLevels" else "OBJECT"
        roots["Query." + field] = dict(status="missing" if field in reads.MISSING else "match",
                                       ce=dict(kind=kind, arguments={}))
    report = dict(operations=ops, roots=roots, local=dict(binary_sha256=BINARY, schema_sha256="a"*64))
    pending = dict(graphql_roots=sorted((set(roots) - {"Query.currentUser"}) | {"Query.unknown"}),
                   graphql_operations=sorted(set(ops) | {"unattempted", "getDesignDetails"}))
    queue = dict(pending=pending, counts=dict(failed_requests=0), requests_executed=dict(ce=0, forge=2),
                 scope_receipt="e"*64, inventory_receipt="2"*64, plan_sha256="0"*64)
    return report, queue


def response(name, field, role):
    owner = role == "owner"
    if field in reads.MISSING:
        message = f'Unknown field "{field}" on type "Query".'
        return dict(data=None, errors=[dict(message=message, locations=[dict(line=1, column=2)])])
    if field == "ciApplicationSettings" and not owner:
        return dict(data=None, errors=[dict(message=reads.DENIED, path=[field])])
    if field in ("frecentProjects", "frecentGroups", "accessTokenPermissions"):
        value = []
    elif field == "gitpodEnabled":
        value = False
    elif field == "ciApplicationSettings":
        value = dict(keepLatestArtifact=True)
    elif field == "designManagement":
        value = dict(__typename="DesignManagement")
    elif field == "metadata":
        value = dict(version="19.6.2", revision="1d622aeef06", enterprise=False, plan="free") if owner else None
    else:
        value = (dict(id="gid://gitlab/User/7", callouts=dict(nodes=[])) if name == "getUser"
                 else dict(id="gid://gitlab/User/7", __typename="CurrentUser",
                           userPermissions=dict(__typename="UserPermissions", createSnippet=True)))
        if not owner:
            value = None
    return dict(data={field: value})


class Reads(unittest.TestCase):
    def setUp(self):
        self.report, self.queue = sample()
        self.docs = reads.documents(self.report)
        self.args = SimpleNamespace(source_sha=SOURCE, binary_sha256=BINARY)
        self.rows = []
        for name, doc in self.docs.items():
            field = doc["field"]
            for role in reads.ROLES:
                body = response(name, field, role)
                seen = reads.observe(field, 200, "application/json", body, 7)
                if field == "accessTokenPermissions" and role == "owner":
                    seen["value_sha256"] = reads.PERMISSIONS
                self.rows.append(reads.record(name, doc, role, seen))

    def result(self):
        return reads.summarize(self.args, self.report, self.queue, self.docs, self.rows)

    def test_exact_attempts_include_missing_responses_without_credit(self):
        result = self.result()
        self.assertEqual(len(result["rows"]), 30)
        self.assertEqual(result["requests_executed"], {"ce": 0, "forge": 32})
        self.assertEqual(result["outcomes"], {"observed": 17, "denied": 1, "missing_field": 12})
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))
        self.assertEqual(result["pending"]["graphql_roots"], ["Query.unknown"])
        self.assertEqual(result["pending"]["graphql_operations"], ["getDesignDetails", "unattempted"])
        self.assertEqual(result["counts"]["failed_requests"], 12)
        self.assertEqual(result["counts"]["new_operations"], 9)
        self.assertEqual(result["counts"]["new_roots"], 13)
        self.assertFalse(result["paired"])

    def test_missing_role_extra_or_reordered_request_rejected(self):
        original = self.rows
        for rows in (original[:-1], original + original[-1:], original[::-1], [original[1]] + original[1:]):
            self.rows = rows
            with self.assertRaises(ValueError):
                self.result()

    def test_document_root_shape_and_query_are_pinned(self):
        entry = self.report["operations"]["getApplicationInfo"]
        for change in (dict(kind="mutation"), dict(selection="mixed"), dict(source_validation="invalid"),
                       dict(variables=[{}]), dict(roots=["Query.metadata"]), dict(projected_sha256="e"*64)):
            with patch.dict(entry, **change), self.assertRaises(ValueError):
                reads.documents(self.report)
        for text in ("mutation Go { write }", "query getApplicationInfo { gitpodEnabled @client }"):
            with patch.dict(entry, projected=text, projected_sha256=ledger.digest(text.encode())), self.assertRaises(ValueError):
                reads.documents(self.report)

    def test_headers_null_and_empty_are_distinct(self):
        for status, media, body in (
            (401, "application/json", dict(data=dict(metadata=None))),
            (200, "text/html", dict(data=dict(metadata=None))),
            (200, "application/json", dict(data={})),
            (200, "application/json", dict(data=None)),
            (200, "application/json", dict(data=dict(metadata=False))),
            (200, "application/json", dict(data=dict(metadata=None, extra=True))),
        ):
            seen = reads.observe("metadata", status, media, body, 7)
            self.assertEqual(reads.classify("meta", "metadata", "anonymous", seen), "unexpected")

    def test_failed_controls_are_not_erased_by_a_valid_schema(self):
        row = next(r for r in self.rows if r["name"] == "getApplicationInfo")
        row["observation"]["value_sha256"] = ledger.digest(ledger.encode(True))
        result = self.result()
        self.assertEqual(result["counts"]["failed_requests"], 13)
        self.assertEqual(result["outcomes"]["unexpected"], 1)
        self.assertEqual(result["behavioral_passes"], 0)

    def test_mixed_errors_partial_data_wrong_root_and_internal_message(self):
        field = "runners"
        original = response("getRunnerTags", field, "anonymous")
        for update in (dict(errors=[dict(message='Unknown field "other" on type "Query".')]),
                       dict(data={field: []}), dict(errors=[dict(message="private value", path=["secret"])]),
                       dict(errors=original["errors"] * 2), dict(errors=[dict(message=reads.DENIED)])):
            seen = reads.observe(field, 200, "application/json", original | update, 7)
            self.assertEqual(reads.classify("getRunnerTags", field, "anonymous", seen), "unexpected")
            self.assertNotIn(b"secret", ledger.encode(seen))
            self.assertNotIn(b"private value", ledger.encode(seen))

    def test_expected_denial_requires_exact_path_and_role(self):
        name, field = "getKeepLatestArtifactApplicationSetting", "ciApplicationSettings"
        body = response(name, field, "anonymous")
        for role, path in (("owner", [field]), ("anonymous", []), ("anonymous", ["wrong"])):
            body["errors"][0]["path"] = path
            seen = reads.observe(field, 200, "application/json", body, 7)
            self.assertEqual(reads.classify(name, field, role, seen), "unexpected")

    def test_current_user_must_be_this_fixture_owner(self):
        body = response("getUser", "currentUser", "owner")
        seen = reads.observe("currentUser", 200, "application/json", body, 42)
        self.assertEqual(reads.classify("getUser", "currentUser", "owner", seen), "unexpected")
        self.assertNotIn(b"gid://", ledger.encode(seen))

    def test_indirect_listener_redirect_and_oversized_reply(self):
        child = SimpleNamespace(poll=lambda: None)
        with patch.object(reads.http.client, "HTTPConnection") as start:
            for base in ("https://example.invalid", "http://localhost:1240", "http://127.0.0.1:701"):
                with self.assertRaises(ValueError):
                    reads.post(reads.lab.Local(base, child), "", b"{}")
            start.assert_not_called()
            origin = reads.lab.Local("http://127.0.0.1:19012", child)
            conn = start.return_value
            reply = conn.getresponse.return_value
            reply.status = 302
            reply.read.return_value = b"{}"
            with self.assertRaises(ValueError):
                reads.post(origin, "token", b"{}")
            self.assertEqual(conn.request.call_count, 1)
            reply.status = 200
            reply.read.return_value = b"x" * (reads.LIMIT + 1)
            with self.assertRaises(ValueError):
                reads.post(origin, "", b"{}")
            self.assertNotIn("Authorization", conn.request.call_args.args[3])
            child.poll = lambda: 1
            with self.assertRaises(ValueError):
                reads.post(origin, "", b"{}")

    def test_selector_receipts_and_role_binding_are_immutable(self):
        row = self.rows[-1]
        for field, value in dict(role="owner", name="other", request_sha256="a"*64,
                                 document_sha256="b"*64, operation_id="fake", phase="B").items():
            with patch.dict(row, {field: value}), self.assertRaises(ValueError):
                self.result()
        with patch.dict(row["observation"], http=True), self.assertRaises(ValueError):
            self.result()

    def test_replay_recomputes_counts_and_never_opens_a_socket(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            args = SimpleNamespace(mode="replay", binary=None, source_sha=SOURCE, binary_sha256=BINARY,
                                   scope=root / "scope", out=root / "observations.json", ce_source=root / "ce")
            result = self.result()
            with (patch.object(reads.plan, "rebuild", return_value=(self.report, self.queue)),
                  patch.object(reads.plan, "validate_documents"),
                  patch.object(reads, "capture", side_effect=AssertionError)):
                def pin(report):
                    args.out.write_bytes(ledger.encode(report))
                    args.receipt = ledger.digest(args.out.read_bytes())
                pin(result)
                self.assertEqual(reads.run(args), result)
                args.receipt = "0"*64
                with self.assertRaises(ValueError):
                    reads.run(args)
                for change in (dict(outcome="local_match"), dict(behavioral_passes=1),
                               dict(driver_sha256="0"*64), dict(source_sha="1"*40), dict(paired=True),
                               dict(pending={}), dict(rows=result["rows"][:-1])):
                    pin(result | change)
                    with self.assertRaises(ValueError):
                        reads.run(args)

    def test_every_document_gets_ast_validation_even_when_roots_repeat(self):
        with patch.object(reads.plan, "validate_documents") as check:
            reads.validate_documents(self.args, self.docs)
        checks = [doc["name"] for call in check.call_args_list for doc in call.args[1].values()]
        self.assertCountEqual(checks, self.docs)
        self.assertEqual(len(checks), len(self.docs))

    def test_collection_uses_only_fixed_reads_and_never_authenticates_the_anonymous_role(self):
        schema = dict(data=dict(__schema=dict(types=[])))
        self.report["local"]["schema_sha256"] = ledger.digest(ledger.encode(schema))
        order = []

        def exchange(origin, token, body, limit=reads.LIMIT):
            item = ledger.decode(body)
            self.assertEqual(item["variables"], {})
            self.assertTrue(item["query"].startswith("query "))
            if not order:
                self.assertEqual(token, "private")
                self.assertTrue(item["query"].startswith("query IntrospectionQuery "))
                order.append("schema")
                return 200, "application/json", schema
            name = item["operationName"]
            doc = self.docs[name]
            self.assertEqual(item["query"], doc["query"])
            role = "owner" if len(order) % 2 else "anonymous"
            self.assertEqual(token, "private" if role == "owner" else "")
            order.append((name, role))
            return 200, "application/json", response(name, doc["field"], role)

        with (patch.object(reads.lab, "api", return_value=dict(username="tester", id=7)),
              patch.object(reads, "post", side_effect=exchange)):
            rows = reads.collect(None, "private", self.docs, self.report)
        self.assertEqual(order[1:], [(name, role) for name in self.docs for role in reads.ROLES])
        self.assertEqual(len(rows), 30)
        self.assertNotIn(b"private", ledger.encode(rows))

    def test_schema_or_actor_drift_stops_before_root_queries(self):
        with (patch.object(reads.lab, "api", return_value=dict(username="other", id=7)) as api,
              patch.object(reads, "post", return_value=(200, "application/json", {})) as send):
            with self.assertRaises(ValueError):
                reads.collect(None, "token", self.docs, self.report)
            send.assert_not_called()
            api.return_value["username"] = "tester"
            with self.assertRaises(ValueError):
                reads.collect(None, "token", self.docs, self.report)
            send.assert_called_once()

    def test_permission_selection_rejects_duplicate_and_obsolete_names(self):
        rows = [dict(name=name, action="read") for name in sorted(reads.CATALOG)]
        digest = ledger.digest(ledger.encode(rows).rstrip(b"\n"))
        field = "accessTokenPermissions"
        self.assertEqual(reads.value_hash(field, rows[::-1], 7), digest)
        for changed in (rows[:-1], rows + rows[:1], rows + [dict(name="read_tag")]):
            self.assertNotEqual(reads.value_hash(field, changed, 7), digest)

    def test_live_capture_rejects_inherited_database_and_wrong_binary(self):
        with (patch.object(reads.lab.smoke, "cluster", side_effect=AssertionError),
              patch.object(reads.subprocess, "check_output", side_effect=AssertionError)):
            with patch.dict(reads.os.environ, DATABASE_URL="inherited"), self.assertRaises(ValueError):
                reads.capture(Path(__file__), BINARY, self.docs, self.report)
            with patch.dict(reads.os.environ, clear=True), self.assertRaises(ValueError):
                reads.capture(Path(__file__), BINARY, self.docs, self.report)

    def test_preexisting_attempts_do_not_remove_an_unrelated_id(self):
        before = deepcopy(self.queue)
        self.queue["counts"]["failed_requests"] = 1
        self.assertEqual(self.result()["counts"]["failed_requests"], 13)
        self.assertEqual(self.queue["pending"], before["pending"])
        self.queue["pending"]["graphql_operations"].remove("getRunnerTags")
        with self.assertRaises(ValueError):
            self.result()


if __name__ == "__main__":
    unittest.main()
