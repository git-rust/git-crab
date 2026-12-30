"""Private transfer fixtures, projected differences and proposal replay."""

from collections import Counter
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

import ledger
import rest
import rest_tag_bindings as bindings
import rest_transfer_locations as loc

BASE = "http://127.0.0.1:24210"
ORIGIN = SimpleNamespace(base=BASE)
CREATED = "2026-01-01T04:05:06Z"
ACTORS = dict(owner=11, maintainer=12, reporter=13, outsider=14, developer=15)
TOKENS = {role: role for role in ACTORS} | {"anonymous": ""}
IDS = dict(parent=21, source=22, child=23, delta=24, mu=25, lima=26, nova=27, project=41)
DETAIL = {key: loc.group(key, IDS, BASE, CREATED) for key in loc.GROUPS}
MEDIA = {"content-type": "application/json"}
PLAN = list(loc.requests(False))


def request(route, step, role="owner"):
    req, = (r for r in PLAN if (r["id"], r["step"], r["role"]) == (route, step, role))
    return req


def details():
    rows = {"/user": dict(id=15, username=loc.tree.DEVELOPER)}
    for key, detail in DETAIL.items():
        path = f"/groups/{IDS[key]}"
        rows[path] = dict(detail, shared_with_groups=[])
        grants = {"mu": [(11, 50)], "lima": [(12, 50), (11, 40)], "nova": [(13, 50), (11, 10)]}
        rows[path+"/members/all"] = [dict(id=i, access_level=n) for i, n in grants.get(key, [(11, 50), (15, 30)])]
    rows["/projects/41"] = dict(id=41, path_with_namespace="zulu/sample", visibility="private", shared_with_groups=[])
    rows["/projects/41/members/all"] = [dict(id=15, access_level=30), dict(id=11, access_level=50)]
    for actor, level in ((11, 50), (15, 30)):
        rows[f"/projects/41/members/all/{actor}"] = dict(id=actor, access_level=level)
    return rows


def controls(rows):
    return loc.controls(lambda origin, token, path: rows[path], ORIGIN, TOKENS, IDS, ACTORS)


def reply(req, local=False):
    if req["expected"] != 200:
        status, message = loc.error_response(req, local)
        return status, MEDIA, ledger.encode(dict(message=message))
    headers = loc.pagination(req, IDS, local)
    url = BASE + loc.target(req, IDS).partition("?")[0]
    headers["link"] = ", ".join(f'<{url}?{urlencode(values)}>; rel="{key}"'
                                for key, values in headers["link"].items())
    body = []
    for key in loc.selection(req, local):
        row = loc.public(key, IDS, BASE)
        if local:
            row = DETAIL[key] if req["id"] == loc.GROUP else dict(row, path=loc.GROUPS[key][0])
        body.append(row)
    return 200, headers | MEDIA, ledger.encode(body)


def inspect(req, response):
    return loc.inspect(req, *response, BASE, IDS, DETAIL)


def capture(local=False):
    rows = [inspect(req, reply(req, local)) for req in PLAN]
    return dict(mode=loc.MODE, format_version=1, stage="finished", outcome="difference" if local else "local_match",
                routes=list(loc.ROUTES), request_plan_sha256=loc.digest(), ce_sha=ledger.CE,
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS), source_sha_declared="a"*40,
                binary_sha256="b"*64, driver_sha="c"*40, driver_dirty=False, postgres="17.12", commit="d"*40,
                initial=rows, reloaded=deepcopy(rows), unchanged=True)


def replay(data, **options):
    return bindings.replay(data, "a"*40, "b"*64, "c"*40, location_scope=True, **options)


class Locations(TestCase):
    def test_private_group_tree_roles_and_project_creation(self):
        created = iter(loc.GROUPS)
        grants = []

        def api(origin, token, path, body=None):
            if path == "/user":
                self.assertEqual(token, "developer")
                return details()[path]
            if path == "/groups":
                key = next(created)
                self.assertEqual(token, loc.GROUPS[key][3])
                self.assertEqual(body.get("parent_id"), DETAIL[key]["parent_id"])
                self.assertEqual(body["visibility"], "private")
                return DETAIL[key]
            if path == "/projects":
                self.assertEqual((token, body["namespace_id"], body["visibility"]), ("owner", 21, "private"))
                return details()["/projects/41"]
            grants.append((path, token, body["user_id"], body["access_level"]))
            return dict(id=body["user_id"], access_level=body["access_level"], expires_at=None)

        users = {k: v for k, v in ACTORS.items() if k != "developer"}
        self.assertEqual(loc.seed(api, ORIGIN, TOKENS, users), (IDS, ACTORS))
        self.assertEqual(grants, [("/groups/21/members", "owner", 15, 30), ("/groups/26/members", "maintainer", 11, 40),
                                  ("/groups/27/members", "reporter", 11, 10)])
        for changes in (dict(owner=True), dict(outsider=15), dict(owner=13)):
            with self.assertRaises(ValueError):
                loc.seed(api, ORIGIN, TOKENS, users | changes)

    def test_alternate_reads_reject_changed_identity_grants_tree_and_project(self):
        self.assertEqual(controls(details()), DETAIL)
        for path, update in (("/user", dict(is_admin=True)), ("/groups/24", dict(parent_id=22)),
                             ("/groups/22", dict(shared_with_groups=[{}])), ("/projects/41", dict(visibility="public")),
                             ("/projects/41/members/all/15", dict(access_level=40))):
            rows = details()
            rows[path].update(update)
            with self.assertRaises(ValueError):
                controls(rows)
        for key in ("parent", "child", "mu", "lima", "nova"):
            rows = details()
            rows[f"/groups/{IDS[key]}/members/all"][-1]["access_level"] = 20
            with self.assertRaises(ValueError):
                controls(rows)

    def test_fixture_rejects_an_extra_project_member_or_share_despite_unchanged_individual_grants(self):
        rows = details()
        rows["/projects/41/members/all"].append(dict(id=ACTORS["outsider"], access_level=40))
        with self.assertRaises(ValueError):
            controls(rows)
        rows = details()
        rows["/projects/41"]["shared_with_groups"].append(dict(group_id=IDS["nova"]))
        with self.assertRaises(ValueError):
            controls(rows)

    def test_both_addresses_and_unowned_sources(self):
        self.assertEqual(loc.target(request(loc.GROUP, "full-path"), IDS),
                         "/api/v4/groups/zulu%2Fsource/transfer_locations?page=1&per_page=20")
        self.assertEqual(loc.target(request(loc.PROJECT, "substring"), IDS),
                         "/api/v4/projects/zulu%2Fsample/transfer_locations?page=1&per_page=20&search=alp")
        for route, source in ((loc.GROUP, "22"), (loc.PROJECT, "41")):
            self.assertIn(f"/{source}/transfer_locations?", loc.target(request(route, "full-id"), IDS))
            self.assertIn("/2147483647/transfer_locations?", loc.target(request(route, "missing"), IDS))
            for role, status in (("developer", 403), ("outsider", 404), ("anonymous", 404)):
                for step in ("denied-id", "denied-path"):
                    self.assertEqual(request(route, step, role)["expected"], status)

    def test_walk_excludes_current_parent_descendants_and_guest_as_applicable(self):
        for route, expected in ((loc.GROUP, ["delta", "mu"]), (loc.PROJECT, ["child", "delta", "lima", "mu", "source"])):
            self.assertEqual(loc.selection(request(route, "full-id")), expected)
            pages = [loc.selection(req) for req in PLAN if req["id"] == route and req["step"].startswith("page-")]
            self.assertEqual(pages, [[key] for key in expected] + [[]])
            self.assertEqual(loc.selection(request(route, "maintained")), ["lima"] if route == loc.PROJECT else [])
            self.assertEqual(loc.selection(request(route, "guest")), [])

    def test_short_exact_substring_and_declared_entity_contract(self):
        for route in loc.ROUTES:
            for step, expected in (("short", []), ("exact", ["mu"]), ("substring", ["mu"]), ("sibling", ["delta"])):
                self.assertEqual(loc.selection(request(route, step)), expected)
        self.assertEqual(loc.public("delta", IDS, BASE), dict(
            id=24, name="Zulu", full_name="Root / Zulu", full_path="zulu/delta",
            avatar_url=None, web_url=BASE+"/groups/zulu/delta"))

    def test_only_gets_even_after_restart_and_raw_drift_changes_snapshot(self):
        self.assertEqual(PLAN, list(loc.requests(True)))
        rows = iter(PLAN * 2)

        def send(origin, actor, method, path, payload):
            req = next(rows)
            self.assertEqual((actor, method, path, payload), (TOKENS[req["role"]], "GET", loc.target(req, IDS), None))
            status, headers, raw = reply(req)
            return status, headers, raw + (b" " if origin is not ORIGIN else b"")

        def run(origin):
            return loc.read(origin, TOKENS, None, None, api=None, ids=IDS, actors=ACTORS)

        with patch.object(loc.client, "resource_exchange", side_effect=send) as calls, \
                patch.object(loc, "controls", return_value=DETAIL) as check:
            initial, before = run(ORIGIN)
            reloaded, after = run(SimpleNamespace(base=BASE))
            self.assertEqual((calls.call_count, check.call_count), (78, 4))
            self.assertEqual(initial, reloaded)
            self.assertNotEqual(before, after)

    def test_control_drift_during_read_blocks_capture(self):
        responses = [reply(req) for req in PLAN]
        with patch.object(loc.client, "resource_exchange", side_effect=responses), \
                patch.object(loc, "controls", side_effect=[DETAIL, DETAIL | {"mu": {}}]), self.assertRaises(ValueError):
            loc.read(ORIGIN, TOKENS, None, None, api=None, ids=IDS, actors=ACTORS)

    def test_known_local_order_shape_search_navigation_and_denials_stay_differences(self):
        data = capture(True)
        loc.require_reads(data)
        _, links = replay(data)
        self.assertEqual(set(bindings.route_gaps(links)), set(loc.ROUTES))
        for route in loc.ROUTES:
            def gaps(step, role="owner"):
                return data["initial"][PLAN.index(request(route, step, role))]["differences"]
            self.assertEqual(gaps("page-1"), ["link", "body", "order", "fields", "navigation"])
            self.assertEqual(gaps("short"), ["link", "x-total", "body", "search", "fields", "navigation"])
            self.assertEqual(gaps("exact"), ["link", "body", "fields", "navigation"])
            self.assertEqual(gaps("denied-id", "anonymous"), ["status", "body", "denial"])
        self.assertNotIn(BASE, str(data))
        self.assertNotIn(CREATED, str(data))

    def test_no_duplicate_or_unrelated_target_and_no_leaked_attributes(self):
        req = request(loc.GROUP, "full-id")
        code, headers, raw = reply(req)
        first, second = ledger.decode(raw)
        for value in ([first, first], [first], [first, second, first], [dict(first, id=True), second],
                      [first, dict(second, path="private")], [dict(first, avatar_url=""), second],
                      [first, loc.public("child", IDS, BASE)], None):
            row = inspect(req, (code, headers, ledger.encode(value)))
            self.assertEqual(row["fields"], "unknown")
            with self.assertRaises(ValueError):
                loc.require_reads(dict(unchanged=True, initial=[row], reloaded=[row]))

    def test_bad_navigation_cannot_be_used_as_a_known_difference(self):
        req = request(loc.PROJECT, "substring")
        code, headers, raw = reply(req)
        link = headers["link"]
        for changes in ({"x-total": "2"}, {"x-prev-page": "1"}, {"location": BASE},
                        {"link": link.replace(BASE, BASE+"9")}, {"link": link.replace("alp", "alpha")},
                        {"link": link + ", " + link}, {"link": link.replace("page=1", "page=1&page=1")}):
            row = inspect(req, (code, headers | changes, raw))
            self.assertEqual(row["navigation"], "unknown")

    def test_denials_require_exact_message_status_and_media(self):
        req = request(loc.PROJECT, "denied-path", "developer")
        _, _, raw = reply(req)
        for response in ((200, MEDIA, b"[]"), (404, MEDIA, raw), (403, MEDIA, b'{"message":"403 Forbidden","id":1}'),
                         (403, {}, raw), (403, MEDIA | {"x-total": "0"}, raw)):
            data = capture()
            data["initial"][PLAN.index(req)] = inspect(req, response)
            data["reloaded"] = deepcopy(data["initial"])
            with self.assertRaises(ValueError):
                loc.require_reads(data)

    def test_two_exact_routes_eight_cases_and_six_legs(self):
        data = capture()
        loc.require_reads(data)
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (8, 78, 468))
        self.assertEqual(Counter(s["kind"] for c in cases for s in c["steps"]), dict(read=39, readback=39))
        self.assertFalse(bindings.route_gaps(links))
        for route, slug in loc.ROUTES.items():
            source = dict(id=route, kind="rest", domain="W02", suite="T02", route_catalog=rest.CAPTURE,
                          disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                          scenario_ids=[], clients=[], data_states=[], roles=[])
            chosen = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            review = bindings.bind(source, chosen, route)
            self.assertEqual(review["roles"], ["anonymous", "developer", "outsider", "owner"])
            for row, group in ((source | review, chosen), (source, chosen[:-1]), (source | {"domain": "W03"}, chosen)):
                with self.assertRaises(ValueError):
                    bindings.bind(row, group, route)

    def test_source_and_schedule_pins_and_mixed_modes(self):
        with patch.object(rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            loc.check_ce(None)
        data = capture()
        for key, value in (("driver_dirty", True), ("source_sha_declared", "d"*40), ("driver_sha", "a"*40),
                           ("binary_sha256", "a"*64), ("request_plan_sha256", "0"*64), ("paired", True),
                           ("blocked_legs", []), ("behavioral_passes", 1), ("routes", list(reversed(loc.ROUTES)))):
            with self.assertRaises(ValueError):
                replay(data | {key: value})
        with self.assertRaises(ValueError):
            replay(data, member_scope=True)

    def test_stale_capture_and_changed_projection(self):
        data = capture(True)
        for change in ({"differences": []}, {"media_ok": 1}, {"navigation": "ce"}, {"order": "ce"},
                       {"headers": ["link", "link"]}, {"fields": "empty"}, {"step": "wrong"}, {"extra": 1}):
            changed = deepcopy(data)
            for phase in ("initial", "reloaded"):
                changed[phase][0].update(change)
            with self.assertRaises(ValueError):
                replay(changed)
        for changed in (data | {"reloaded": data["reloaded"][:-1]}, data | {"initial": data["initial"][::-1]},
                        data | {"outcome": "local_match"}):
            with self.assertRaises(ValueError):
                replay(changed)
        with self.assertRaises(ValueError):
            loc.require_reads(data | {"unchanged": False})

    def test_page_walk_and_full_list_cannot_disagree_even_if_both_are_recognized(self):
        data = capture(True)
        req = request(loc.PROJECT, "page-1")
        for phase in ("initial", "reloaded"):
            data[phase][PLAN.index(req)] = inspect(req, reply(req))
        with self.assertRaises(ValueError):
            loc.require_reads(data)

    def test_empty_tail_cannot_gain_a_previous_link_or_a_target(self):
        for route, last in ((loc.GROUP, "page-3"), (loc.PROJECT, "page-6")):
            req = request(route, last)
            status, headers, raw = reply(req, True)
            row = inspect(req, (status, headers, raw))
            self.assertEqual(row["differences"], ["link", "navigation"])
            self.assertEqual(row["fields"], "empty")
            self.assertEqual(loc.pagination(req, IDS)["x-prev-page"], "")
            self.assertNotIn("prev", loc.pagination(req, IDS)["link"])
            prev = str(req["page"] - 1)
            url = BASE + loc.target(req, IDS).partition("?")[0]
            link = headers["link"] + f', <{url}?page={prev}&per_page=1>; rel="prev"'
            for response in (reply(req), (status, headers | {"x-prev-page": prev}, raw),
                             (status, headers | {"link": link}, raw),
                             (status, headers, ledger.encode([loc.public("mu", IDS, BASE)]))):
                data = capture(True)
                for phase in ("initial", "reloaded"):
                    data[phase][PLAN.index(req)] = inspect(req, response)
                with self.assertRaises(ValueError):
                    loc.require_reads(data)

    def test_filter_selection_and_count_are_linked_and_order_cannot_change_when_filter_agrees(self):
        for route in loc.ROUTES:
            short = request(route, "short")
            code, headers, _ = reply(short, True)
            data = capture(True)
            for phase in ("initial", "reloaded"):
                data[phase][PLAN.index(short)] = inspect(short, (code, headers, b"[]"))
            with self.assertRaises(ValueError):
                loc.require_reads(data)
            exact = request(route, "exact")
            row = inspect(exact, reply(exact, True))
            with self.assertRaises(ValueError):
                loc.replay(exact, row | dict(order="local"))

    def test_spurious_contract_header_or_cross_address_error_shape_blocks_proposal(self):
        req = request(loc.PROJECT, "denied-path", "developer")
        code, headers, raw = reply(req, True)
        for response in (reply(req), (code, headers | {"location": BASE}, raw)):
            data = capture(True)
            for phase in ("initial", "reloaded"):
                data[phase][PLAN.index(req)] = inspect(req, response)
            with self.assertRaises(ValueError):
                loc.require_reads(data)
        with self.assertRaises(ValueError):
            inspect(req, (code, headers | {"unrecognized": "value"}, raw))
