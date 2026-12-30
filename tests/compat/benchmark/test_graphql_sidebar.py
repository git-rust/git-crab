"""Issue sidebar observations must follow the edited issue and the requesting user."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_sidebar as s
import ledger


class Sidebar(unittest.TestCase):
    def setUp(self):
        self.ids = dict(projects=[[4, 5], [11, 9]], issues=[14, 2], label=7, milestone=8, todo=17)
        self.report = dict(operations={}, plan_sha256="f"*64, local=dict(schema_sha256="a"*64))
        self.args = SimpleNamespace(source_sha="b"*40, scope_receipt="c"*64, inventory_receipt="d"*64,
                                    binary_sha256="e"*64)
        self.keys = {}
        for name in s.QUERIES:
            query = f"query {name}($fullPath: ID!, $iid: String) {{ namespace: project(fullPath: $fullPath) {{ id }} }}"
            source = name+".graphql"
            self.report["operations"][name] = dict(kind="query", projected=query, roots=["Query.project"],
                variables=s.variables(name), selection="server", source_validation="valid", blob="1"*40, line=1,
                domain="W04", source=source, projected_sha256=ledger.digest(query.encode()))
            self.keys[s.review.OPS, name] = dict(id=name, kind=s.review.OPS, domain="W04", ce_blob="1"*40,
                ce_source=source+"#L1", suite="T03", exclusion=None, disposition="required", fixture=None,
                required_legs=list(ledger.LEGS), scenario_ids=[], clients=[], data_states=[], roles=[])
        self.docs = s.documents(self.report)
        self.rows = [s.record(self.docs[name], phase, role, self.seen(s.expected(self.ids, phase, role, name)))
                     for phase, name, role in s.schedule()]

    def seen(self, value, errors=None):
        return s.reads.observe("namespace", 200, "application/json",
                               dict(data=dict(namespace=value), errors=errors or []), None)

    def summary(self):
        return s.summarize(self.report, self.args, self.docs, self.ids, self.rows)

    def test_local_match_cannot_approve_scope(self):
        result = self.summary()
        self.assertEqual(result["requests_executed"], dict(ce=0, forge=108))
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["outcome"], "local_match")
        self.assertFalse(result["paired"])
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))

    def test_same_iid_different_project(self):
        doc = self.docs["issueReference"]
        fresh, decoy = [ledger.decode(s.payload(doc, phase))["variables"] for phase in ("fresh", "decoy")]
        self.assertEqual(fresh["iid"], decoy["iid"])
        self.assertNotEqual(fresh["fullPath"], decoy["fullPath"])
        value = s.expected(self.ids, "decoy", "owner", "issueReference")
        self.assertEqual(value["issuable"], dict(id="gid://gitlab/Issue/2", reference="tealport/coppermark#1"))
        self.assertIsNone(s.expected(self.ids, "decoy", "reporter", "issueReference"))

    def test_only_reporter_has_pending_todo(self):
        for phase in s.PHASES[:-1]:
            for role in ("owner", "reporter"):
                value = s.expected(self.ids, phase, role, "issueTodos")
                wanted = role == "reporter" and phase in ("edited", "restart")
                self.assertEqual(value["issuable"]["currentUserTodos"]["nodes"],
                                 [dict(id="gid://gitlab/Todo/17")] if wanted else [])

    def test_stale_milestone_after_restart_is_a_difference_even_on_http_200(self):
        phase, name, role = "final", "projectIssueMilestone", "owner"
        row = self.rows[s.schedule().index((phase, name, role))]
        row["observation"] = self.seen(s.expected(self.ids, "edited", role, name))
        self.assertEqual(self.summary()["differences"], [dict(phase=phase, role=role, name=name)])

    def test_typed_label_and_confidential_changes(self):
        for phase in s.PHASES:
            edited = phase in ("edited", "restart")
            labels = s.expected(self.ids, phase, "owner", "issueLabels")["issuable"]["labels"]["nodes"]
            self.assertEqual([label["id"] for label in labels], ["gid://gitlab/ProjectLabel/7"] if edited else [])
            self.assertIs(s.expected(self.ids, phase, "owner", "issueConfidential")["issuable"]["confidential"], edited)
            self.assertEqual(s.expected(self.ids, phase, "owner", "issueDueDate")["issuable"]["dueDate"],
                             "2031-03-05" if edited else None)

    def test_hidden_project_is_present_null_without_errors(self):
        pos = s.schedule().index(("edited", "issueLabels", "outsider"))
        for body in (dict(data=None), dict(data={}), dict(data=dict(namespace={}), errors=[{}]),
                     dict(data=dict(namespace=None), errors=[{}])):
            self.rows[pos]["observation"] = s.reads.observe("namespace", 200, "application/json", body, None)
            self.assertEqual(len(self.summary()["differences"]), 1)

    def test_changed_principal_duplicate_and_reordered_request(self):
        original = self.rows
        for rows in (original[1:], original + original[:1], original[::-1],
                     [dict(original[0], role="reporter"), *original[1:]],
                     [dict(original[0], request_sha256="1"*64), *original[1:]]):
            self.rows = rows
            with self.assertRaises(ValueError):
                self.summary()

    def test_bad_projection_and_unexpected_fields_block_replay(self):
        for key, value in (("http", True), ("json", 1), ("errors", [dict(message="raw")]),
                           ("raw", "raw"), ("value_sha256", "not-a-receipt")):
            old = deepcopy(self.rows[0])
            self.rows[0]["observation"][key] = value
            with self.assertRaises(ValueError):
                self.summary()
            self.rows[0] = old

    def test_invalid_ids(self):
        for change in (dict(issues=[1, 1]), dict(issues=[1, False]), dict(projects=[[1, 2], [1, 3]]),
                       dict(label=0), dict(todo=True), dict(milestone=-1), dict(extra=12)):
            with self.assertRaises(ValueError):
                s.check_ids(self.ids | change)

    def test_source_and_variable_contract(self):
        for change in (dict(roots=["Query.issue"]), dict(source_validation="invalid"), dict(variables=[]),
                       dict(kind="mutation"), dict(projected_sha256="0"*64)):
            report = deepcopy(self.report)
            report["operations"]["issueLabels"].update(change)
            with self.assertRaises(ValueError):
                s.documents(report)

    def test_six_sources_four_mutations_and_six_legs(self):
        patches, cases = s.propose(self.report, self.keys)
        self.assertEqual(len(patches), 6)
        self.assertEqual(len(cases), 18)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 672)
        self.assertEqual(sum(step["kind"] == "write" for case in cases for step in case["steps"]), 4)
        for case in cases:
            self.assertEqual(case["legs"], list(ledger.LEGS))

    def test_previous_binding_wrong_actor_and_domain(self):
        for change in (dict(fixture="prior"), dict(domain="W05"), dict(e8_assignment=dict(roles="guest"))):
            rows = deepcopy(self.keys)
            rows[s.review.OPS, "issueTodos"].update(change)
            with self.assertRaises(ValueError):
                s.propose(self.report, rows)

    def test_rest_must_verify_both_issues_and_all_todo_lists(self):

        tokens = {role: role for role in s.search.ACTORS}
        fault = None

        def exchange(origin, role, method, route, data):
            index = int(route == "/api/v4/projects/9/issues/1")
            if not s.visible(role, index):
                return (200 if fault == "visible" else 404), {}, b'{}'
            issue = dict(id=self.ids["issues"][index], title=f"Review {index}", iid=1,
                         project_id=self.ids["projects"][index][1], confidential=not index,
                         labels=[] if index else ["Paused"], due_date=None if index else s.DUE,
                         milestone=None if index else dict(id=self.ids["milestone"]))
            if fault == "wrong-id" and index:
                issue["id"] = self.ids["issues"][0]
            if fault == "missing-label" and role == "reporter":
                issue["labels"] = []
            return 200, {}, ledger.encode(issue)

        def pending(origin, role, route):
            if role == "reporter" or (fault == "leak" and role == "owner"):
                return [dict(id=17, state="pending", target_type="Issue", target=dict(id=2 if fault == "stale" else 14))]
            return []

        with (patch.object(s.reads.client, "resource_exchange", side_effect=exchange) as issue_get,
              patch.object(s.reads.lab, "api", side_effect=pending) as list_get):
            s.check_rest(None, tokens, self.ids, "restart")
            self.assertEqual((issue_get.call_count, list_get.call_count), (6, 3))
            for fault in ("visible", "wrong-id", "missing-label", "leak", "stale"):
                with self.subTest(fault=fault), self.assertRaises(ValueError):
                    s.check_rest(None, tokens, self.ids, "restart")
