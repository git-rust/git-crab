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
