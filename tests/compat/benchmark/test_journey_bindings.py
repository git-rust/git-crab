"""Offline R00 to F01 controls. No candidate or reference server required."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

import contributor as c
import journey_bindings as bindings
import journey_graphql as q
import ledger
import test_journey_graphql as fixture


def data():
    docs = {k: "query " + k + " { example }" for k in q.DOCS}
    sources, rows = {}, {}
    for name, domain in (("currentUser", "W01"), ("mergeRequestId", "W05")):
        source = name + ".graphql"
        sources[name] = dict(domain=domain, source=source, blob="a"*40, line=1, document_mentions_client=False)
        rows[name] = dict(kind="graphql_operations", id=name, domain=domain, ce_source=source+"#L1",
                          ce_blob="a"*40, suite="T03", disposition="required", exclusion=None, fixture=None,
                          required_legs=list(ledger.LEGS), roles=[], clients=[], data_states=[], scenario_ids=[])
    meta = dict(operations=sources, plan_sha256="b"*64)
    journey = fixture.fixture()
    steps = []
    for selector in q.selectors():
        stage, actor, name = selector.split(".")
        variables = q.variables(name, journey, stage, actor, "none")
        payload = dict(operationName=name, query=docs[name], variables=variables)
        roots = [root for root, skip in (("Query.currentUser", "mergeRequestId"), ("Query.project", "currentUser"))
                 if name != skip]
        steps.append(dict(selector=selector, operation=name, role=actor, request_sha256=ledger.digest(ledger.encode(payload)),
                          status=200, differences=[], roots=roots, supplemental=name == "R00Project"))
    graph = dict(deepcopy(meta), fault="none", steps=steps, observed=24, different=[], component_votes=0)
    return rows, docs, meta, graph


class JourneyBindings(unittest.TestCase):
    def setUp(self):
        self.rows, self.docs, self.meta, self.graph = data()

    def replay(self):
        return bindings.replay(self.docs, self.meta, self.graph)

    def test_two_operations_keep_the_four_stages_without_synthetic_cases(self):
        links = self.replay()
        cases, updates = bindings.bind(self.rows, self.meta["operations"])
        self.assertEqual(len(cases), 4)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 96)
        self.assertEqual([u["id"] for u in updates], ["currentUser", "mergeRequestId"])
        self.assertEqual([u["roles"] for u in updates], [[c.OWNER, c.DEV]]*2)
        self.assertEqual({r["domain"] for r in cases}, {"W01", "W05"})
        self.assertEqual([step["id"] for step in cases[0]["steps"]], list(q.LABELS))
        self.assertEqual({row["case_id"] for row in links}, {r["case_id"] for r in cases})
        self.assertEqual(len(links), 16)
        self.assertNotIn(b"R00Project", ledger.encode(cases))

    def test_wrong_owner_or_document_cannot_be_bound(self):
        for key, value in (("ce_blob", "e"*40), ("domain", "W02"), ("fixture", "existing"),
                           ("ce_source", "other"), ("roles", [c.DEV]), ("scenario_ids", ["used"])):
            rows = deepcopy(self.rows)
            rows["mergeRequestId"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                bindings.bind(rows, self.meta["operations"])

    def test_digest_of_each_wire_payload_is_recomputed_including_join(self):
        for name in q.DOCS:
            self.docs[name] += " "
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.replay()
            self.docs[name] = self.docs[name].rstrip()

    def test_refuses_a_gap_or_reordered_actors(self):
        steps = self.graph["steps"]
        steps[0], steps[1] = steps[1], steps[0]
        with self.assertRaises(ValueError):
            self.replay()
        steps.reverse()
        steps.pop()
        with self.assertRaises(ValueError):
            self.replay()

    def test_negative_control_cannot_satisfy_the_review(self):
        for k, v in (("fault", "wrong-issue"), ("observed", 23), ("component_votes", False),
                     ("different", ["W04.issue"]), ("plan_sha256", "f"*64)):
            with self.subTest(field=k), self.assertRaises(ValueError):
                bindings.replay(self.docs, self.meta, self.graph | {k: v})

    def test_refuses_changed_project_scope_and_revocation_result(self):
        for k, v in (("status", 404), ("role", "owner"), ("supplemental", True),
                     ("differences", ["W02.revoked"]), ("roots", ["Query.currentUser"])):
            graph = deepcopy(self.graph)
            graph["steps"][-2][k] = v
            with self.subTest(field=k), self.assertRaises(ValueError):
                bindings.replay(self.docs, self.meta, graph)

    def test_receipt_cannot_substitute_different_driver_or_candidate(self):
        pins = SimpleNamespace(driver_sha="a"*40, source_sha="b"*40, binary_sha256="c"*64)
        record = dict(c.start("none"), driver_sha=pins.driver_sha, source_sha_declared=pins.source_sha,
                      binary_sha256=pins.binary_sha256, mode="composed_graphql", stage="finished",
                      outcome="local_match", with_lfs=False, driver_dirty=False, mr_iid=1, target_iid=2)
        bindings.identity(record, pins)
        for k, v in (("driver_sha", "c"*40), ("driver_dirty", True), ("source_sha_declared", "d"*40),
                     ("binary_sha256", "f"*64), ("paired", True), ("outcome", "difference"),
                     ("target_iid", 1), ("mr_iid", True), ("blocked_legs", []), ("behavioral_passes", 1)):
            with self.subTest(key=k), self.assertRaises(ValueError):
                bindings.identity(record | {k: v}, pins)


if __name__ == "__main__":
    unittest.main()
