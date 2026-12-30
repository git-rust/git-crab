"""T03 private planning checks keep all E8 selections, owners and negative controls."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_planning as p
import ledger


class Planning(unittest.TestCase):
    def setUp(self):
        self.ids = dict(group=8, project=6, group_labels=11, issue_labels=12, group_milestones=4, project_milestones=9)
        self.args = SimpleNamespace(source_sha="a"*40, binary_sha256="b"*64,
                                    inventory_receipt="c"*64, scope_receipt="d"*64)
        self.report = dict(plan_sha256="e"*64, operations={}, local=dict(schema_sha256="f"*64))
        self.rows = {}
        self.docs = {}
        for name, (source, digest, kinds) in p.pins().items():
            self.docs[name] = dict(name=name, query="query "+name, kinds=kinds)
            self.report["operations"][name] = dict(domain="W04", blob="1"*40, source=source, line=1)
            self.rows[p.review.OPS, name] = dict(id=name, kind=p.review.OPS, domain="W04", ce_blob="1"*40,
                ce_source=source+"#L1", suite="T03", exclusion=None, disposition="required", fixture=None,
                required_legs=list(ledger.LEGS), scenario_ids=[], clients=[], data_states=[], roles=[])

    def test_pinned_matrix_has_every_scope(self):
        self.assertEqual(len(p.pins()), 13)
        self.assertEqual(sum(len(doc["kinds"]) for doc in self.docs.values()), 19)
        self.assertEqual(len(set(p.schedule())), 342)
        self.assertEqual(len(p.schedule()), 342)

    def test_one_binding_per_document_with_separate_cases_per_target(self):
        patches, cases = p.propose(self.report, self.rows)
        self.assertEqual(len(patches), 13)
        self.assertEqual(len(cases), 57)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 2082)
        self.assertEqual(sum(step["kind"] == "write" for c in cases for step in c["steps"]), 5)
        self.assertEqual(len(set(key for item in patches for key in item["scenario_ids"])), 57)

    def test_group_and_project_use_distinct_paths_and_switches(self):
        doc = self.docs["BoardLabels"]
        group = ledger.decode(p.payload(doc, "group_labels", "edited"))["variables"]
        project = ledger.decode(p.payload(doc, "issue_labels", "edited"))["variables"]
        self.assertEqual((group["isGroup"], group["isProject"]), (True, False))
        self.assertEqual((project["isGroup"], project["isProject"]), (False, True))
        self.assertEqual(project["fullPath"].split("/")[0], group["fullPath"])
        self.assertNotEqual(group["searchTerm"], project["searchTerm"])

    def test_old_title_is_a_distinct_negative_read_after_restart(self):
        doc = self.docs["searchMilestones"]
        kind = "project_milestones"
        self.assertEqual(p.payload(doc, kind, "fresh"), p.payload(doc, kind, "stale"))
        self.assertNotEqual(p.payload(doc, kind, "restart"), p.payload(doc, kind, "stale"))
        self.assertEqual(p.expected(self.ids, "stale", kind, doc["name"], "owner")["milestones"], dict(nodes=[]))
        self.assertIsNone(p.expected(self.ids, "stale", kind, doc["name"], "outsider"))

    def test_revoke_hides_parent_and_project_without_changing_owner(self):
        for name, doc in self.docs.items():
            for kind in doc["kinds"]:
                owner = p.expected(self.ids, "restart", kind, name, "owner")
                self.assertIsNotNone(owner)
                self.assertEqual(p.expected(self.ids, "edited", kind, name, "reporter"), owner)
                for phase in ("revoked", "final"):
                    self.assertIsNone(p.expected(self.ids, phase, kind, name, "reporter"))
                    self.assertEqual(p.expected(self.ids, phase, kind, name, "owner"), owner)

    def test_cursor_requires_nonempty_string_and_never_leaves_projection(self):
        name = "mcpListMilestones"
        value = p.expected(self.ids, "restart", "group_milestones", name, "owner")
        expected = ledger.digest(ledger.encode(value))
        for cursor in ("opaque-value", None, 1, "", False):
            item = deepcopy(value)
            item["milestones"]["pageInfo"]["endCursor"] = cursor
            obs = p.observe(name, "group", 200, "application/json", {"data": {"group": item}})
            self.assertEqual(obs["value_sha256"] == expected, cursor == "opaque-value")
            self.assertNotIn(b"opaque-value", ledger.encode(obs))

    def test_extra_keys_or_missing_alias_are_differences(self):
        for data in (dict(namespace=None, project=None), dict(group=None, project=None), dict(project=None), {}):
            seen = p.observe("groupLabels", "namespace", 200, "application/json", dict(data=data))
            self.assertEqual(seen["data"], "invalid")

    def test_wrong_scope_identity_and_unverified_document_block(self):
        for change in (dict(group=True), dict(project_milestones=4), dict(issue_labels=11), dict(other=5)):
            with self.assertRaises(ValueError):
                p.check_ids(self.ids | change)
        for change in (dict(fixture="other"), dict(domain="W11"), dict(ce_blob="2"*40)):
            rows = deepcopy(self.rows)
            rows[p.review.OPS, "projectLabels"].update(change)
            with self.assertRaises(ValueError):
                p.propose(self.report, rows)

    def series(self):
        records = []
        for phase, kind, name, role in p.schedule():
            key = p.field(name, kind)
            value = p.expected(self.ids, phase, kind, name, role)
            obs = p.observe(name, key, 200, "application/json", dict(data={key: value}))
            records.append(p.record(self.docs[name], phase, kind, role, obs))
        return records

    def summary(self, rows):
        return p.summarize(self.report, self.args, self.docs, self.ids, rows)

    def test_complete_run_is_local_only(self):
        result = self.summary(self.series())
        self.assertEqual(result["outcome"], "local_match")
        self.assertEqual(result["requests_executed"], dict(ce=0, forge=342))
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])

    def test_same_status_different_membership_or_target(self):
        rows = self.series()
        key = ("final", "project_milestones", "searchMilestones", "reporter")
        row = rows[p.schedule().index(key)]
        row["observation"] = rows[p.schedule().index(("restart", *key[1:]))]["observation"]
        self.assertEqual(self.summary(rows)["differences"],
                         [dict(phase=key[0], kind=key[1], name=key[2], role=key[3])])

    def test_dropped_reordered_and_reassigned_rows(self):
        rows = self.series()
        for bad in (rows[1:], rows[::-1], rows+rows[:1], [dict(rows[0], kind="issue_labels"), *rows[1:]],
                    [dict(rows[0], request_sha256="a"*64), *rows[1:]],
                    [dict(rows[0], role="outsider"), *rows[1:]]):
            with self.assertRaises(ValueError):
                self.summary(bad)

    def test_cursor_is_not_enough_to_hide_wrong_page_information(self):
        name = "mcpListMilestones"
        value = p.expected(self.ids, "restart", "project_milestones", name, "reporter")
        wanted = ledger.digest(ledger.encode(value))
        value["milestones"]["pageInfo"]["hasNextPage"] = True
        seen = p.observe(name, "project", 200, "application/json", dict(data=dict(project=value)))
        self.assertNotEqual(seen["value_sha256"], wanted)

    def test_wrong_query_and_changed_pin_are_rejected(self):
        with patch.object(p, "PIN", "0"*64), self.assertRaises(ValueError):
            p.pins()
        with self.assertRaises(ValueError):
            p.payload(self.docs["projectLabels"], "group_labels", "edited")
        registry = p.pins()
        operations = {name: dict(kind="query", selection="server", source_validation="valid",
                           roots=["Query."+p.root(k) for k in kinds], source=source, domain="W04",
                           projected="changed", projected_sha256=digest)
                      for name, (source, digest, kinds) in registry.items()}
        with self.assertRaises(ValueError):
            p.documents(dict(operations=operations))

    def test_only_the_selected_scope_and_source_are_allowed(self):
        name = "projectLabels"
        query = self.docs[name]["query"]
        source, _, kinds = p.pins()[name]
        digest = ledger.digest(query.encode())
        record = dict(kind="query", selection="server", source_validation="valid", projected=query,
                      domain="W04", roots=["Query.project"], source=source, projected_sha256=digest)
        with patch.object(p, "pins", return_value={name: (source, digest, kinds)}):
            self.assertEqual(p.documents(dict(operations={name: record}))[name], self.docs[name])
            for change in (dict(source="other"), dict(roots=["Query.group"]), dict(projected="different"),
                           dict(projected_sha256="f"*64), dict(selection="mixed"), dict(domain="W11")):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    p.documents(dict(operations={name: record | change}))
