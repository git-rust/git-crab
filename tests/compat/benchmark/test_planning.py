"""Reproducible failure controls for the planning adapter."""

from copy import deepcopy
import unittest

import inventory
import planning
import planning_local as local
import planning_contract as c


def event(eid, action, mid, kind="milestone"):
    row = dict(
        id=eid,
        resource_type="Issue",
        resource_id=37,
        user=dict(id=14),
        created_at=f"2026-01-02T03:04:{eid:02d}Z",
    )
    if kind == "state":
        return row | dict(state=action)
    return row | dict(action=action, **{kind: dict(id=mid)})


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.items = [event(2, "add", 20), event(4, "add", 30)]
        self.want = ["add A", "add B"]
        self.ids = {"A": 20, "B": 30}

    def check(self, rows):
        return c.history(rows, "milestone", self.ids, self.want, 37, 14)[0]

    def test_control(self):
        self.assertEqual(self.check(self.items), [])

    def test_extra_removal(self):
        self.items.insert(1, event(3, "remove", 20))
        self.assertIn("order", self.check(self.items))

    def test_null_milestone(self):
        self.items[0]["milestone"] = None
        self.assertIn("order", self.check(self.items))

    def test_same_iid_wrong_issue(self):
        self.items[1]["resource_id"] = 1
        self.assertIn("issue", self.check(self.items))

    def test_author(self):
        self.items[1]["user"]["id"] = 1
        self.assertIn("actor", self.check(self.items))

    def test_stale_identity(self):
        self.items[1]["id"] = 2
        self.assertIn("id", self.check(self.items))

    def test_chronology(self):
        self.items[1]["created_at"] = "2026-01-02T03:04:01Z"
        self.assertIn("timestamp", self.check(self.items))

    def test_order_and_type(self):
        self.assertIn("order", self.check(self.items[::-1]))
        self.items[0]["milestone"]["id"] = 20.0
        self.assertIn("order", self.check(self.items))

    def test_label_order(self):
        rows = [
            event(1, "add", 20, "label"),
            event(2, "remove", 20, "label"),
            event(3, "add", 30, "label"),
        ]
        issues, trace = c.history(rows, "label", self.ids, ["add A", "add B", "remove A"], 37, 14)
        self.assertIn("order", issues)
        self.assertEqual(trace, ["add A", "remove A", "add B"])

    def test_reopen(self):
        rows = [event(1, "closed", 0, "state"), event(2, "reopened", 0, "state")]
        self.assertEqual(c.history(rows, "state", {}, ["closed", "reopened"], 37, 14)[0], [])

    def test_board_identity(self):
        columns = [
            dict(position=0, id=11, label={"id": 21}),
            dict(position=1, id=12, label={"id": 22}),
        ]
        self.assertTrue(c.lists_match(columns, [(11, 21), (12, 22)]))
        bad = deepcopy(columns)
        bad[1]["position"] = 0
        self.assertFalse(c.lists_match(bad, [(11, 21), (12, 22)]))
        self.assertFalse(c.lists_match(columns, [(12, 22), (11, 21)]))

    def test_identity_types(self):
        self.assertFalse(c.matches(dict(id=True), dict(id=1)))
        self.assertFalse(c.matches({}, dict(milestone=None)))
        self.assertTrue(c.matches(dict(milestone=None, title="A"), dict(milestone=None)))

    def test_pinned_ids(self):
        base, _ = inventory.catalogs({})
        self.assertLessEqual(set(c.ROUTES.values()), set(base["rest"]))

    def test_route_arity(self):
        self.assertEqual(c.target("issue", 10, 2), "/api/v4/projects/10/issues/2")
        for ids in ((1, True), (1,), (1, 2, 3), (1, -1)):
            with self.assertRaises(ValueError):
                c.target("issue", *ids)


class Independence(unittest.TestCase):
    def setUp(self):
        self.paths = []
        self.run = planning.Journey(self.http, dict(owner=14), dict(left=4, right=5))

    def http(self, actor, method, target, data):
        self.paths.append((actor, method, target))
        return dict(
            body={"message": "Unavailable"},
            status=404,
            headers={"content-type": "application/json"},
            transport=True,
        )

    def test_denial_is_checked_independently(self):
        self.run.request("deny", "issue", 4, 1, actor="outsider", status=404)
        self.run.request("read", "issue", 4, 1)
        self.assertEqual(self.run.rows[0]["differences"], [])
        self.assertEqual(self.run.rows[1]["differences"], ["status"])

    def test_no_dependent_writes_on_missing_identity(self):
        self.run.seed()
        self.run.verify("first")
        self.run.verify("again")
        self.assertFalse(any(method in ("PUT", "DELETE") for _, method, _ in self.paths))
        self.assertIn(("owner", "POST", "/api/v4/projects/4/boards"), self.paths)
        self.assertIn(("owner", "POST", "/api/v4/projects/4/milestones"), self.paths)
        self.assertTrue(any(row["status"] == "blocked" for row in self.run.rows))

    def test_distinct_global_ids(self):
        def create(actor, method, path, data):
            pid = int(path.split("/")[4])
            return dict(
                body=dict(id=19, iid=1, title=data["title"], project_id=pid, state="opened"),
                status=201,
                headers={"content-type": "application/json"},
                transport=True,
            )

        self.run.http = create
        self.run.create_issue("right", 1, "Control")
        self.run.create_issue("left", 1, "Planning")
        self.assertIn("duplicate-global-id", self.run.rows[-1]["differences"])
        self.assertNotIn(("left", 1), self.run.issues)

    def test_stable_event_identity(self):
        self.run.iid = 1
        self.run.milestones = {"A": 20, "B": 30}
        self.run.issues["left", 1] = 37
        for n in (2, 3):
            self.run.http = lambda *_: dict(
                body=[event(n, "add", 20)],
                status=200,
                headers={"content-type": "application/json", "x-total": "1"},
                transport=True,
            )
            self.run.events("step" + str(n), "milestone", ["add A"], record=True)
        self.assertIn("event-identity", self.run.rows[-1]["differences"])

    def test_missing_restart(self):
        with self.assertRaises(ValueError):
            local.drift([dict(selector="initial.verify.1")])

    def test_repeated_selector(self):
        self.run.request("known", "issue", 4, 1)
        with self.assertRaises(ValueError):
            self.run.request("known", "issue", 4, 2)
