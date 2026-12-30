"""Offline guards for the QA project CI settings fixture and its local driver."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ledger
import rspec_ci_settings as setting
import rspec_ci_settings_local as probe


def response(kind, value):
    field = "keepLatestArtifact" if kind == "control" else setting.FIELD
    node = {setting.SETTINGS: {field: value}}
    if kind == "write":
        node["errors"] = []
    return {"data": {setting.OP if kind == "write" else "project": node}}


def controls():
    queries = {True: "set", False: "reset"}
    bodies = {"enabled": response("write", True), "disabled": response("write", False),
              "http": {}, "graphql": {"errors": [{"message": "failure"}]},
              "operation": {"data": {setting.OP: {"errors": ["not supported"]}}},
              "missing": {"data": {setting.OP: {"errors": []}}}, "opposite": response("write", False)}
    rows = [dict(name=name, requested=value, query=queries[value], status=status, rejected=rejected, body=bodies[name])
            for name, (value, status, rejected, _) in setting.CASES.items()]
    return queries, rows


def origin():
    return probe.local.Local("http://127.0.0.1:10101", SimpleNamespace(poll=lambda: None))


def steps():
    rows = []
    queries = {True: "set", False: "reset"}
    for phase in probe.STEPS:
        replies = [(200, "application/json;charset=utf-8", response(kind, False if wanted is None else wanted))
                   for _, kind, wanted in probe.STEPS[phase]]
        with patch.object(probe.wire, "send", side_effect=replies) as send:
            probe.requests(origin(), "fixture", queries, phase, rows)
            for request, (_, kind, wanted) in zip(send.call_args_list, probe.STEPS[phase], strict=True):
                query = queries[wanted] if kind == "write" else setting.CONTROL if kind == "control" else setting.READ
                if ledger.decode(request.args[2]) != dict(query=query):
                    raise AssertionError("incorrect query")
    return rows


class Settings(unittest.TestCase):
    def test_exact_native_setup_and_dependent_ids(self):
        queries, rows = controls()
        checked = setting.check(rows, queries)
        self.assertEqual(len(setting.DEPENDENTS), 8)
        self.assertEqual({name for name, r in checked.items() if not r["differences"]}, {"enabled", "disabled"})
        self.assertEqual({name for name, r in checked.items() if r["qa_rejected"]}, {"graphql", "http", "operation"})
        self.assertEqual(checked["missing"]["differences"], ["missing_field"])
        self.assertEqual(checked["opposite"]["differences"], ["wrong_value"])

    def test_wrong_document_filtered_control_or_ignored_setting_error_fails(self):
        queries, rows = controls()
        with self.assertRaises(ValueError):
            setting.check(rows[:-1], queries)
        with self.assertRaises(ValueError):
            setting.check(rows, {True: "different", False: "reset"})
        rows[2]["rejected"] = False
        with self.assertRaises(ValueError):
            setting.check(rows, queries)

    def test_mutation_must_return_boolean_and_error_list(self):
        for value in (1, "true", None, {}, []):
            result = setting.project(200, "application/json", response("write", value), "write", True)
            self.assertIn("not_boolean", result["differences"])
        body = response("write", True)
        del body["data"][setting.OP]["errors"]
        self.assertIn("mutation_errors", setting.project(200, "application/json", body, "write", True)["differences"])

    def test_partial_data_and_raw_messages_are_never_accepted_or_returned(self):
        body = response("read", True)
        body["errors"] = [{"message": "synthetic-only skipBranchPipelinesForMrs"}]
        result = setting.project(200, "application/json", body, "read", True)
        self.assertIn("graphql_errors", result["differences"])
        self.assertEqual(result["mentioned"], [setting.FIELD])
        self.assertNotIn("synthetic-only", repr(result))
        self.assertIn("json", setting.project(200, "text/plain", body, "read", True)["differences"])

    def test_live_request_order_and_restart(self):
        rows = steps()
        self.assertEqual(probe.verdict(rows), "local_match")
        self.assertEqual([r["wanted"] for r in rows], [None, False, True, True, None, True, False, False])
        rows[5].update(observed=False, differences=["wrong_value"])
        self.assertEqual(probe.verdict(rows), "difference")
        with self.assertRaises(ValueError):
            probe.verdict(rows[:-1])
        with self.assertRaises(ValueError):
            probe.verdict(rows[::-1])

    def test_owner_control_or_http_transport_failure_blocks(self):
        rows = steps()
        rows[0]["observed"] = True
        with self.assertRaisesRegex(ValueError, "unrelated setting"):
            probe.verdict(rows)
        for reply in ((500, "application/json", {}), (200, "application/json", {"errors": [{"message": "denied"}]})):
            with patch.object(probe.wire, "send", return_value=reply) as send, self.assertRaises(ValueError):
                probe.requests(origin(), "fixture", {}, "initial", [])
            self.assertEqual(send.call_count, 1)

    def test_no_remote_or_dead_process_requests(self):
        for base, dead in (("http://example.invalid", None), ("http://127.0.0.1:10101", 0)):
            server = probe.local.Local(base, SimpleNamespace(poll=lambda: dead))
            with patch.object(probe.wire, "send") as send:
                with self.assertRaises(ValueError):
                    probe.requests(server, "fixture", {}, "initial", [])
                send.assert_not_called()

    def test_owner_and_empty_pipelines_and_jobs_are_mandatory(self):
        info = dict(id=11, path_with_namespace=setting.PROJECT, visibility="private",
                    namespace=dict(kind="user", full_path=probe.local.OWNER),
                    permissions=dict(project_access=dict(access_level=50)))
        user = dict(id=7, username=probe.local.OWNER, is_admin=False)
        with patch.object(probe.local, "api", side_effect=[user, info, [], []]):
            probe.verify(origin(), "fixture", 7, 11)
        for item in ([user, info, [1]], [user, info, [], [1]], [user, info | dict(visibility="public")],
                     [user | dict(is_admin=True)], [user, info | dict(permissions=dict(project_access=dict(access_level=40)))]):
            with patch.object(probe.local, "api", side_effect=item), self.assertRaises(ValueError):
                probe.verify(origin(), "fixture", 7, 11)


class SuccessGate(unittest.TestCase):
    def collect(self, responses=None, reads=None):
        rest = []
        graphql = []
        for index, (_, method, wanted) in enumerate(probe.GATE_STEPS):
            status, value = (responses or {}).get(index, (200, wanted))
            project = dict(id=11, path_with_namespace=setting.PROJECT)
            if value != "absent":
                project[probe.GATE] = value
            rest.append((status, {"content-type": "application/json"}, ledger.encode(project)))
            if method == "GET":
                fields = {"fullPath": setting.PROJECT, probe.SUCCESS: wanted, setting.SETTINGS: {setting.FIELD: True}}
                body = (reads or {}).get(index, dict(data=dict(project=fields)))
                graphql.append((200, "application/json", body))

        rows = []
        with patch.object(probe.client, "resource_exchange", side_effect=rest) as exchange, \
                patch.object(probe.wire, "send", side_effect=graphql) as send:
            for phase in probe.STEPS:
                probe.gate_requests(origin(), "fixture", 11, phase, rows)
        self.assertEqual(send.call_count, 4)
        self.assertEqual([(c.args[2], c.args[3], c.args[4]) for c in exchange.call_args_list], [
            (method, "/api/v4/projects/11", {probe.GATE: value} if method == "PUT" else None)
            for method, value in (("GET", False), ("PUT", True), ("GET", True),
                                  ("GET", True), ("PUT", False), ("GET", False))])
        return rows

    def test_exact_roundtrip_and_three_dependent_examples(self):
        self.assertEqual(probe.gate_verdict(self.collect()), "local_match")
        self.assertEqual([setting.family.MAPPING[k][0] for k in probe.GATE_IDS], [77, 141, 188])
        self.assertTrue(set(probe.GATE_IDS) < set(setting.DEPENDENTS))

    def test_helper_200_alone_does_not_confirm_any_phase(self):
        for index, (_, _, wanted) in enumerate(probe.GATE_STEPS):
            for value in (not wanted, int(wanted), None, "absent", "private error detail"):
                rows = self.collect({index: (200, value)})
                self.assertNotIn("private error detail", str(rows))
                self.assertEqual(probe.gate_verdict(rows), "difference")

    def test_rejected_write_blocks_even_when_reads_agree(self):
        for index in (1, 4):
            for status in (400, 422):
                rows = self.collect({index: (status, "absent")})
                self.assertEqual(probe.gate_verdict(rows), "difference")
        with self.assertRaises(ValueError):
            self.collect({1: (503, "absent")})

    def test_persisted_graphql_must_bind_project_and_both_settings(self):
        project = {"fullPath": setting.PROJECT, probe.SUCCESS: True, setting.SETTINGS: {setting.FIELD: True}}
        for change in ({"fullPath": "elsewhere"}, {probe.SUCCESS: 1}, {probe.SUCCESS: False},
                       {setting.SETTINGS: {setting.FIELD: False}}, {setting.SETTINGS: None}):
            self.assertEqual(probe.gate_verdict(self.collect(reads={
                3: {"data": {"project": project | change}}})), "difference")
        rows = self.collect(reads={3: dict(data=dict(project=project), errors=[dict(message="private detail")])})
        self.assertEqual(probe.gate_verdict(rows), "difference")
        self.assertNotIn("private detail", str(rows))

    def test_incomplete_reordered_or_repeated_reads(self):
        rows = self.collect()
        for candidate in (rows[:-1], rows[::-1], rows[:3] + rows[2:]):
            with self.assertRaises(ValueError):
                probe.gate_verdict(candidate)


if __name__ == "__main__":
    unittest.main()
