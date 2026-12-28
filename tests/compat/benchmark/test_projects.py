"""Offline controls for the W02 private hierarchy."""

import unittest
import projects as p
import inventory
import projects_local as local


def reply(body, status=200, content_type="application/json"):
    return dict(body=body, status=status, headers={"content-type": content_type}, transport=True)


class Contracts(unittest.TestCase):
    def test_strict_booleans(self):
        for value in (True, False):
            expected = {p.SWITCH: value}
            self.assertEqual(p.compare(reply(expected), 200, expected), [])
            for actual in ({}, {p.SWITCH: None}, {p.SWITCH: int(value)}, {p.SWITCH: str(value)}):
                self.assertIn(p.SWITCH, p.compare(reply(actual), 200, expected))

    def test_error_shape(self):
        want = {p.SWITCH: ["cannot override"]}
        self.assertEqual(p.compare(reply({"message": want}, 400), 400, {}), [])
        for bad in (None, [], {}, "", {"message": []}, {"message": ""}):
            self.assertTrue(p.compare(reply(bad, 400), 400, {}))

    def test_wrong_identifiers(self):
        for bad in (False, 0, -1, None, "5", 1.0):
            self.assertFalse(p.identifier(bad))
        self.assertTrue(p.identifier(4))

    def test_contract(self):
        self.assertIn("status", p.compare(reply({}, 201), 200, {}))
        self.assertIn("json", p.compare(reply({}, 200, "text/html"), 200, {}))
        self.assertIn("parent_id", p.compare(reply({}), 200, {"parent_id": None}))

    def test_omitted_null_explicit(self):
        self.assertEqual(
            [
                p.value(v, p.SWITCH)
                for v in (
                    {},
                    {p.SWITCH: None},
                    {p.SWITCH: False},
                    {p.SWITCH: True},
                    {p.SWITCH: 1},
                    {p.SWITCH: "private-evidence"},
                )
            ],
            ["missing", "null", False, True, "invalid", "invalid"],
        )

    def test_path_vs_id(self):
        self.assertEqual(
            p.target("GET /projects/:id", "w02/child/sample"),
            "/api/v4/projects/w02%2Fchild%2Fsample",
        )
        self.assertEqual(
            p.target("GET /projects/:id/members/all/:user_id", 9, 13),
            "/api/v4/projects/9/members/all/13",
        )
        for route in ("DELETE /projects/:id", "PUT /v4/users/:id"):
            with self.assertRaises(ValueError):
                p.target(route, 5)

    def test_authorized_scope(self):
        base, _ = inventory.catalogs({})
        self.assertLessEqual(p.ROUTES, set(base["rest"]))

    def test_aborted_create(self):
        seen = []

        def http(*args):
            seen.append(args)
            return reply(dict(id=1, full_path="wrong", visibility="private"), 201)

        run = p.Journey(http, {"reporter": 8, "outsider": 9})
        run.seed()
        self.assertFalse(any("/members" in args[2] for args in seen))
        self.assertTrue(any(r["status"] == "blocked" for r in run.rows))
        self.assertEqual(len(set(r["selector"] for r in run.rows)), len(run.rows))

    def test_no_response_dump(self):
        run = p.Journey(lambda *_: reply({"message": "do not persist"}, 404), {})
        run.send("denied", "GET /projects/:id", 5, status=404)
        self.assertNotIn("do not persist", str(run.rows))
        with self.assertRaises(ValueError):
            run.send("denied", "GET /projects/:id", 5, status=404)

    def test_member_filter(self):
        actual = p.target("GET /groups/:id/members", 4, 9)
        self.assertEqual(actual, "/api/v4/groups/4/members?user_ids%5B%5D=9&page=1&per_page=1")
        member = dict(id=9, access_level=20)
        payload = reply([member])
        payload["headers"].update({"x-page": "1", "x-per-page": "1", "x-total": "1"})
        self.assertFalse(p.compare(payload, 200, [member]))
        self.assertIn("length", p.compare(payload, 200, []))
        self.assertIn("member", p.compare(payload, 200, [dict(id=11)]))
        payload["headers"]["x-total"] = "2"
        self.assertIn("x-total", p.compare(payload, 200, [member]))

    def test_wrong_parent_blocks_nested_create(self):
        seen = []

        def http(role, method, path, data):
            seen.append(path)
            return reply(
                dict(
                    id=9, path="w02-root", full_path="w02-root", visibility="private", parent_id=3
                ),
                201,
            )

        run = p.Journey(http, {"reporter": 8, "outsider": 9})
        run.create(p.ROOT)
        run.create(p.CHILD, p.ROOT)
        self.assertEqual(seen, ["/api/v4/groups"])
        self.assertEqual(run.rows[-1]["status"], "blocked")

    def test_missing_policy_does_not_hide_unrelated_results(self):
        def http(*args):
            return reply(
                dict(id=9, path=p.ROOT, full_path=p.ROOT, visibility="private", parent_id=None), 201
            )

        run = p.Journey(http, {"reporter": 8, "outsider": 9})
        run.create(p.ROOT)
        self.assertEqual(run.objects[p.ROOT], 9)
        self.assertEqual(run.rows[-1]["differences"], [p.POLICY])
        self.assertEqual(run.rows[-1]["related_issue"], 840)

    def test_restart_requires_same_selectors(self):
        before = dict(selector="initial.verify.nested.id", status=200, observed=False)
        after = dict(before, selector="restart.verify.nested.id")
        self.assertEqual(local.drift([before, after]), [])
        self.assertEqual(local.drift([before, after | dict(observed=0)]), ["nested.id"])
        with self.assertRaises(ValueError):
            local.drift([before])

    def test_transport_scope(self):
        send = local.exchange(None, {"owner": "only-local"})
        for method, path in (
            ("PUT", "/api/v4/../user"),
            ("POST", "https://example.test/"),
            ("DELETE", "/api/v4/groups"),
        ):
            with self.assertRaises(ValueError):
                send("owner", method, path, {})

    def test_null_is_unconfirmed(self):
        run = p.Journey(lambda *_: reply({p.SWITCH: None}, 422), {})
        run.send("null.put", "PUT /projects/:id", 5, data={p.SWITCH: None}, status=None)
        self.assertEqual(local.summarize(run.rows), {"review": 1})
        self.assertEqual(run.rows[0]["sent"], "null")

    def test_strict_error_requires_runner_field(self):
        for key in ("other", p.SWITCH):
            run = p.Journey(lambda *_: reply({"message": {key: ["cannot override"]}}, 400), {})
            run.send("strict.deny", "PUT /projects/:id", 5, data={p.SWITCH: True}, status=400)
            self.assertEqual(bool(run.rows[0]["differences"]), key != p.SWITCH)


class Lifecycle(unittest.TestCase):
    def run_fixture(self, fault=None):
        grants = {"groups": None, "projects": None}

        def http(actor, method, path, data):
            missing = reply(dict(message="not found"), 404)
            parent, direct = grants["groups"], grants["projects"]
            if actor == "maintainer":
                self.assertEqual(method, "GET")
                self.assertIn(path, ("/api/v4/projects/13", "/api/v4/projects/w02-root%2Fchild%2Fsample"))
                if not (parent or direct):
                    return missing
                return reply(dict(id=13, visibility="private", path_with_namespace=p.NESTED))
            self.assertEqual(actor, "owner")
            _, _, _, kind, key, members, *tail = path.split("/")
            self.assertEqual(members, "members")
            if method == "POST":
                self.assertEqual(data["user_id"], 7)
                self.assertEqual(tail, [])
            else:
                self.assertEqual(tail[-1], "7")
            if method == "DELETE":
                if fault != "lost_delete":
                    grants[kind] = None
                return reply(None, 204, None) | dict(empty=True)
            if method in ("POST", "PUT"):
                if data["access_level"] == 13:
                    if fault == "invalid_applied":
                        grants[kind] = 30
                    return reply(dict(message="invalid"), 400)
                grants[kind] = data["access_level"]
                return reply(dict(id=7, username="labmaint", access_level=grants[kind]),
                             201 if method == "POST" else 200)
            self.assertEqual(method, "GET")
            if kind == "groups":
                level = parent if key == "11" or tail[0] == "all" else None
            else:
                level = direct or parent if tail[0] == "all" else direct
                if fault == "direct_leak" and not direct:
                    level = parent
                if fault == "stale_effective" and not direct and parent == 30 and tail[0] == "all":
                    level = 40
            return reply(dict(id=7, username="labmaint", access_level=level)) if level else missing

        journey = p.Journey(http, {"maintainer": 7, "reporter": 6})
        journey.objects = {p.ROOT: 11, p.CHILD: 12, p.NESTED: 13}
        lifecycle = p.Membership(journey, "labmaint")
        lifecycle.seed()
        lifecycle.verify("initial.verify")
        if fault == "resurrected":
            grants["groups"] = 20
        lifecycle.verify("restart.verify")
        return journey.rows

    def test_all_new_routes_and_effective_fallback(self):
        rows = self.run_fixture()
        self.assertEqual(local.summarize(rows), {"observed": 77})
        self.assertLessEqual(p.MEMBER_ROUTES, {r["route"] for r in rows})
        by_id = {r["selector"]: r for r in rows}
        self.assertEqual(by_id["lower.membership.project.direct"]["actual_level"], 30)
        self.assertEqual(by_id["fallback.membership.project.direct"]["status"], 404)
        self.assertEqual(by_id["fallback.membership.project.all"]["actual_level"], 30)
        self.assertEqual(by_id["revoked.membership.access.path"]["status"], 404)
        self.assertEqual(local.drift(rows), [])

    def test_successful_mutations_can_leave_incorrect_effective_grants(self):
        for fault, step in (("lost_delete", "fallback.membership.project.direct"),
                            ("invalid_applied", "invalid.membership.project.all"),
                            ("direct_leak", "reporter.membership.project.direct"),
                            ("stale_effective", "fallback.membership.project.all")):
            with self.subTest(fault=fault):
                rows = self.run_fixture(fault)
                failures = {r["selector"] for r in rows if r["differences"]}
                self.assertIn(step, failures)
                self.assertFalse(any(name.startswith("membership.") for name in failures))

    def test_restart_detects_restored_membership(self):
        rows = self.run_fixture("resurrected")
        self.assertIn("membership.access.path", local.drift(rows))
        self.assertIn("membership.child.all", local.drift(rows))

    def test_delete_is_bodyless_and_limited_to_the_fixture_user(self):
        self.assertEqual(p.compare(reply(None, 204, None) | dict(empty=True), 204, {}), [])
        for body in (None, {}, "ignored"):
            self.assertIn("nonempty", p.compare(reply(body, 204) | dict(empty=False), 204, {}))
        send = local.exchange(None, {"owner": "local", "reporter": "local"}, member_id=7)
        for actor, path, body in (("owner", "groups/1/members/8", None),
                                  ("owner", "projects/2/members/all/7", None),
                                  ("owner", "groups/1/members/7", {}),
                                  ("reporter", "groups/1/members/7", None),
                                  ("owner", "projects/2", None)):
            with self.assertRaises(ValueError):
                send(actor, "DELETE", "/api/v4/"+path, body)

    def test_actor_collision_and_missing_hierarchy_do_not_issue_writes(self):
        journey = p.Journey(lambda *_: self.fail("unexpected request"), {"maintainer": 5, "owner": 5})
        with self.assertRaises(ValueError):
            p.Membership(journey, "labmaint")
        journey.ids["maintainer"] = 6
        lifecycle = p.Membership(journey, "labmaint")
        lifecycle.seed()
        self.assertEqual(local.summarize(journey.rows), {"blocked": 63})
