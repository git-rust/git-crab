"""Replay namespace identity, issue counts and inherited access without a server."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import graphql_namespace as ns
import ledger


class Namespace(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(binary_sha256="a"*64, source_sha="b"*40,
                                    scope_receipt="c"*64, inventory_receipt="d"*64)
        self.report = dict(local=dict(schema_sha256="e"*64), plan_sha256="f"*64)
        self.docs = {name: dict(name=name, query="query "+name) for name in ns.PINS}
        self.ids = [dict(namespace=40, project=20, issue=71, iid=1), dict(namespace=41, project=21, issue=75, iid=1)]

    def replay(self, rows):
        return ns.summarize(self.report, self.args, self.docs, self.ids, rows)

    def series(self):
        rows = []
        for phase, name, role in ns.schedule():
            value = ns.expected(self.ids, phase, name, role)
            seen = ns.reads.observe("namespace", 200, "application/json", dict(data=dict(namespace=value)), None)
            rows.append(ns.record(self.docs[name], phase, role, self.ids, seen))
        return rows

    def test_identity_is_separate_from_project_and_iid(self):
        data = ns.expected(self.ids, "restart", "workItemEmailParticipantsByIid", "reporter")
        self.assertEqual(data["id"], "gid://gitlab/Namespaces::ProjectNamespace/40")
        self.assertEqual(data["workItem"]["id"], "gid://gitlab/WorkItem/71")
        self.assertEqual(data["workItem"]["iid"], "1")

    def test_marker_identity_requires_title_path_and_global_id(self):
        value = dict(id="gid://gitlab/Namespaces::ProjectNamespace/40", fullPath=ns.path(0),
                     workItem=dict(id="gid://gitlab/WorkItem/71", title=ns.title(0)))
        self.assertEqual(ns.resolve(value, 0, 71), 40)
        for change in (dict(id="gid://gitlab/Project/40"), dict(fullPath=ns.path(1)),
                       dict(workItem=dict(value["workItem"], title=ns.title(1))),
                       dict(workItem=dict(value["workItem"], id="gid://gitlab/WorkItem/75"))):
            with self.assertRaises(ValueError):
                ns.resolve(dict(value, **change), 0, 71)

    def test_secondary_issue_must_survive_the_restart(self):
        marker = dict(id=71, iid=1, title=ns.title(0), project_id=20, state="opened")
        changed = dict(id=73, iid=2, title="Temporary issue", project_id=20, state="opened")
        with (patch.object(ns.reads.lab, "api", return_value=[marker, changed]),
              patch.object(ns, "identify", return_value=self.ids[0]),
              self.assertRaisesRegex(ValueError, "secondary issue replaced")):
            ns.check_issues(None, None, self.ids, "restart", (72, 2))

    def test_closed_issue_stays_in_total_and_leaves_open_count(self):
        total = ns.expected(self.ids, "final", "hasWorkItems", "owner")
        opened = ns.expected(self.ids, "final", ns.SIDEBAR, "owner")
        self.assertEqual(total["workItems"]["count"], 2)
        self.assertEqual(opened["sidebar"]["openIssuesCount"], 1)

    def test_nonempty_widget_is_a_difference(self):
        rows = self.series()
        name = "workItemCurrentUserTodos"
        target = next(r for r in rows if (r["name"], r["role"], r["phase"]) == (name, "owner", "final"))
        data = ns.expected(self.ids, "final", name, "owner")
        data["workItem"]["features"]["currentUserTodos"]["currentUserTodos"]["nodes"].append({"id": "unexpected"})
        target["observation"]["value_sha256"] = ledger.digest(ledger.encode(data))
        self.assertEqual(self.replay(rows)["differences"], [dict(phase="final", name=name, role="owner")])

    def test_grant_restart_close_and_revocation(self):
        counts = []
        for phase in ns.search.PHASES:
            view = ns.expected(self.ids, phase, ns.SIDEBAR, "owner")
            counts.append(view["sidebar"]["openWorkItemsCount"])
            self.assertIsNone(ns.expected(self.ids, phase, ns.SIDEBAR, "outsider"))
            reporter = ns.expected(self.ids, phase, ns.SIDEBAR, "reporter")
            self.assertEqual(reporter, view if phase in ("granted", "restart") else None)
        self.assertEqual(counts, [1, 2, 2, 1, 1, 1])

    def test_same_local_iid_different_project(self):
        doc = self.docs["getWorkItemsCountOnly"]
        for phase, index in (("fresh", 0), ("decoy", 1)):
            data = ledger.decode(ns.payload(doc, phase, self.ids))
            self.assertEqual(data["variables"], dict(fullPath=ns.path(index), iid="1"))
            self.assertEqual(ns.expected(self.ids, phase, "namespaceId", "owner")["id"],
                             "gid://gitlab/Namespaces::ProjectNamespace/"+str(40+index))

    def test_all_reads_remain_unpaired(self):
        report = self.replay(self.series())
        self.assertEqual(report["requests_executed"], dict(ce=0, forge=216))
        self.assertEqual(report["differences"], [])
        self.assertFalse(report["paired"])
        self.assertEqual(report["behavioral_passes"], 0)

    def test_changed_count_is_one_difference(self):
        rows = self.series()
        row = next(r for r in rows if (r["name"], r["role"], r["phase"]) == (ns.SIDEBAR, "owner", "restart"))
        row["observation"]["value_sha256"] = ledger.digest(ledger.encode(ns.expected(self.ids, "fresh", ns.SIDEBAR, "owner")))
        self.assertEqual(self.replay(rows)["differences"], [dict(phase="restart", name=ns.SIDEBAR, role="owner")])

    def test_null_root_and_missing_envelope_are_distinct(self):
        rows = self.series()
        rows[2]["observation"] = ns.reads.observe("namespace", 200, "application/json", dict(data=None), None)
        self.assertEqual(len(self.replay(rows)["differences"]), 1)

    def test_reject_changed_order_missing_row_or_extra_attempt(self):
        rows = self.series()
        for changed in (rows[:-1], rows+rows[:1], [rows[1], rows[0], *rows[2:]]):
            with self.assertRaises(ValueError):
                self.replay(changed)

    def test_invalid_ids_are_not_coerced(self):
        rows = self.series()
        for field in ("project", "issue", "namespace", "iid"):
            for value in (True, 0, "1"):
                with patch.dict(self.ids[0], {field: value}), self.assertRaises(ValueError):
                    self.replay(rows)

    def test_document_body_and_selection_are_bound(self):
        query = "query namespaceId"
        pin = ledger.digest(query.encode())
        row = dict(kind="query", selection="server", roots=["Query.namespace"], projected=query,
                   projected_sha256=pin, domain="W04", source_validation="valid")
        report = dict(operations=dict(namespaceId=row))
        with patch.object(ns, "PINS", dict(namespaceId=pin)):
            self.assertEqual(ns.documents(report)["namespaceId"]["query"], query)
            for change in (dict(selection="mixed"), dict(projected=query+" "), dict(roots=["Query.project"]),
                           dict(domain="W02"), dict(source_validation="invalid")):
                with patch.dict(row, change), self.assertRaises(ValueError):
                    ns.documents(report)

    def test_each_binding_has_exact_owner_and_actor_set(self):
        rows = {}
        self.report.update(operations={}, roots={})
        for kind, keys, bucket in ((ns.review.OPS, ns.PINS, "operations"), (ns.review.ROOTS, ns.ROOTS.values(), "roots")):
            for name in keys:
                domain = "W02" if name in (ns.SIDEBAR, "Query.namespace") else "W04"
                self.report[bucket][name] = dict(domain=domain, source="source", blob="b"*40, line=1,
                                                 roots=["Query.namespace"])
                rows[kind, name] = dict(kind=kind, id=name, domain=domain, suite="T03", ce_blob="b"*40,
                                        ce_source="source#L1", disposition="required", required_legs=list(ledger.LEGS),
                                        fixture=None, exclusion=None, roles=[], clients=[], scenario_ids=[], data_states=[])
        updates, cases = ns.propose(self.report, rows)
        self.assertEqual((len(updates), len(cases), len(list(ledger.plan_steps(cases)))), (13, 36, 1320))
        root, = [item for item in updates if item["id"] == "Query.namespace"]
        self.assertEqual(set(root["scenario_ids"]), {item["case_id"] for item in cases if item["domain"] == "W02"})
        self.assertEqual(set(root["roles"]), {"owner", "reporter", "outsider"})
        for change in (dict(ce_blob="c"*40), dict(scenario_ids=["prior"]), dict(e8_assignment=dict(roles="admin"))):
            with patch.dict(rows[ns.review.ROOTS, "Query.namespace"], change), self.assertRaises(ValueError):
                ns.propose(self.report, rows)

    def test_duplicate_marker_identity_fails(self):
        rows = self.series()
        for field in ("issue", "namespace", "project"):
            with patch.dict(self.ids[0], {field: self.ids[1][field]}), self.assertRaises(ValueError):
                self.replay(rows)


if __name__ == "__main__":
    unittest.main()
