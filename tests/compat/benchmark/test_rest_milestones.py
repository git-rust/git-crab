"""Offline controls for the T02 milestone route and lifecycle checks."""
from copy import deepcopy
import unittest

import ledger
import rest_milestones as m
import rest_tag_bindings as review


BASE = "http://127.0.0.1:3020"
IDS = dict(group=9, project=18)
HANDLES = {key: dict(id=30+i, iid=1+i) for i, key in enumerate(m.DATES)}
TIME = "2026-01-01T00:00:00Z"


def request(kind, action, step, role="reporter"):
    row, = (r for r in m.requests(False) if (r["kind"], r["action"], r["step"], r["role"])
            == (kind, action, step, role))
    return row


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=m.digest(),
                routes=list(m.ROUTES), mode=m.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for r in m.requests(phase == "reloaded"):
            check = r["expected"] in (200, 201) and r["action"] in ("list", "show", "create", "edit")
            rows.append(m.project(r, r["expected"], True, [], True, True if check else None))
    return data


def replay(data, **kw):
    return review.replay(data, "3"*40, "4"*64, "2"*40, milestone_scope=True, **kw)


def milestone(ref="project"):
    project = ref.startswith("project")
    row = dict(m.create(ref), **HANDLES[ref], expired=False, created_at=TIME, updated_at=TIME,
               state="closed" if ref.endswith("-late") else "active")
    if ref in m.KINDS:
        row["description"] = "Edited"
    if ref == "move":
        row.update(id=220, iid=40)
    row["project_id" if project else "group_id"] = IDS["project" if project else "group"]
    path = m.PATH if project else "groups/"+m.GROUP
    row["web_url"] = f"{BASE}/{path}/-/milestones/{row['iid']}"
    return row


def valid(req, body, handles=HANDLES):
    return m.valid(req, ledger.encode(body), IDS, handles, BASE)


class Milestones(unittest.TestCase):
    def test_route_set_does_not_replace_planning_cases(self):
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (52, 187))
        self.assertEqual(len(m.ROUTES), 13)
        for verb in ("POST", "DELETE"):
            self.assertFalse(any(k.startswith(verb+" /projects") and not k.endswith("/promote") for k in m.ROUTES))
        self.assertEqual({row["route"] for row in links}, m.ROUTES.keys())
        self.assertEqual(sum(row["phase"] == "reloaded" for row in links), 77)
        self.assertEqual({r["role"] for r in cases}, {"owner", "reporter", "guest", "outsider", "anonymous"})

    def test_cases_bind_each_role_to_its_actual_domain(self):
        cases, _ = replay(capture())
        for route, slug in m.ROUTES.items():
            domain = "W05" if route.endswith("/merge_requests") else "W04"
            row = dict(id=route, kind="rest", domain=domain, suite="T02", route_catalog=review.rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            group = [case for case in cases if case["case_id"].startswith("t02."+slug+".")]
            self.assertEqual({case["domain"] for case in group}, {domain})
            patch = review.bind(deepcopy(row), group, route)
            self.assertEqual(patch["roles"], sorted(c["role"] for c in group))
            with self.assertRaises(ValueError):
                review.bind(deepcopy(row), group[:-1], route)

    def test_encoded_path_keeps_global_id(self):
        req = request("project", "show", "project")
        self.assertEqual(m.target(req, IDS, HANDLES),
                         ("GET", "/api/v4/projects/t02-milestones%2Fsample/milestones/30"))

    def test_entity_checks_scope_state_dates_url_and_types(self):
        req = request("project", "show", "project")
        row = milestone()
        self.assertTrue(valid(req, row)[0])
        for change in (dict(project_id=True), dict(iid=True), dict(id=1), dict(group_id=None),
                       dict(start_date=None), dict(expired=0), dict(state="closed"), dict(updated_at="yesterday"),
                       dict(description="Initial"), dict(web_url="http://invalid/")):
            self.assertFalse(valid(req, row | change)[0])

    def test_date_only_wire_values_and_datetime_schema_are_separate(self):
        req = request("group", "show", "group")
        row = milestone("group")
        self.assertEqual(valid(req, row), (True, False))
        self.assertEqual(valid(req, dict(row, start_date=TIME, due_date=TIME)), (False, True))
        self.assertTrue(m.schema(dict(row, start_date=None, due_date=None)))
        self.assertFalse(m.schema(dict(row, start_date=None, due_date=None, extra=False)))

    def test_filters_apply_before_pagination(self):
        first = request("project", "list", "inherited-2")
        self.assertTrue(valid(first, [milestone("group")])[0])
        self.assertFalse(valid(first, [milestone("project-late")])[0])
        closed = request("project", "list", "closed-1")
        self.assertTrue(valid(closed, [milestone("project-late")])[0])
        self.assertFalse(valid(closed, [milestone()])[0])
        final = request("project", "list", "closed-2")
        self.assertEqual(valid(final, []), (True, True))
        self.assertFalse(valid(final, [milestone()])[0])

    def test_promotion_requires_a_new_group_identity(self):
        req = request("group", "list", "dates-3")
        row = milestone("move")
        handles = dict(HANDLES)
        self.assertTrue(valid(req, [row], handles)[0])
        self.assertFalse(valid(req, [dict(row, id=221)], handles)[0])
        for old in HANDLES.values():
            self.assertFalse(valid(req, [dict(row, id=old["id"])])[0])

    def test_related_work_requires_both_ids_and_correct_milestone(self):
        for kind in m.KINDS:
            for name in m.CHILDREN:
                req = request(kind, name, kind)
                ids = dict(project_id=18, id=5, iid=1, title=kind+" "+name, state="opened")
                handles = HANDLES | {(kind, name): ids}
                row = dict(ids, milestone=milestone(kind))
                self.assertEqual(valid(req, [row], handles), (True, None))
                for bad in ([], [row, row], [dict(row, iid=True)], [dict(row, project_id=9)],
                            [dict(row, milestone=milestone(kind+"-late"))]):
                    self.assertFalse(valid(req, bad, handles)[0])

    def test_identity_not_reused(self):
        for row in (dict(id=True, iid=1), dict(id=30, iid=10), dict(id=400, iid=0), dict(id=21)):
            with self.assertRaises(ValueError):
                m.remember(dict(HANDLES), "another", ledger.encode(row))

    def test_invalid_input_requires_the_right_error(self):
        req = request("project", "edit", "bad-state", "owner")
        self.assertTrue(valid(req, dict(error="state_event invalid"))[0])
        self.assertFalse(valid(req, dict(error="title missing"))[0])
        self.assertFalse(valid(req, dict(message="state_event invalid"))[0])
        self.assertEqual(m.valid(req, b"broken", IDS, HANDLES, BASE), (False, None))

    def test_maintain_empty_delete_and_numeric_promotion(self):
        req = request("group", "delete", "delete", "owner")
        self.assertEqual(m.valid(req, b"", IDS, HANDLES, BASE), (True, None))
        self.assertFalse(valid(req, {})[0])
        req = request("project", "promote", "move", "owner")
        self.assertTrue(valid(req, 200)[0])
        self.assertFalse(valid(req, 200.0)[0])

    def test_schema_difference_survives_review(self):
        data = capture()
        data["initial"][0].update(schema_ok=False, differences=["schema"])
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(links[0]["differences"], ["schema"])
        data["initial"][0]["schema_ok"] = 0
        with self.assertRaises(ValueError):
            replay(data)

    def test_denied_role_cannot_be_hidden_in_a_successful_schedule(self):
        data = capture()
        reqs = list(m.requests(False))
        i = next(i for i, r in enumerate(reqs) if r["role"] == "guest")
        data["initial"][i] = m.project(reqs[i], 200, True, [], False, None)
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(links[i]["differences"], ["status", "body"])

    def test_changed_replay_or_request_plan_is_rejected(self):
        data = capture()
        for options in (dict(label_scope=True), dict(badge_scope=True)):
            with self.assertRaises(ValueError):
                replay(data, **options)
        for edit in (dict(request_plan_sha256=review.LABELS), dict(reloaded=data["reloaded"][1:]),
                     dict(routes=data["routes"][::-1]), dict(paired=True)):
            with self.assertRaises(ValueError):
                replay(data | edit)
        data["initial"][0]["raw"] = "private"
        with self.assertRaises(ValueError):
            replay(data)
