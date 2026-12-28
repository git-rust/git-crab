"""Offline controls for W02 group and project sharing."""

from urllib.parse import urlsplit, parse_qs
import unittest

import projects as p
import projects_local as driver
import projects_shares as share

GID = 11
PID = 22
PERSIST = 23
RECIPIENT = 33
UID = 4
OWNER = 5
LOGIN = "labmaint"
TARGET = "w02-share-recipient"


def reply(body, status=200):
    headers = {"content-type": "application/json"}
    if isinstance(body, list):
        headers.update({"x-page": "1", "x-per-page": "1", "x-total": str(len(body))})
    return dict(
        body=body, status=status, headers=headers, empty=body is None, transport=True
    )


class Sharing(unittest.TestCase):
    def simulate(self, fault=None):
        grants = set()
        missing = reply(dict(message="not found"), 404)
        conflict = reply(dict(message="duplicate"), 409)
        target = dict(id=RECIPIENT, name=TARGET)
        account = dict(id=UID, username=LOGIN)
        objects = {
            GID: dict(id=GID, full_path=p.ROOT),
            PID: dict(id=PID, path_with_namespace=p.NESTED),
            PERSIST: dict(id=PERSIST, path_with_namespace=p.PERSONAL),
        }
        self.restart = False
        self.calls = []

        def http(actor, method, path, data):
            self.calls.append((actor, method, path))
            if self.restart:
                self.assertEqual(method, "GET")
            parts = urlsplit(path)
            route = parts.path.split("/")
            query = parse_qs(parts.query)
            if path == "/api/v4/groups":
                self.assertEqual(
                    data, dict(path=TARGET, name=TARGET, visibility="private")
                )
                return reply(
                    dict(
                        data,
                        id=GID if fault == "alias" else RECIPIENT,
                        parent_id=None,
                        full_path=TARGET,
                    ),
                    201,
                )
            kind = route[3]
            key = int(route[4])
            extra = "/".join(route[5:])
            if method == "POST":
                self.assertEqual(actor, "owner")
                if extra == "members":
                    if data.get("user_id") == OWNER:
                        self.assertEqual((key, data["access_level"]), (RECIPIENT, 50))
                        return reply(dict(id=OWNER, access_level=50), 201)
                    self.assertEqual(
                        (key, data), (RECIPIENT, dict(user_id=UID, access_level=40))
                    )
                    return reply(dict(account, access_level=40), 201)
                self.assertEqual(extra, "share")
                self.assertEqual(
                    data,
                    dict(group_id=RECIPIENT, group_access=30, expires_at="2099-12-31"),
                )
                if key in grants:
                    return conflict if fault != "duplicate" else reply({}, 201)
                grants.add(key)
                if kind == "groups":
                    link = dict(
                        group_id=RECIPIENT,
                        group_name=TARGET,
                        group_full_path=TARGET,
                        group_access_level=30,
                        expires_at=data["expires_at"],
                    )
                    if fault == "expires":
                        link["expires_at"] = None
                    return reply(dict(id=key, shared_with_groups=[link]), 201)
                return reply(
                    dict(data, group_id=GID) if fault == "misdirect" else data, 201
                )
            if method == "DELETE":
                self.assertEqual(actor, "outsider" if key == RECIPIENT else "owner")
                self.assertIsNone(data)
                if key == RECIPIENT:
                    self.assertEqual(
                        (kind, extra), ("groups", f"shared_projects/{PID}")
                    )
                    key = PID
                else:
                    self.assertEqual(extra, f"share/{RECIPIENT}")
                if key not in grants:
                    return missing
                if fault != "stale":
                    grants.remove(key)
                return reply(None, 204)
            self.assertEqual(method, "GET")
            if not extra:
                self.assertEqual(actor, "maintainer")
                return reply(objects[key]) if key in grants else missing
            if extra == f"members/all/{OWNER}":
                return reply(
                    dict(id=OWNER, access_level=50 if fault == "admin" else 30)
                )
            if extra.startswith("members"):
                if key == RECIPIENT:
                    self.assertEqual(extra, f"members/{UID}")
                    return reply(dict(account, access_level=40))
                if key not in grants or (
                    extra == f"members/{UID}" and fault != "direct"
                ):
                    return missing
                return reply(
                    dict(account, access_level=40 if fault == "uncapped" else 30)
                )
            self.assertEqual((query["page"], query["per_page"]), (["1"], ["1"]))
            if extra == "share_locations":
                self.assertEqual(query["search"], [TARGET])
                return reply([target])
            if extra in ("groups", "invited_groups"):
                if extra == "groups":
                    self.assertEqual(
                        (query["search"], query["with_shared"]), ([TARGET], ["true"])
                    )
                return reply([target] if key in grants else [])
            self.assertEqual(key, RECIPIENT)
            self.assertIn(extra, ("groups/shared", "projects/shared"))
            items = [
                objects[k] for k in grants if (k == GID) == (extra == "groups/shared")
            ]
            return reply([] if fault == "incoming" else items)

        journey = p.Journey(http, {"maintainer": UID, "owner": 1, "outsider": OWNER})
        journey.objects = {p.ROOT: GID, p.NESTED: PID, p.PERSONAL: PERSIST}
        self.links = share.Shares(journey, LOGIN)
        self.links.seed()
        self.links.verify("initial.verify")
        self.restart = True
        if fault == "lost":
            grants.clear()
        if fault == "restore":
            grants.add(GID)
        self.links.verify("restart.verify")
        self.rows = {r["selector"]: r for r in journey.rows}
        self.assertEqual(len(self.rows), len(journey.rows))
        self.assertEqual(
            len(self.calls), sum(r["status"] != "blocked" for r in journey.rows)
        )
        return journey.rows

    def test_permanent_and_removed_links(self):
        rows = self.simulate()
        self.assertEqual(driver.summarize(rows), {"observed": len(rows)})
        self.assertEqual(driver.drift(rows), [])
        self.assertLessEqual(p.SHARE_ROUTES, {r["route"] for r in rows})
        self.assertEqual(len(p.SHARE_ROUTES), 11)
        self.assertEqual(self.rows["shares.receiver.unlink"]["status"], 204)
        self.assertEqual(
            self.rows["restart.verify.shares.retain.effective"]["actual_level"], 30
        )
        self.assertEqual(
            self.rows["restart.verify.shares.recipient"]["actual_level"], 40
        )
        self.assertEqual(self.rows["restart.verify.shares.project.read"]["status"], 404)

    def test_no_aliasing_private_groups(self):
        self.simulate("alias")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.rows["shares.create"]["differences"], ["id"])
        self.assertFalse(
            self.links.allowed("owner", f"/api/v4/groups/{GID}/share/{GID}")
        )

    def test_grant_must_match_recipient(self):
        self.simulate("misdirect")
        self.assertIn("group_id", self.rows["shares.project.link"]["differences"])
        self.assertEqual(self.rows["shares.receiver.unlink"]["status"], "blocked")

    def test_preserve_expiry(self):
        self.simulate("expires")
        self.assertIn(
            "shared_with_groups", self.rows["shares.group.link"]["differences"]
        )

    def test_duplicates_and_stale_links(self):
        self.simulate("duplicate")
        self.assertIn("status", self.rows["shares.project.duplicate"]["differences"])
        self.simulate("stale")
        self.assertIn(
            "length", self.rows["shares.project.removed.outgoing"]["differences"]
        )

    def test_receiver_listing(self):
        self.simulate("incoming")
        self.assertIn(
            "length", self.rows["shares.receiver.active.incoming"]["differences"]
        )

    def test_role_is_capped_and_indirect(self):
        self.simulate("uncapped")
        self.assertIn(
            "access_level", self.rows["shares.group.active.effective"]["differences"]
        )
        self.simulate("direct")
        self.assertIn(
            "status", self.rows["shares.project.active.direct"]["differences"]
        )

    def test_restart_detects_lost_and_restored_links(self):
        self.assertIn("shares.retain.read", driver.drift(self.simulate("lost")))
        self.assertIn("shares.group.read", driver.drift(self.simulate("restore")))

    def test_receiver_is_not_source_admin(self):
        self.simulate("admin")
        self.assertIn(
            "access_level", self.rows["shares.receiver.limited"]["differences"]
        )
        self.assertEqual(self.rows["shares.receiver.unlink"]["status"], "blocked")

    def test_bound_deletions_only(self):
        self.simulate()
        tokens = {"owner": "synthetic", "maintainer": "synthetic"}
        client = driver.exchange(None, tokens, shares=self.links)
        route = f"/api/v4/projects/{PID}/share/{RECIPIENT}"
        self.assertTrue(self.links.allowed("owner", route))
        self.assertTrue(
            self.links.allowed(
                "outsider", f"/api/v4/groups/{RECIPIENT}/shared_projects/{PID}"
            )
        )
        self.assertFalse(
            self.links.allowed(
                "owner", f"/api/v4/groups/{RECIPIENT}/shared_projects/{PID}"
            )
        )
        self.assertFalse(self.links.allowed("outsider", route))
        for role, path in (
            ("owner", route + "?query"),
            ("owner", route + "/extra"),
            ("owner", f"/api/v4/groups/{RECIPIENT}/share/{GID}"),
            ("owner", f"/api/v4/groups/{RECIPIENT}/shared_projects/{PERSIST}"),
            ("maintainer", route),
        ):
            with self.assertRaises(ValueError):
                client(role, "DELETE", path, None)
        for key, other in (
            (True, RECIPIENT),
            (GID, False),
            (GID, 0),
            ("foo", RECIPIENT),
        ):
            with self.assertRaises(ValueError):
                p.target("DELETE /groups/:id/share/:group_id", key, other)


if __name__ == "__main__":
    unittest.main()
