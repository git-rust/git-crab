"""Offline controls for the private grant and search sequence."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_search as q
import ledger


class DirectorySearch(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(source_sha="a"*40, binary_sha256="b"*64,
                                    inventory_receipt="c"*64, scope_receipt="d"*64)
        self.report = dict(plan_sha256="e"*64, operations={}, roots={}, local=dict(schema_sha256="f"*64))
        self.keys = {}
        self.ids = [[7, 9], [8, 10]]
        for name, field in q.QUERIES.items():
            query = f"query {name}($search: String) {{ {field} {{ nodes {{ id }} }} }}"
            self.report["operations"][name] = dict(kind="query", projected=query, roots=["Query."+field],
                variables=q.variables(name), source_validation="valid", selection="server",
                projected_sha256=ledger.digest(query.encode()), **self.anchor(q.review.OPS, name))
        for root in q.ROOTS.values():
            self.report["roots"][root] = self.anchor(q.review.ROOTS, root)
        self.docs = q.documents(self.report)
        self.rows = []
        for phase, name, role in q.schedule():
            value = q.expected(name, role, phase, self.ids)
            if value:
                for node in value.get("nodes", [value]):
                    if "webUrl" in node:
                        node["webUrl"] = "http://127.0.0.1:8123"+node["webUrl"]
            obs = self.observe(name, {q.QUERIES[name]: value})
            self.rows.append(q.record(self.docs[name], phase, role, self.ids, obs))

    def anchor(self, family, name):
        source = name+".graphql"
        self.keys[family, name] = dict(id=name, kind=family, domain="W02", ce_blob="1"*40, ce_source=source+"#L1",
            suite="T03", exclusion=None, disposition="required", fixture=None, required_legs=list(ledger.LEGS),
            scenario_ids=[], clients=[], data_states=[], roles=[])
        return dict(domain="W02", source=source, line=1, blob="1"*40)

    def observe(self, name, data, errors=None):
        body = dict(data=data, errors=errors or [])
        return q.observe(q.QUERIES[name], "http://127.0.0.1:8123", 200, "application/json", body)

    def summary(self):
        return q.summarize(self.report, self.args, self.docs, self.ids, self.rows)

    def test_exact_count_does_not_prove_parity(self):
        result = self.summary()
        self.assertEqual(result["requests_executed"], dict(ce=0, forge=162))
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertIs(result["paired"], False)

    def test_group_ids_and_search_change_in_decoy_phase(self):
        doc = self.docs["getGroupNamesByIds"]
        self.assertEqual(ledger.decode(q.payload(doc, "final", self.ids))["variables"], dict(ids=["gid://gitlab/Group/7"]))
        self.assertEqual(ledger.decode(q.payload(doc, "decoy", self.ids))["variables"], dict(ids=["gid://gitlab/Group/8"]))
        doc = self.docs["searchUserProjectsToMove"]
        self.assertEqual(ledger.decode(q.payload(doc, "granted", self.ids))["variables"], dict(search="springleaf"))

    def test_hidden_project_is_empty_after_revocation_even_on_status_200(self):
        name = "projectsAutocomplete"
        for phase in ("fresh", "revoked", "final", "decoy"):
            self.assertEqual(q.expected(name, "reporter", phase, self.ids), dict(nodes=[]))
        before = q.expected(name, "reporter", "restart", self.ids)
        self.assertEqual(before, dict(nodes=[dict(id="gid://gitlab/Project/9", name="springleaf",
                                                 fullPath="amberlane/springleaf", avatarUrl=None)]))
        row = next(r for r in self.rows if (r["phase"], r["role"], r["name"]) == ("final", "reporter", name))
        row["observation"] = self.observe(name, dict(projects=before))
        self.assertEqual(self.summary()["differences"], [dict(name=name, phase="final", role="reporter")])

    def test_hidden_group_requires_present_null(self):
        name = "getGroup"
        row = next(r for r in self.rows if r["name"] == name and r["role"] == "outsider")
        for data in (None, {}, dict(group={"id": "fake"}), dict(group=None, extra=None)):
            row["observation"] = self.observe(name, data)
            self.assertEqual(len(self.summary()["differences"]), 1)
        row["observation"] = self.observe(name, dict(group=None), [dict(message="denied")])
        self.assertEqual(len(self.summary()["differences"]), 1)

    def test_url_normalization_keeps_wrong_host_and_path_visible(self):
        name = "searchUserProjectsWithIssuesEnabled"
        value = q.expected(name, "owner", "restart", self.ids)
        target = ledger.digest(ledger.encode(value))
        for prefix, path, match in (("http://127.0.0.1:8123", "/amberlane/springleaf", True),
                                    ("http://127.0.0.1:8124", "/amberlane/springleaf", False),
                                    ("http://127.0.0.1:8123", "/wrong", False), ("", "/amberlane/springleaf", False)):
            actual = deepcopy(value)
            actual["nodes"][0]["webUrl"] = prefix+path
            obtained = self.observe(name, dict(projects=actual))["value_sha256"]
            if match:
                self.assertEqual(obtained, target)
            else:
                self.assertNotEqual(obtained, target)

    def test_bad_input_kind_and_mixed_documents_refused(self):
        for change in (dict(variables=[]), dict(selection="mixed"), dict(kind="mutation"),
                       dict(roots=["Query.group"]), dict(source_validation="invalid"), dict(projected_sha256="0"*64)):
            source = deepcopy(self.report)
            source["operations"]["groupsAutocomplete"].update(change)
            with self.assertRaises(ValueError):
                q.documents(source)

    def test_incomplete_extra_or_reordered_observations_refused(self):
        original = self.rows
        for self.rows in (original[1:], original+original[-1:], original[::-1]):
            with self.assertRaises(ValueError):
                self.summary()

    def test_changed_actor_requests_and_raw_errors_refused(self):
        original = self.rows[0]
        for delta in (dict(request_sha256="4"*64), dict(role="unexpected"), dict(paired=True),
                      dict(observation=original["observation"] | dict(errors=[dict(kind="other", path=["raw"])]))):
            self.rows[0] = original | delta
            with self.assertRaises(ValueError):
                self.summary()

    def test_duplicate_or_boolean_fixture_ids_refused(self):
        for self.ids in ([[7, 9], [7, 10]], [[7, 9], [8, 9]], [[True, 9], [8, 10]]):
            with self.assertRaises(ValueError):
                self.summary()

    def test_cross_domain_root_and_previous_binding_block(self):
        for key, change in (((q.review.ROOTS, "Query.groups"), dict(domain="W06")),
                            ((q.review.OPS, "getGroup"), dict(fixture="occupied")),
                            ((q.review.OPS, "projectsAutocomplete"), dict(ce_blob="6"*40))):
            rows = deepcopy(self.keys)
            rows[key].update(change)
            with self.assertRaises(ValueError):
                q.propose(self.report, rows)

    def test_two_compatible_roots_reuse_cases_without_inventing_requests(self):
        patches, cases = q.propose(self.report, self.keys)
        self.assertEqual((len(patches), len(cases), len(list(ledger.plan_steps(cases)))), (11, 27, 984))
        by_name = {p["id"]: p["scenario_ids"] for p in patches}
        self.assertEqual(by_name["projectsAutocomplete"], by_name["Query.projects"])
        self.assertEqual(by_name["groupsAutocomplete"], by_name["Query.groups"])
        self.assertNotIn("Query.group", by_name)
        self.assertEqual([s["id"] for c in cases for s in c["steps"] if s["kind"] == "write"], ["grant", "revoke"])

    def test_wrong_rest_visibility_blocks_before_query(self):
        tokens = dict(owner="synthetic", reporter="member", outsider="outside")
        stale = False

        def access(origin, token, method, path, body):
            if token != "synthetic" and not (stale and token == "member" and path == "/api/v4/projects/9"):
                return 404, {}, b"{}"
            uid = int(path.split("/")[-1])
            group, project = q.NAMES[int(uid in (8, 10))]
            item = dict(id=uid, visibility="private", full_path=group, path_with_namespace=group+"/"+project)
            return 200, {}, ledger.encode(item)

        with patch.object(q.reads.client, "resource_exchange", side_effect=access) as exchange:
            q.check_access(None, tokens, self.ids, "final")
            self.assertEqual(exchange.call_count, 12)
            stale = True
            with self.assertRaisesRegex(ValueError, "unexpected visibility"):
                q.check_access(None, tokens, self.ids, "final")
