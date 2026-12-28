"""Offline regression controls for W02 access-request evidence."""

import unittest
import projects as p
import projects_access as access
import projects_local as driver

IDS = {"owner": 1, "outsider": 2, "maintainer": 3}
NAMES = {"owner": "swap-lab", "outsider": "outsider", "maintainer": "labmaint"}


def reply(body, status=200):
    headers = {"content-type": "application/json"}
    if isinstance(body, list):
        headers.update({"x-page": "1", "x-per-page": "1", "x-total": str(len(body))})
    return dict(
        body=body, status=status, headers=headers, transport=True, empty=body is None
    )


class Access(unittest.TestCase):
    def simulate(self, fault=None):
        grants = {}
        pending = {}
        self.calls = []
        self.restart = False
        missing = reply(dict(message="not found"), 404)
        forbidden = reply(dict(message="denied"), 403)

        def http(actor, method, path, data):
            self.calls.append((actor, method, path))
            if self.restart:
                self.assertEqual(method, "GET")
            parts = path.split("/")
            kind = parts[3]
            self.assertIn(kind, ("projects", "groups"))
            if len(parts) == 4:
                self.assertEqual(
                    (actor, method, data["visibility"]), ("owner", "POST", "public")
                )
                fields = dict(
                    path=data["path"],
                    visibility="public",
                    id=11 if fault == "alias" else 22,
                )
                if kind == "groups":
                    fields.update(full_path=data["path"], parent_id=None)
                else:
                    self.assertFalse(data["auto_devops_enabled"])
                    fields.update(p.CI, path_with_namespace="swap-lab/" + data["path"])
                return reply(fields, 201)
            if parts[4] == "11":
                self.assertEqual(method, "GET")
                return reply([]) if actor == "owner" else missing
            self.assertEqual(parts[4], "22")
            if len(parts) == 5:
                self.assertEqual(method, "GET")
                self.assertIn(actor, ("outsider", "maintainer"))
                return reply(
                    dict(
                        id=22,
                        path="w02-public-" + kind,
                        visibility="private" if fault == "hidden" else "public",
                    )
                )
            if parts[5] == "members":
                self.assertEqual((actor, method), ("owner", "GET"))
                member = grants.get(kind)
                return (
                    reply(member)
                    if member and int(parts[6]) == member["id"]
                    else missing
                )
            if method == "GET":
                self.assertEqual(parts[5], "access_requests?page=1&per_page=1")
                if actor != "owner" and grants.get(kind, {}).get("id") != IDS[actor]:
                    return forbidden
                body = [pending[kind].copy()] if kind in pending else []
                if fault == "crossed" and body:
                    body[0]["id"] = 9
                response = reply(body)
                if fault == "stale-total" and body:
                    response["headers"]["x-total"] = "0"
                return response
            self.assertEqual(parts[5], "access_requests")
            if method == "POST":
                self.assertEqual(data, {})
                if fault == "unsupported":
                    return reply(None, 405)
                if grants.get(kind, {}).get("id") == IDS[actor]:
                    return forbidden
                if kind in pending:
                    return reply({"error": "already pending"}, 400)
                row = dict(
                    id=IDS[actor],
                    username=NAMES[actor],
                    state="active",
                    requested_at="t0",
                )
                pending[kind] = row
                return reply(
                    dict(row, requested_at=None) if fault == "time" else row, 201
                )
            self.assertEqual(actor, "owner")
            if kind not in pending or int(parts[6]) != pending[kind]["id"]:
                return missing
            applicant = pending.pop(kind)
            if method == "DELETE":
                self.assertIsNone(data)
                self.assertEqual(parts[6], "2")
                if fault == "leak":
                    grants[kind] = dict(applicant, access_level=40)
                return reply(None, 204)
            self.assertEqual((method, parts[6:]), ("PUT", ["3", "approve"]))
            self.assertEqual(data, {"access_level": 40})
            grants[kind] = dict(applicant, **data)
            return reply(
                dict(grants[kind], access_level="40")
                if fault == "level"
                else grants[kind],
                201,
            )

        j = p.Journey(http, IDS)
        j.objects = {p.ROOT: 11, p.NESTED: 11}
        self.queue = access.Requests(j, NAMES)
        self.queue.seed()
        self.queue.verify("initial.verify")
        self.restart = True
        if fault == "lost":
            grants.pop("groups")
        self.queue.verify("restart.verify")
        self.rows = {row["selector"]: row for row in j.rows}
        self.assertEqual(len(self.rows), len(j.rows))
        self.assertEqual(len(self.calls), sum(r["status"] != "blocked" for r in j.rows))
        return j.rows

    def test_decisions_are_independent_across_kinds(self):
        rows = self.simulate()
        self.assertEqual(driver.summarize(rows), {"observed": len(rows)})
        self.assertEqual(driver.drift(rows), [])
        self.assertLessEqual(p.ACCESS_ROUTES, {r["route"] for r in rows})
        self.assertEqual(len(p.ACCESS_ROUTES), 8)
        self.assertNotIn("t0", repr(rows))
        for kind in access.PRIVATE:
            prefix = "requests." + kind
            self.assertEqual(self.rows[prefix + ".first.decline"]["status"], 204)
            self.assertEqual(self.rows[prefix + ".second.approve"]["actual_level"], 40)
            self.assertEqual(self.rows[prefix + ".second.duplicate"]["status"], 400)
            self.assertEqual(self.rows[prefix + ".member"]["status"], 403)

    def test_unsupported_is_a_difference_and_blocks_decisions(self):
        rows = self.simulate("unsupported")
        self.assertEqual(driver.summarize(rows)["difference"], 4)
        self.assertEqual(driver.summarize(rows)["blocked"], 18)
        self.assertEqual(driver.drift(rows), [])
        for kind in access.PRIVATE:
            prefix = "requests." + kind
            self.assertEqual(self.rows[prefix + ".missing.approve"]["status"], 404)
            self.assertEqual(self.rows[prefix + ".first.decline"]["status"], "blocked")
            self.assertEqual(self.rows[prefix + ".second.approve"]["status"], "blocked")
            self.assertEqual(
                self.rows["restart.verify." + prefix + ".direct.maintainer"]["status"],
                404,
            )

    def test_missing_timestamp_blocks_dependent_writes(self):
        self.simulate("time")
        self.assertIn(
            "requested_at", self.rows["requests.groups.first.submit"]["differences"]
        )
        self.assertEqual(
            self.rows["requests.groups.first.decline"]["status"], "blocked"
        )
        self.assertEqual(
            self.rows["requests.groups.second.submit"]["status"], "blocked"
        )

    def test_wrong_pending_identity_or_total_blocks_decline(self):
        for fault, field in (("crossed", "member"), ("stale-total", "x-total")):
            self.simulate(fault)
            self.assertIn(
                field, self.rows["requests.projects.first.pending"]["differences"]
            )
            self.assertEqual(
                self.rows["requests.projects.first.decline"]["status"], "blocked"
            )

    def test_declined_member_not_granted(self):
        self.simulate("leak")
        self.assertIn(
            "status", self.rows["requests.groups.first.direct.outsider"]["differences"]
        )

    def test_wrong_level_type_does_not_confirm_approval(self):
        self.simulate("level")
        self.assertIn(
            "access_level", self.rows["requests.projects.second.approve"]["differences"]
        )
        self.assertEqual(self.rows["requests.projects.member"]["status"], "blocked")

    def test_restart_loss_is_recorded(self):
        rows = self.simulate("lost")
        self.assertEqual(
            driver.drift(rows),
            ["requests.groups.direct.maintainer", "requests.groups.second"],
        )

    def test_source_visibility_precedes_queue_status(self):
        self.simulate("hidden")
        for kind in access.PRIVATE:
            prefix = "requests." + kind
            read = self.rows[prefix + ".source.outsider"]
            self.assertIn("visibility", read["differences"])
            self.assertFalse(read["public_source"])
            self.assertEqual(self.rows[prefix + ".outsider"]["status"], "blocked")
            self.assertEqual(self.rows[prefix + ".first.submit"]["status"], "blocked")
        self.simulate("unsupported")
        self.assertTrue(self.rows["requests.groups.source.outsider"]["public_source"])
        self.assertTrue(
            self.rows["restart.verify.requests.projects.source.maintainer"][
                "public_source"
            ]
        )

    def test_invalid_object_binding_blocks_public_calls(self):
        rows = self.simulate("alias")
        self.assertEqual(driver.summarize(rows)["difference"], 2)
        self.assertFalse(any("/22/" in path for _, _, path in self.calls))
        self.assertFalse(self.queue.can_decline("/api/v4/groups/11/access_requests/2"))

    def test_ambiguous_requesters_rejected(self):
        for uid in (0, True, 2):
            with self.assertRaises(ValueError):
                access.Requests(p.Journey(None, dict(IDS, maintainer=uid)), NAMES)

    def test_delete_is_scoped_to_the_public_fixture(self):
        self.simulate()
        tokens = {"owner": "synthetic", "outsider": "synthetic"}
        client = driver.exchange(None, tokens, requests=self.queue)
        path = "/api/v4/groups/22/access_requests/2"
        self.assertTrue(self.queue.can_decline(path))
        for actor, target in (
            ("owner", path + "?extra"),
            ("owner", path[:-1] + "3"),
            ("owner", path.replace("/22/", "/11/")),
            ("outsider", path),
            ("owner", path.replace("access_requests", "members")),
        ):
            with self.assertRaises(ValueError):
                client(actor, "DELETE", target, None)
        with self.assertRaises(ValueError):
            driver.exchange(None, tokens, member_id=2)("owner", "DELETE", path, None)


if __name__ == "__main__":
    unittest.main()
