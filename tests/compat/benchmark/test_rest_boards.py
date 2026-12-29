"""Offline controls for the T02 board, list and restart contract."""
from copy import deepcopy
import unittest

import ledger
import rest_boards as boards
import rest_tag_bindings as binding

IDS = dict(project=2, group=1)
BASE = "http://127.0.0.1:3100"


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=boards.digest(),
                routes=list(boards.ROUTES), mode=boards.MODE)
    for phase in ("initial", "reloaded"):
        data[phase] = [boards.project(req, req["expected"], True, [], True,
                                      True if req["expected"] in (200, 201) else None)
                       for req in boards.requests(phase == "reloaded")]
    return data


def replay(data, **extra):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, board_scope=True, **extra)


class Board(unittest.TestCase):
    def setUp(self):
        self.handles = {"group": 11, "project": 12, "later": 13, "drop": 14}
        self.columns = []
        for offset, ref in enumerate(boards.FINAL):
            self.handles["group", "list", ref] = 31 + offset
            self.handles["group", "label", ref] = 41 + offset
            self.columns.append(dict(id=31 + offset, position=offset, label=dict(id=41 + offset, **boards.label(ref))))
        self.board = dict(id=11, name="Adjusted group", hide_backlog_list=True, hide_closed_list=False,
                          lists=self.columns, project=None)
        self.show = next(r for r in boards.requests(True) if r["kind"] == "group" and r["action"] == "show"
                         and r["role"] == "reporter" and r["expected"] == 200)

    def check(self, req, content):
        return boards.valid(req, ledger.encode(content), IDS, self.handles, BASE)

    def test_board_embeds_ordered_labels_and_visibility(self):
        self.assertEqual(self.check(self.show, self.board), (True, True))
        for fields in (dict(id=12), dict(hide_closed_list=True), dict(name="Original group"),
                       dict(lists=self.columns[::-1]), dict(project={"id": 2})):
            with self.subTest(fields=fields):
                self.assertFalse(self.check(self.show, self.board | fields)[0])

    def test_changed_nested_label_lost_list_or_boolean_position(self):
        for changes in (dict(id=32), dict(position=False), dict(label=None), dict(label=self.columns[-1]["label"])):
            row = deepcopy(self.board)
            row["lists"][0].update(changes)
            self.assertFalse(self.check(self.show, row)[0])
        self.assertEqual(self.check(self.show, self.board | dict(lists=[])), (False, True))

    def test_schema_and_business_checks_are_separate(self):
        self.columns[0]["extra"] = "field"
        self.assertEqual(self.check(self.show, self.board), (True, False))
        for body in (True, None, "ok", {"lists": [None]}):
            self.assertEqual(self.check(self.show, body), (False, False))

    def test_correct_project_path_and_both_identifiers(self):
        req = next(r for r in boards.requests(True) if r["kind"] == "project" and r["action"] == "column"
                   and r["expected"] == 200 and r.get("encoded"))
        self.handles["project", "list", req["ref"]] = 42
        self.assertEqual(boards.target(req, IDS, self.handles),
                         ("GET", "/api/v4/projects/t02-boards%2Fsample/boards/12/lists/42"))

    def test_hidden_or_missing_resource_requires_error_envelope(self):
        req = next(r for r in boards.requests(True) if r["expected"] == 404)
        self.assertEqual(self.check(req, dict(message="404 Not Found")), (True, None))
        for row in ({}, dict(message=""), dict(message="missing", name="group"), []):
            self.assertEqual(self.check(req, row), (False, None))

    def test_last_and_empty_list_pages(self):
        pages = [r for r in boards.requests(True) if r["kind"] == "group" and r["action"] == "columns"
                 and r["role"] == "reporter" and r["expected"] == 200]
        self.assertEqual([r["page"] for r in pages], [1, 2, 3])
        for page, row in zip(pages, [[self.columns[0]], [self.columns[1]], []], strict=True):
            self.assertEqual(self.check(page, row), (True, True))
            self.assertFalse(self.check(page, self.columns)[0])

    def test_no_duplicate_route_case_or_step(self):
        data = capture()
        cases, links = replay(data)
        self.assertEqual(len(boards.ROUTES), 18)
        self.assertEqual({r["route"] for r in links}, set(boards.ROUTES))
        self.assertEqual(len(links), len(data["initial"]) + len(data["reloaded"]))
        self.assertEqual(len(list(ledger.plan_steps(cases))), len(links)*len(ledger.LEGS))
        for c in cases:
            self.assertEqual(c["domain"], "W04")
        self.assertTrue(all(r["id"].startswith("GET ") for r in data["reloaded"]))

    def test_single_guest_divergence_survives_restart_projection(self):
        data = capture()
        row = next(r for r in data["reloaded"] if r["role"] == "guest" and r["status"] == 200)
        row.update(body_ok=False, differences=["body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        gap, = [r for r in links if r["differences"]]
        self.assertEqual((gap["route"], gap["phase"]), (row["id"], "reloaded"))
        self.assertTrue(gap["case_id"].endswith(".guest"))
        self.assertEqual(binding.route_gaps(links), {
            gap["route"]: {"reloaded": {gap["case_id"]: [gap["step"]]}}})

    def test_cannot_relabel_drop_or_omit_a_schema_check(self):
        for change in (dict(schema_ok=None), dict(step="seen"), dict(status=200), dict(headers=["link"])):
            data = capture()
            row = next(r for r in data["initial"] if r["status"] == 201)
            row.update(change)
            with self.assertRaises(ValueError):
                replay(data)

    def test_plan_pin_and_mode(self):
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, label_scope=True)
        data["request_plan_sha256"] = "b"*64
        with self.assertRaises(ValueError):
            replay(data)

    def test_reject_reused_list_ids_even_under_other_parent(self):
        with self.assertRaises(ValueError):
            boards.remember(self.handles, ("project", "list", "red"), 31)
        boards.remember(self.handles, ("project", "label", "red"), 31)
        with self.assertRaises(ValueError):
            boards.remember(self.handles, "extra", True)

    def test_identical_requests_on_every_write_route_include_denials(self):
        writes = [r for r in boards.requests(False) if not r["id"].startswith("GET ")]
        for route in {r["id"] for r in writes}:
            for role, expected in (("guest", 403), ("outsider", 404), ("anonymous", 401)):
                self.assertTrue(any((r["id"], r["role"], r["expected"]) == (route, role, expected)
                                    for r in writes))

    def test_validation_wrappers_are_distinct(self):
        req = next(r for r in boards.requests(False) if r["step"] == "duplicate")
        error = {"error": "Label has already been taken"}
        self.assertEqual(self.check(req, dict(message=error)), (True, None))
        self.assertEqual(self.check(req, error), (False, None))
        req = next(r for r in boards.requests(False) if r["step"] == "missing-name")
        self.assertEqual(self.check(req, dict(error="name is missing")), (True, None))
        self.assertEqual(self.check(req, dict(message="name is missing")), (False, None))

    def test_project_details_require_schema_and_same_clone_target(self):
        when = "2026-01-01T00:00:00Z"
        project = dict(id=2, path="sample", name="sample", name_with_namespace="T / sample",
                       description=None, avatar_url=None, default_branch=None, tag_list=[], topics=[],
                       path_with_namespace=boards.PATH, web_url=BASE+"/"+boards.PATH,
                       http_url_to_repo=BASE+"/"+boards.PATH+".git", star_count=0, forks_count=0,
                       ssh_url_to_repo=f"ssh://git@127.0.0.1:{boards.PUBLIC_SSH}/{boards.PATH}.git",
                       created_at=when, last_activity_at=when)
        row = self.board | dict(project=project, id=13, name="Original later", lists=[], hide_backlog_list=False)
        req = next(r for r in boards.requests(True) if r["step"] == "second")
        self.assertEqual(self.check(req, row), (True, True))
        project["ssh_url_to_repo"] += ".changed"
        self.assertEqual(self.check(req, row), (False, True))
        del project["forks_count"]
        self.assertEqual(self.check(req, row), (False, False))

    def test_previous_w04_routes_keep_their_own_fixture(self):
        route = boards.route("project", "show")
        row = dict(kind="rest", id=route, domain="W04", suite="T02", route_catalog=boards.rest.CAPTURE,
                   disposition="required", exclusion=None, required_legs=list(ledger.LEGS), clients=["rest-v4"],
                   fixture="two-projects", data_states=["private-planning"], roles=["outsider"],
                   scenario_ids=["w04.board.denied"])
        self.assertTrue(boards.existing(row))
        for change in (dict(scenario_ids=["w04.board.create"]), dict(domain="W11"), dict(roles=["owner"]),
                       dict(required_legs=["A"]), dict(fixture="alt"), dict(id=boards.route("group", "show"))):
            with self.assertRaises(ValueError):
                boards.existing(row | change)
        self.assertFalse(boards.existing(dict(fixture=None)))

    def test_supplementary_role_gap_survives_without_a_second_case_binding(self):
        cases, links = replay(capture())
        route = boards.route("project", "column")
        preserved = {route: ["existing"]}
        row = next(r for r in links if r["route"] == route and r["case_id"].endswith(".guest"))
        row["differences"] = ["body"]
        active, mapped, extra = boards.partition(cases, links, preserved)
        self.assertEqual(len(cases), len(active) + len(extra["cases"]))
        self.assertEqual(len(links), len(mapped) + len(extra["selectors"]))
        self.assertNotIn(route, {r["route"] for r in mapped})
        self.assertFalse({r["case_id"] for r in active} & {r["case_id"] for r in extra["cases"]})
        self.assertIn(route, binding.route_gaps(links))
        self.assertIn(row, extra["selectors"])
