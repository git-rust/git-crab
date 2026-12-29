"""Badge lifecycle controls on independent group and project identities."""
from copy import deepcopy
from unittest.mock import patch
import unittest
from urllib.parse import urlencode

import ledger
import rest_badges as badges
import rest_tag_bindings as review

IDS = {"group": 71, "project": 45}
HANDLES = {"group": 1, "project": 2, "group-temp": 3, "project-temp": 4}


def request(kind, action, step):
    return next(r for r in badges.requests(False) if (r["kind"], r["action"], r["step"]) == (kind, action, step))


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=badges.digest(),
                routes=list(badges.ROUTES), mode=badges.MODE)
    for phase in ("initial", "reloaded"):
        data[phase] = [badges.project(req, req["expected"], True, [], True)
                       for req in badges.requests(phase == "reloaded")]
    return data


def replay(data):
    return review.replay(data, "3"*40, "4"*64, "2"*40, badge_scope=True)


class BadgeContract(unittest.TestCase):
    def test_exact_methods_and_two_independent_addresses(self):
        for kind, address in (("project", "t02-badges%2Fsample"), ("group", "t02-badges")):
            req = request(kind, "show", "path")
            self.assertEqual(badges.target(req, IDS, HANDLES),
                             ("GET", f"/api/v4/{kind}s/{address}/badges/{HANDLES[kind]}"))
        for action, method in (("edit", "PUT"), ("delete", "DELETE")):
            self.assertEqual(badges.target(request("project", action, "inherited"), IDS, HANDLES),
                             (method, "/api/v4/projects/45/badges/1"))

    def test_create_and_retry_use_the_scoped_identity(self):
        for kind in badges.KINDS:
            entity = badges.entity(45, "Build "+kind, kind, HANDLES[kind])
            for step in ("rename", "retry"):
                req = request(kind, "edit", step)
                self.assertTrue(badges.valid(req, ledger.encode(entity), 45, HANDLES))
                for change in (dict(kind="invalid"), dict(name="Old"), dict(id=True), dict(id=3)):
                    self.assertFalse(badges.valid(req, ledger.encode(entity | change), 45, HANDLES))

    def test_preview_without_identity_and_with_both_placeholders(self):
        req = request("group", "preview", "preview")
        url = badges.target(req, IDS, HANDLES)[1]
        self.assertIn("%25%7Bproject_path%7D", url)
        row = dict(name=None, link_url="https://example.invalid/%{project_path}/details",
                   image_url="https://example.invalid/%{project_id}/badge.svg",
                   rendered_link_url="https://example.invalid/t02-badges/sample/details",
                   rendered_image_url="https://example.invalid/45/badge.svg")
        self.assertTrue(badges.valid(req, ledger.encode(row), 45, HANDLES))
        for change in (dict(id=1), dict(kind="group"), dict(name=""), dict(rendered_image_url=row["image_url"]),
                       dict(rendered_link_url="https://example.invalid/sample/details")):
            self.assertFalse(badges.valid(req, ledger.encode(row | change), 45, HANDLES))

    def test_inherited_order_and_filter_before_pagination(self):
        group = badges.entity(45, "Build group", "group", 1)
        project = badges.entity(45, "Build project", "project", 2)
        for step, expected in (("page-1", [group]), ("page-2", [project]), ("filter", [project]),
                               ("case", []), ("old", []), ("inherited", [group])):
            req = request("project", "list", step)
            self.assertTrue(badges.valid(req, ledger.encode(expected), 45, HANDLES))
            self.assertFalse(badges.valid(req, ledger.encode([group, project]), 45, HANDLES))
            if expected:
                self.assertFalse(badges.valid(req, ledger.encode([group if expected == [project] else project]), 45, HANDLES))

    def test_headers_require_canonical_parameters_and_totals(self):
        req = request("project", "list", "filter")
        path = badges.target(req, IDS, HANDLES)[1]
        base = "http://127.0.0.1:9201"
        params = dict(page=1, per_page=1, id=45, name="Build project")
        url = base + path.partition("?")[0] + "?" + urlencode(params)
        link = f'<{url}>; rel="first", <{url}>; rel="last"'
        good = {"x-per-page": "1", "x-page": "1", "x-prev-page": "", "x-next-page": "",
                "x-total": "1", "x-total-pages": "1", "link": link}
        self.assertEqual(badges.pagination(req, good, base, path, IDS), [])
        for bad in (link.replace("id=45&", ""), link.replace("Build", "build"),
                    link.replace("9201", "9202"), link + ", " + link):
            self.assertEqual(badges.pagination(req, good | {"link": bad}, base, path, IDS), ["link"])
        self.assertEqual(badges.pagination(req, good | {"x-total": "2"}, base, path, IDS), ["x-total"])

    def test_error_envelope_and_empty_delete(self):
        req = request("project", "create", "incomplete")
        self.assertTrue(badges.valid(req, b'{"error":"image_url is missing"}', 45, HANDLES))
        for raw in (b'{"message":"Missing image_url"}', b'{"error":"link_url is missing"}', b"{}", b"bad"):
            self.assertFalse(badges.valid(req, raw, 45, HANDLES))
        req = request("group", "delete", "delete")
        self.assertTrue(badges.valid(req, b"", 45, HANDLES))
        self.assertFalse(badges.valid(req, b"{}", 45, HANDLES))

    def test_malformed_or_reused_handles_stop_the_fixture(self):
        cases = [request("project", "create", k) for k in ("create", "temporary")]
        for row in ({"id": True}, {"id": 0}, {"id": 33}):
            with (patch.object(badges, "requests", return_value=cases),
                  patch.object(badges, "exchange", return_value=(201, {}, ledger.encode(row))),
                  self.assertRaises(ValueError)):
                badges.read(type("Endpoint", (), {"base": "local"})(), {"owner": "synthetic"},
                            None, None, ids=IDS, handles={})

    def test_complete_schedule_and_pin(self):
        self.assertEqual(badges.digest(), review.BADGES)
        data = capture()
        self.assertEqual((len(data["initial"]), len(data["reloaded"])), (57, 33))
        self.assertEqual(data["initial"][-33:], data["reloaded"])
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (34, 90, 540))
        self.assertEqual(len({r["route"] for r in links}), 12)
        self.assertEqual(sum(step["kind"] == "readback" for c in cases for step in c["steps"]), 33)

    def test_single_role_regression_survives_replay(self):
        data = capture()
        row = next(r for r in data["reloaded"] if r["role"] == "reporter" and r["step"] == "path")
        row.update(status=404, body_ok=False, differences=["status", "body"])
        data.update(unchanged=False, outcome="difference")
        cases, links = replay(data)
        failed, = [r for r in links if r["differences"]]
        self.assertEqual(failed["case_id"], "t02.badge.group.show.reporter")
        self.assertEqual((failed["status"], failed["expected"], failed["step"]), (404, 200, "reloaded.path"))
        self.assertEqual(len(cases), 34)
        for change in (dict(unchanged=True), dict(outcome="local_match")):
            with self.assertRaises(ValueError):
                replay(data | change)

    def test_reject_reordered_missing_or_foreign_calls(self):
        data = capture()
        for phase in ("initial", "reloaded"):
            for changed in (data[phase][:-1], data[phase][1:], data[phase][::-1], data[phase]+data[phase][:1]):
                with self.assertRaises(ValueError):
                    replay(data | {phase: changed})
        for key, value in (("mode", "single_engine"), ("request_plan_sha256", "a"*64),
                           ("routes", list(reversed(data["routes"]))), ("driver_dirty", True), ("paired", True)):
            with self.assertRaises(ValueError):
                replay(data | {key: value})

    def test_reject_retyped_or_private_projection(self):
        for change in (dict(status=True), dict(body_ok=1), dict(media_ok=1), dict(role="other"),
                       dict(headers=["link", "link"]), dict(headers=["authorization"]), dict(raw="not allowed"),
                       dict(differences=["status"]), dict(headers=["x-page"])):
            data = capture()
            data["initial"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                replay(data)

    def test_bind_each_route_to_all_its_roles(self):
        cases, _ = replay(capture())
        for route, slug in badges.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W02", suite="T02", route_catalog=review.rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            group = [c for c in cases if c["case_id"].startswith("t02."+slug+".")]
            patch_row = review.bind(deepcopy(row), group, route)
            self.assertEqual(patch_row["roles"], sorted(c["role"] for c in group))
            for changed in (group[1:], group+group[:1], [dict(c, config="other") for c in group]):
                with self.assertRaises(ValueError):
                    review.bind(deepcopy(row), changed, route)
