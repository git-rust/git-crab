"""Private membership contracts and T02 replay controls."""

from collections import Counter
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_group_members as members
import rest_tag_bindings as bindings


BASE = "http://127.0.0.1:24210"
ORIGIN = SimpleNamespace(base=BASE)
ACTORS = dict(owner=11, reporter=12, maintainer=13, outsider=14)
IDS = dict(parent=21, child=22, missing=2147483647, project=23)
CREATED = {("parent", "reporter"): "2026-01-01T04:05:06Z",
           ("child", "reporter"): "2026-01-01T04:05:07Z",
           ("child", "maintainer"): "2026-01-01T04:05:08Z"}
TOKENS = {role: role for role in (*ACTORS, "anonymous")}
MEDIA = {"content-type": "application/json; charset=utf-8"}
PLAN = list(members.requests(False))
READS = list(members.requests(True))


def request(route, step, role="owner"):
    req, = (r for r in PLAN if (r["id"], r["step"], r["role"]) == (route, step, role))
    return req


def handles():
    return dict(ids=IDS, created=CREATED, phase="initial")


def reply(req, local=False):
    if req["expected"] == 204:
        return 204, {}, b""
    if req["error"]:
        if local and req["step"] == "parent":
            return 404, MEDIA, ledger.encode({"message": "404 Group Not Found"})
        message = members.ERRORS[req["error"]][1]
        if local:
            message = members.LOCAL.get(req["error"], message)
        return req["expected"], MEDIA, ledger.encode({"message": message})
    body = members.profile(req["who"], ACTORS, BASE)
    body.update(access_level=req["level"], expires_at=req["expires"], created_at=CREATED[req["grant"], req["who"]])
    if not local:
        body["created_by"] = members.profile("owner", ACTORS, BASE)
        if req["role"] == "owner":
            body["two_factor_enabled"] = False
    return 200, MEDIA, ledger.encode(body)


def inspect(req, body, status=200, headers=None):
    raw = body if isinstance(body, bytes) else ledger.encode(body)
    return members.inspect(req, status, MEDIA if headers is None else headers, raw, BASE, ACTORS, CREATED)


def capture(local=False):
    rows = [members.inspect(r, *reply(r, local), BASE, ACTORS, CREATED) for r in PLAN]
    return dict(mode=members.MODE, format_version=1, stage="finished", outcome="difference" if local else "local_match",
                routes=list(members.ROUTES), request_plan_sha256=members.digest(), ce_sha=ledger.CE,
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS), source_sha_declared="a"*40,
                binary_sha256="b"*64, driver_sha="c"*40, driver_dirty=False, postgres="17.12", commit="d"*40,
                initial=rows, reloaded=deepcopy(rows[-len(READS):]), unchanged=True)


def replay(data, **options):
    return bindings.replay(data, "a"*40, "b"*64, "c"*40, member_scope=True, **options)


def controls(changed=True):
    root = {"owner": (50, None), "reporter": (20, None)}
    child = {"owner": (50, None), "maintainer": (40, "2099-12-31") if changed else (30, None)}
    if not changed:
        child["reporter"] = (40, None)
    data = {}
    for path, grants in (("/groups/21/members", root), ("/groups/22/members", child),
                         ("/groups/22/members/all", root | child)):
        data[path] = []
        for role, (level, expiry) in grants.items():
            group = "parent" if role == "reporter" and (changed or path.startswith("/groups/21/")) else "child"
            data[path].append(dict(id=ACTORS[role], username=members.NAMES[role], access_level=level,
                                   expires_at=expiry, created_at=CREATED.get((group, role))))
    for row in data["/groups/22/members/all"]:
        data[f"/projects/23/members/all/{row['id']}"] = deepcopy(row)
    return data


def verify(data, changed=True):
    def api(origin, actor, path):
        return data[path]

    members.controls(api, ORIGIN, "owner", ACTORS, handles(), changed=changed)


class Membership(TestCase):
    def test_numeric_and_encoded_direct_and_effective_addresses(self):
        for route, suffix in ((members.DIRECT, ""), (members.ALL, "/all")):
            for contact, key in (("id", "22"), ("path", "t02-members%2Fnested")):
                req = request(route, "fallback-"+contact, "reporter")
                self.assertEqual(members.target(req, IDS, ACTORS), ("GET", f"/api/v4/groups/{key}/members{suffix}/12"))
        self.assertEqual(members.target(request(members.ALL, "missing"), IDS, ACTORS),
                         ("GET", "/api/v4/groups/2147483647/members/all/12"))
        self.assertEqual(members.target(request(members.UPDATE, "promote"), IDS, ACTORS),
                         ("PUT", "/api/v4/groups/t02-members%2Fnested/members/13"))

    def test_direct_removed_inherited_retained_and_term_updated(self):
        self.assertEqual((len(PLAN), len(READS)), (64, 46))
        self.assertEqual(READS, PLAN[-46:])
        self.assertTrue(all(r["id"].startswith("GET ") for r in READS))
        self.assertEqual(request(members.ALL, "before-grant")["level"], 40)
        self.assertEqual(request(members.DIRECT, "before-term")["level"], 30)
        for role in ("owner", "reporter", "maintainer"):
            self.assertEqual(request(members.DIRECT, "fallback-id", role)["expected"], 404)
            all_grant = request(members.ALL, "fallback-path", role)
            self.assertEqual((all_grant["level"], all_grant["grant"], all_grant["expires"]), (20, "parent", None))
            self.assertEqual(request(members.DIRECT, "term-id", role)["expires"], "2099-12-31")
        self.assertEqual(request(members.UPDATE, "promote")["payload"], dict(access_level=40, expires_at="2099-12-31"))
        self.assertEqual(request(members.REMOVE, "retry")["expected"], 404)
        self.assertEqual(request(members.UPDATE, "inherited-only")["expected"], 404)

    def test_actor_method_request_and_body_schedule_and_no_writes_after_restart(self):
        fixture = handles()
        responses = iter([*PLAN, *READS])

        def send(origin, token, method, path, body):
            req = next(responses)
            self.assertIs(origin, ORIGIN)
            verb, expected = members.target(req, IDS, ACTORS)
            self.assertEqual((token, method, path, body), (req["role"], verb, expected, req["payload"]))
            return reply(req)

        def run():
            return members.read(ORIGIN, TOKENS, None, None, api=None, actors=ACTORS, handles=fixture)

        with patch.object(members.client, "resource_exchange", side_effect=send) as calls, \
                patch.object(members, "controls") as check:
            initial, before = run()
            reloaded, after = run()
            self.assertEqual(initial[-46:], reloaded)
            self.assertEqual((len(after), before), (46, after))
            self.assertEqual(calls.call_count, 110)
            self.assertEqual([c.kwargs["changed"] for c in check.call_args_list], [False, True, True, True, True])
            with self.assertRaises(ValueError):
                run()
            self.assertEqual(calls.call_count, 110)

    def test_partial_write_sequence_cannot_be_retried(self):
        fixture = handles()
        with patch.object(members.client, "resource_exchange", side_effect=OSError) as calls, \
                patch.object(members, "controls"):
            for error in (OSError, ValueError):
                with self.assertRaises(error):
                    members.read(ORIGIN, TOKENS, None, None, api=None, actors=ACTORS, handles=fixture)
            self.assertEqual(calls.call_count, 1)

    def test_preconditions_reject_duplicate_and_unbound_actors_before_io(self):
        for actors in (ACTORS | dict(maintainer=11), ACTORS | dict(reporter=True), {}):
            api = Mock()
            with self.assertRaises(ValueError):
                members.seed(api, ORIGIN, TOKENS, actors)
            api.assert_not_called()

    def test_alternate_lists_and_project_observe_both_transitions(self):
        verify(controls(False), False)
        verify(controls())
        for path, change in (("/groups/21/members", dict(access_level=30)),
                             ("/groups/22/members", dict(expires_at=None)),
                             ("/groups/22/members/all", dict(created_at=CREATED["child", "reporter"])),
                             ("/projects/23/members/all/12", dict(access_level=40)),
                             ("/projects/23/members/all/13", dict(id=12))):
            data = controls()
            if isinstance(data[path], list):
                data[path][1].update(change)
            else:
                data[path].update(change)
            with self.subTest(path=path), self.assertRaises(ValueError):
                verify(data)
        for data in (controls(), controls(False)):
            data["/groups/22/members"].append(data["/groups/22/members"][0])
            with self.assertRaises(ValueError):
                verify(data)

    def test_member_projection_requires_typed_identity_profile_term_and_grant(self):
        req = request(members.ALL, "fallback-path", "reporter")
        body = ledger.decode(reply(req)[2])
        for key, value in (("id", 12.0), ("username", "other"), ("name", "other"), ("public_email", "other"),
                           ("access_level", 40), ("created_at", CREATED["child", "reporter"]), ("locked", 0),
                           ("expires_at", "2099-12-31"), ("avatar_url", "/other"), ("web_url", "/other"),
                           ("extra", False), ("state", "blocked")):
            with self.subTest(field=key):
                row = inspect(req, body | {key: value})
                self.assertEqual(row["differences"], ["body", "member"])
        for bad in (None, [], b"bad", b'{"id":12,"id":12}'):
            self.assertEqual(inspect(req, bad)["shape"], "unknown")

    def test_creator_and_owner_only_two_factor_status(self):
        req = request(members.UPDATE, "promote")
        body = ledger.decode(reply(req)[2])
        for value in (None, 0, True):
            self.assertEqual(inspect(req, dict(body, two_factor_enabled=value))["differences"],
                             ["body", "two_factor_enabled"])
        changed = dict(body, created_by=members.profile("reporter", ACTORS, BASE))
        self.assertEqual(inspect(req, changed)["differences"], ["body", "created_by"])
        req = request(members.ALL, "term-id", "reporter")
        self.assertEqual(inspect(req, body)["differences"], ["body", "two_factor_enabled"])

    def test_delete_is_empty_and_denials_are_exact(self):
        req = request(members.REMOVE, "revoke")
        self.assertEqual(inspect(req, b"", 204, {})["differences"], [])
        self.assertEqual(inspect(req, b"{}", 204, {})["differences"], ["body"])
        self.assertEqual(inspect(req, b"", 204)["differences"], ["content-type"])
        for route in (members.UPDATE, members.REMOVE):
            for role, code in (("anonymous", 401), ("reporter", 403), ("outsider", 404)):
                req = request(route, "denied", role)
                self.assertEqual(req["expected"], code)
                body = ledger.decode(reply(req)[2])
                row = inspect(req, dict(body, extra="private"), code)
                self.assertEqual(row["shape"], "unknown")
                self.assertNotIn(b"private", ledger.encode(row))

    def test_validation_key_and_exact_message(self):
        req = request(members.UPDATE, "past")
        body = dict(message={"expires_at": ["cannot be a date in the past"]})
        self.assertFalse(inspect(req, body, 400)["differences"])
        body["message"]["access_level"] = []
        self.assertEqual(inspect(req, body, 400)["differences"], ["body"])
        req = request(members.UPDATE, "lower")
        self.assertEqual(inspect(req, dict(message=members.LOCAL["lower"]), 400)["differences"], ["body"])

    def test_no_whole_entity_in_report_and_known_native_differences_stay_visible(self):
        data = capture(local=True)
        members.require_reads(data)
        cases, links = replay(data)
        self.assertEqual(sum(bool(link["differences"]) for link in links), 93)
        self.assertEqual(set(bindings.route_gaps(links)), set(members.ROUTES))
        self.assertEqual(Counter(k for link in links for k in link["differences"]),
                         dict(body=93, created_by=51, two_factor_enabled=23, status=4))
        for value in (BASE, CREATED["parent", "reporter"], "labmaint", "Insufficient permissions"):
            self.assertNotIn(value.encode(), ledger.encode([data, cases, links]))

    def test_four_exact_unassigned_routes_and_role_cases(self):
        data = capture()
        members.require_reads(data)
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (18, 110, 660))
        self.assertEqual(Counter(step["kind"] for case in cases for step in case["steps"]),
                         dict(read=52, write=12, readback=46))
        self.assertFalse(bindings.route_gaps(links))
        for route, slug in members.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W02", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            cases_for_route = [case for case in cases if case["case_id"].startswith(f"t02.{slug}.")]
            patch_row = bindings.bind(row, cases_for_route, route)
            self.assertEqual(patch_row["roles"], sorted({r["role"] for r in PLAN if r["id"] == route}))
            for old, chosen in ((row | patch_row, cases_for_route), (row, cases_for_route[:-1]),
                                (row | {"domain": "W03"}, cases_for_route)):
                with self.assertRaises(ValueError):
                    bindings.bind(old, chosen, route)

    def test_one_stale_effective_grant_survives_rollup_and_cannot_bind(self):
        req = request(members.ALL, "fallback-path", "reporter")
        wrong = ledger.decode(reply(req)[2]) | {"access_level": 40}
        data = capture()
        data["reloaded"][READS.index(req)] = inspect(req, wrong)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(bindings.route_gaps(links), {members.ALL: {
            "reloaded": {"t02.group-member.effective.reporter": ["reloaded.fallback-path"]}}})
        with self.assertRaises(ValueError):
            members.require_reads(data)
        data["initial"][PLAN.index(req)] = inspect(req, wrong)
        data["unchanged"] = True
        replay(data)
        with self.assertRaises(ValueError):
            members.require_reads(data)

    def test_no_redirect_missing_denial_leaked_field_or_unexpected_authorization(self):
        req = request(members.ALL, "term-id", "reporter")
        body = ledger.decode(reply(req)[2])
        denied = request(members.DIRECT, "denied-path", "outsider")
        for probe, row in ((req, inspect(req, body, headers=dict(MEDIA, location="/other"))),
                           (req, inspect(req, body, headers={})),
                           (req, inspect(req, dict(body, two_factor_enabled=False))),
                           (denied, inspect(denied, body)), (denied, inspect(denied, [], 404))):
            data = capture()
            data["initial"][PLAN.index(probe)] = data["reloaded"][READS.index(probe)] = row
            data["outcome"] = "difference"
            replay(data)
            with self.assertRaises(ValueError):
                members.require_reads(data)

    def test_wrong_build_source_plan_or_mixed_scope_rejected(self):
        data = capture()
        self.assertEqual(members.digest(), bindings.GROUP_MEMBERS)
        with patch.object(rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            members.check_ce(None)
        for change in (dict(driver_dirty=True), dict(binary_sha256="1"*64), dict(ce_sha="0"*40),
                       dict(request_plan_sha256="f"*64), dict(routes=list(members.ROUTES)[:-1]),
                       dict(paired=True), dict(behavioral_passes=1)):
            with self.assertRaises(ValueError):
                replay(data | change)
        with self.assertRaises(ValueError):
            replay(data, hierarchy_scope=True)
        with patch.object(members, "EXPIRES", "2000-01-01"), self.assertRaises(ValueError):
            replay(data)

    def test_reject_reorder_missing_calls_and_fabricated_projection(self):
        data = capture()
        for change in (dict(shape="unknown"), dict(step="other"), dict(role="anonymous"), dict(body_ok=1),
                       dict(status=True), dict(raw={}), dict(creator=None), dict(two_factor="absent"),
                       dict(headers=["location"]), dict(differences=["body"])):
            bad = deepcopy(data)
            bad["initial"][0].update(change)
            with self.assertRaises(ValueError):
                replay(bad)
        for phase in ("initial", "reloaded"):
            for mutate in (lambda rows: rows.pop(), lambda rows: rows.reverse(),
                           lambda rows: rows.append(rows[0])):
                bad = deepcopy(data)
                mutate(bad[phase])
                with self.assertRaises(ValueError):
                    replay(bad)
