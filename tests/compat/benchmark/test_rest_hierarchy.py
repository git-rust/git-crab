"""Offline checks for private group hierarchy, shared projects and evidence replay."""

from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

import ledger
import rest
import rest_hierarchy as tree
import rest_hierarchy_fixture as fixture
import rest_tag_bindings as bindings

BASE = "http://127.0.0.1:24210"
ORIGIN = SimpleNamespace(base=BASE)
STAMP = "2026-01-01T04:05:06Z"
LATER = "2026-01-01T04:05:07Z"
MEDIA = {"content-type": "application/json"}
IDS = dict(root=15, alpha=20, leaf=23, zulu=27, vault=31,
           direct=11, nested=12, deep=14, sibling=16, other=17, loan=18, extra=19)
ACTORS = dict(owner=3, developer=6, reporter=7, maintainer=8, outsider=9)
CREDENTIALS = {role: role for role in tree.ROLES}
ROWS = {key: fixture.group(key, IDS, BASE, STAMP, 50) for key in fixture.GROUPS}
ROWS.update({key: fixture.project(key, IDS, BASE, STAMP, LATER) for key in fixture.PROJECTS})
PLAN = list(tree.requests(False))


def request(route, step="root", role="reporter"):
    req, = (r for r in PLAN if (r["id"], r["step"], r["role"]) == (route, step, role))
    return req


def details():
    rows = {"/user": dict(id=6, username=fixture.DEVELOPER)}
    for key in fixture.GROUPS:
        path = f"/groups/{IDS[key]}"
        rows[path] = dict(ROWS[key], shared_with_groups=[])
        roles = {"owner": 50, "maintainer": 40} if key == "vault" else {"owner": 50, "developer": 30, "reporter": 20}
        rows[path+"/members/all"] = [dict(id=ACTORS[k], access_level=v) for k, v in roles.items()]
    for key in fixture.PROJECTS:
        path = f"/projects/{IDS[key]}"
        shares = []
        if key in ("loan", "extra"):
            shares = [dict(group_id=15, group_full_path="t02-hierarchy", group_name="Primary",
                           group_access_level=20, expires_at=None)]
            rows[path+"/members/all/6"] = dict(id=6, access_level=20)
        rows[path] = dict(ROWS[key], shared_with_groups=shares)
    return deepcopy(rows)


def controls(rows):
    def api(origin, actor, path):
        return rows[path]

    return fixture.controls(api, ORIGIN, CREDENTIALS, IDS, ACTORS)


def headers(req, local=False):
    if req["expected"] != 200:
        return MEDIA
    params = {} if local or req["id"] == tree.GROUPS else {"id": tree.address(req, IDS)}
    fields = tree.pages.page_fields(req["page"], len(req["visible"]), per_page=req["size"], **req["query"], **params)
    path = BASE + tree.target(req, IDS).partition("?")[0]
    links = fields.pop("/headers/link")
    if local and req["page"] > int(fields["/headers/x-total-pages"]):
        links.pop("prev")
        fields["/headers/x-prev-page"] = ""
    link = ", ".join(f'<{path}?{urlencode(query)}>; rel="{rel}"' for rel, query in links.items())
    return dict(MEDIA, link=link, **{k[9:]: v for k, v in fields.items() if k.startswith("/headers/")})


def inspect(req, data, fields=None, code=None):
    raw = data if isinstance(data, bytes) else ledger.encode(data)
    return tree.inspect(req, code or req["expected"], fields if fields is not None else headers(req),
                        raw, BASE, IDS, ROWS)


def capture():
    rows = []
    for req in PLAN:
        checked = True if req["expected"] == 200 else None
        rows.append(tree.project(req, req["expected"], True, [], True, checked, checked, checked,
                                 None if checked else True))
    return dict(mode=tree.MODE, format_version=1, stage="finished", outcome="local_match",
                routes=list(tree.ROUTES), request_plan_sha256=tree.digest(), ce_sha=ledger.CE,
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS), source_sha_declared="a"*40,
                binary_sha256="b"*64, driver_sha="c"*40, driver_dirty=False, postgres="17.12", commit="d"*40,
                initial=rows, reloaded=deepcopy(rows), unchanged=True)


def replay(data, **options):
    return bindings.replay(data, "a"*40, "b"*64, "c"*40, hierarchy_scope=True, **options)


class Hierarchy(TestCase):
    def test_numeric_encoded_and_missing_group(self):
        self.assertEqual(tree.target(request(tree.SUBGROUPS), IDS),
                         "/api/v4/groups/15/subgroups?page=1&per_page=20&order_by=id&sort=asc")
        self.assertEqual(tree.target(request(tree.PROJECTS, "child-projects"), IDS),
                         "/api/v4/groups/t02-hierarchy%2Falpha/projects?page=1&per_page=20"
                         "&order_by=id&sort=asc&simple=true&include_subgroups=true")
        self.assertIn("/2147483647/projects/shared?", tree.target(request(tree.SHARED, "missing", "owner"), IDS))

    def test_roles_see_different_trees(self):
        for role, expected in (("owner", [15, 20, 23, 27, 31]), ("developer", [15, 20, 23, 27]),
                               ("reporter", [15, 20, 23, 27]), ("maintainer", [31]),
                               ("outsider", []), ("anonymous", [])):
            req = request(tree.GROUPS, "all", role)
            rows = tree.expected_rows(req, ROWS)
            self.assertEqual([r["id"] for r in rows], expected)
            self.assertTrue(inspect(req, rows)["selection_ok"])
            self.assertFalse(inspect(req, [*rows, ROWS["vault"]])["selection_ok"])
        self.assertEqual(request(tree.PROJECTS, "vault", "maintainer")["expected"], 200)
        self.assertEqual(request(tree.PROJECTS, "vault", "reporter")["expected"], 404)
        self.assertEqual(request(tree.PROJECTS, role="maintainer")["expected"], 404)
        self.assertEqual(request(tree.GROUPS, "owned", "developer")["visible"], [])

    def test_direct_children_and_descendants_are_distinct(self):
        req = request(tree.SUBGROUPS)
        children = [dict(ROWS[key], access_level=20) for key in ("alpha", "zulu")]
        nested = [children[0], dict(ROWS["leaf"], access_level=20), children[1]]
        self.assertTrue(inspect(req, children)["selection_ok"])
        self.assertFalse(inspect(req, nested)["selection_ok"])
        self.assertFalse(inspect(request(tree.DESCENDANTS), children)["selection_ok"])
        self.assertTrue(inspect(request(tree.DESCENDANTS), nested)["selection_ok"])
        self.assertFalse(inspect(request(tree.SUBGROUPS, "no-grandchild"), nested[1:2])["selection_ok"])
        self.assertTrue(inspect(request(tree.DESCENDANTS, "grandchild"), nested[1:2])["selection_ok"])

    def test_controls_are_independent_of_all_five_list_routes(self):
        self.assertEqual(controls(details()), ROWS)
        for path, change in (("/groups/20", dict(parent_id=None)), ("/groups/23", dict(full_path="leaf")),
                             ("/groups/27", dict(visibility="public")), ("/user", dict(is_admin=True)),
                             ("/projects/18/members/all/6", dict(access_level=30)),
                             ("/projects/18", dict(shared_with_groups=[])),
                             ("/projects/17", dict(shared_with_groups=[{}])),
                             ("/projects/14", dict(last_activity_at="2024-01-01T00:00:00Z"))):
            rows = details()
            rows[path].update(change)
            with self.subTest(path=path), self.assertRaises(ValueError):
                controls(rows)
        rows = details()
        rows["/groups/23/members/all"].append(dict(id=9, access_level=20))
        with self.assertRaises(ValueError):
            controls(rows)

    def test_downgrade_and_revocation_need_both_readbacks(self):
        changed = dict(id=9, access_level=20)

        def run(grant, visible, deleted):
            grants = iter((30, grant))
            levels = iter((30, visible))

            def api(origin, actor, path, payload=None):
                self.assertEqual(origin, ORIGIN)
                if payload is not None:
                    self.assertEqual((actor, path), ("owner", f"/groups/{IDS['root']}/members"))
                    self.assertEqual(payload, dict(user_id=9, access_level=30))
                    return dict(id=9, access_level=30)
                if actor == "owner":
                    self.assertEqual(path, "/groups/23/members/all/9")
                    return dict(id=9, access_level=next(grants))
                self.assertEqual((actor, path), ("outsider", "/groups/23"))
                return dict(id=23, access_level=next(levels), full_path="t02-hierarchy/alpha/leaf")

            with patch.object(fixture, "exchange", side_effect=[(200, {}, ledger.encode(changed)), (deleted, {}, b"")]):
                fixture.change_membership(api, ORIGIN, CREDENTIALS, 9, IDS)

        run(20, 20, 204)
        for triple in ((30, 20, 204), (20, 30, 204), (20, 20, 404)):
            with self.assertRaises(ValueError):
                run(*triple)

    def test_group_level_identity_and_type(self):
        req = request(tree.DESCENDANTS, "page-2", "developer")
        row = dict(ROWS["leaf"], access_level=30)
        self.assertEqual(inspect(req, [row])["differences"], ["body", "fields"])
        for change in (dict(id=True), dict(id=20), dict(parent_id=15), dict(visibility="internal"),
                       dict(full_name="West / Nested"), dict(access_level=20), dict(archived=0),
                       dict(created_at=LATER), dict(path="alpha"), dict(unexpected="value")):
            self.assertFalse(inspect(req, [dict(row, **change)])["selection_ok"])

    def test_shared_direct_and_nested_projects(self):
        for route, step, names in ((tree.PROJECTS, "root", ["direct", "loan", "extra"]),
                                   (tree.PROJECTS, "no-shares", ["direct"]),
                                   (tree.PROJECTS, "nested", ["direct", "nested", "deep", "sibling"]),
                                   (tree.PROJECTS, "filtered", ["deep", "sibling"]),
                                   (tree.SHARED, "root", ["loan", "extra"]),
                                   (tree.SHARED, "last-share", ["extra"]), (tree.SHARED, "branch", [])):
            req = request(route, step)
            rows = [ROWS[k] for k in names]
            self.assertEqual(inspect(req, rows)["differences"], [])
            self.assertFalse(inspect(req, [*rows, ROWS["other"]])["selection_ok"])
        self.assertFalse(inspect(request(tree.SHARED), [ROWS["extra"], ROWS["loan"]])["selection_ok"])

    def test_repeated_project_name_cannot_replace_the_right_namespace(self):
        req = request(tree.PROJECTS, "no-shares")
        row = ROWS["direct"]
        for change in (dict(id=True), dict(namespace=ROWS["sibling"]["namespace"]), dict(visibility="public"),
                       dict(path_with_namespace="t02-vault/sample"), dict(readme_url="unexpected"),
                       dict(forks_count=False), dict(http_url_to_repo="elsewhere"), dict(last_activity_at=STAMP)):
            self.assertFalse(inspect(req, [dict(row, **change)])["selection_ok"])
        for data in ([ROWS["other"]], [row, row], [], None, {}, b'[{"id":11,"id":11}]', b"bad"):
            self.assertFalse(inspect(req, data)["selection_ok"])

    def test_traversal_and_exhaustion_on_every_route(self):
        for route in tree.ROUTES:
            pages = [r for r in PLAN if r["id"] == route and r["role"] == "reporter" and r["step"].startswith("page-")]
            self.assertEqual([k for req in pages for k in tree.selected(req)], pages[0]["visible"])
            self.assertEqual(tree.selected(pages[-1]), [])
            last = pages[-1]
            result = inspect(last, [], headers(last, local=True))
            self.assertEqual(result["differences"], ["link", "x-prev-page"])
            self.assertTrue(result["navigation_ok"])
            self.assertFalse(inspect(last, [ROWS["direct"]])["selection_ok"])

    def test_links_keep_all_filters_origin_parent_and_relation(self):
        req = request(tree.PROJECTS, "filtered")
        rows = tree.expected_rows(req, ROWS)
        local = headers(req, local=True)
        self.assertEqual(inspect(req, rows, local)["differences"], ["link"])
        link = local["link"]
        for wrong in (link.replace(BASE, BASE+"0"), link.replace("15/", "20/"), link.replace("sample", "other"),
                      link.replace("true", "false"), link.replace("page=1", "page=2"),
                      link.replace("simple=true", "simple=true&page=1"), link+","+link, None):
            self.assertFalse(inspect(req, rows, dict(local, link=wrong))["navigation_ok"])
        for key in ("x-total", "x-page", "x-prev-page", "x-total-pages", "x-per-page", "x-next-page", "location"):
            self.assertFalse(inspect(req, rows, local | {key: "17"})["navigation_ok"])

    def test_denials_are_exact_without_data_or_navigation(self):
        for role in ("maintainer", "outsider", "anonymous"):
            req = request(tree.SUBGROUPS, role=role)
            self.assertEqual(inspect(req, {"message": "404 Group Not Found"})["differences"], [])
            for data in ([], {"message": "Not found"}, dict(tree.NOT_FOUND, projects=[]), b'{"message":false}'):
                self.assertFalse(inspect(req, data)["error_ok"])
            self.assertIn("status", inspect(req, [], code=200)["differences"])
            self.assertIn("link", inspect(req, tree.NOT_FOUND, dict(MEDIA, link="elsewhere"))["differences"])

    def test_distinguish_candidate_and_ce_validation_errors(self):
        for step in ("zero", "malformed"):
            req = request(tree.SHARED, step, "owner")
            expected = {"error": tree.branches.INVALID[step][1]}
            self.assertEqual(inspect(req, expected)["differences"], [])
            self.assertEqual(inspect(req, {"message": tree.LOCAL_ERRORS[step]})["differences"], ["body"])
            self.assertFalse(inspect(req, dict(expected, id=1))["error_ok"])
            self.assertFalse(inspect(req, expected, {"content-type": "application/json; charset=utf-8, text/html"})["media_ok"])

    def test_changed_control_after_reads_blocks_the_batch(self):
        def exchange(origin, actor, method, path, payload):
            return 404, MEDIA, ledger.encode(tree.NOT_FOUND)

        altered = deepcopy(ROWS)
        altered["leaf"]["created_at"] = LATER
        with patch.object(fixture, "controls", side_effect=[ROWS, altered]), patch.object(
                tree.client, "resource_exchange", side_effect=exchange), self.assertRaisesRegex(ValueError, "changed"):
            tree.read(ORIGIN, CREDENTIALS, None, None, api=None, ids=IDS, actors=ACTORS)

    def test_each_local_difference_remains_in_the_draft(self):
        data = capture()
        rows = []
        for req in PLAN:
            if req["expected"] == 200:
                payload = tree.expected_rows(req, ROWS)
            elif req["expected"] == 400:
                payload = {"message": tree.LOCAL_ERRORS[req["step"]]}
            else:
                payload = tree.NOT_FOUND
            rows.append(inspect(req, payload, headers(req, local=True)))
        data.update(initial=rows, reloaded=deepcopy(rows), outcome="difference")
        tree.require_reads(data)
        _, links = replay(data)
        self.assertEqual(len([r for r in links if r["differences"]]), 300)
        self.assertEqual(set(bindings.route_gaps(links)), set(tree.ROUTES))
        for key in ("link", "fields", "x-prev-page", "body"):
            self.assertTrue(any(key in row["differences"] for row in links))

    def test_complete_replay_and_unbound_only(self):
        data = capture()
        tree.require_reads(data)
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (30, 406, 2436))
        for route, slug in tree.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W02", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch = bindings.bind(row, group, route)
            self.assertEqual(patch["roles"], sorted(tree.ROLES))
            for source, chosen in ((row | patch, group), (row, group[:-1]), (row | {"domain": "W03"}, group)):
                with self.assertRaises(ValueError):
                    bindings.bind(source, chosen, route)

    def test_one_role_gap_survives_rollup_and_cannot_bind(self):
        data = capture()
        req = request(tree.SHARED, "last-share", "developer")
        data["reloaded"][PLAN.index(req)] = inspect(req, [ROWS["loan"]])
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(bindings.route_gaps(links),
                         {tree.SHARED: {"reloaded": {"t02.tree.shared.developer": ["reloaded.last-share"]}}})
        with self.assertRaises(ValueError):
            tree.require_reads(data)
        data.update(unchanged=True, initial=deepcopy(data["reloaded"]))
        replay(data)
        with self.assertRaises(ValueError):
            tree.require_reads(data)

    def test_negative_only_bad_links_or_changed_envelopes_cannot_bind(self):
        for req, response in ((request(tree.SUBGROUPS), inspect(request(tree.SUBGROUPS), tree.NOT_FOUND, code=404)),
                              (request(tree.PROJECTS), inspect(request(tree.PROJECTS), tree.expected_rows(
                                  request(tree.PROJECTS), ROWS), MEDIA)),
                              (request(tree.GROUPS, "all", "outsider"), inspect(
                                  request(tree.GROUPS, "all", "outsider"), [ROWS["root"]])),
                              (request(tree.SHARED, role="anonymous"), inspect(
                                  request(tree.SHARED, role="anonymous"), dict(tree.NOT_FOUND, id=4)))):
            data = capture()
            for phase in ("initial", "reloaded"):
                data[phase][PLAN.index(req)] = response
            data["outcome"] = "difference"
            replay(data)
            with self.assertRaises(ValueError):
                tree.require_reads(data)

    def test_pins_and_role_preservation(self):
        self.assertEqual(tree.digest(), bindings.HIERARCHY)
        with patch.object(rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            tree.check_ce(None)
        data = capture()
        for change in (dict(request_plan_sha256="1"*64), dict(ce_sha="1"*40), dict(driver_dirty=True),
                       dict(routes=list(tree.ROUTES)[:-1]), dict(paired=True), dict(behavioral_passes=1)):
            with self.assertRaises(ValueError):
                replay(data | change)
        with self.assertRaises(ValueError):
            replay(data, board_scope=True)
        with patch.object(fixture, "SHARE", 40), self.assertRaises(ValueError):
            replay(data)

    def test_forged_verdicts_selectors_and_missing_calls(self):
        data = capture()
        for change in (dict(selection_ok=1), dict(navigation_ok=False), dict(fields_ok=1),
                       dict(step="other"), dict(role="anonymous"), dict(status=True),
                       dict(headers=["x-total"]), dict(error_ok=False), dict(raw={}), dict(body_ok=False)):
            bad = deepcopy(data)
            bad["initial"][0].update(change)
            with self.assertRaises(ValueError):
                replay(bad)
        for phase in ("initial", "reloaded"):
            bad = deepcopy(data)
            bad[phase].pop()
            with self.assertRaises(ValueError):
                replay(bad)
