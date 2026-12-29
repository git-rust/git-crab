"""Local F04 project and group bot lifecycle controls."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fixtures
import fixtures_bot as bots
import fixtures_local as local
import ledger


class Tenant:
    def __init__(self, side):
        self.side = side
        self.tokens = {"owner": side, "anonymous": ""}
        self.origin = SimpleNamespace(lease=SimpleNamespace(admin_id=3))
        self.ids = dict(users=dict(owner=2), groups=dict(team=12), projects=dict(private=14, personal=15))
        self.expiry = "2027-01-01"
        self.commits = ["a"*40]
        self.project = "/projects/14"
        self.issued = {}
        self.current = None
        self.deleted = []
        self.calls = []

    def request(self, role, method, path, body=None, *, status=200, shape=dict):
        if role != "owner":
            raise AssertionError("wrong issuer")
        self.calls.append((method, path))
        scope = "group" if path.startswith("/groups/") else "project"
        uid = 21 if scope == "group" else 20
        if method == "POST":
            if status == 201:
                if body != dict(name="fixture-" + scope, scopes=["read_api"], expires_at=self.expiry, access_level=20):
                    raise AssertionError("unexpected bot grant")
            elif path != self.current + "/rotate" or body != dict(expires_at=self.expiry):
                raise AssertionError("wrong rotation")
            index = len(self.issued) + 1
            base = path.split("/access_tokens")[0] + "/access_tokens"
            self.current = base + "/" + str(index)
            row = dict(id=index, user_id=uid, name="fixture-" + scope, resource_type=scope, access_level=20,
                       resource_id=12 if scope == "group" else 14, active=True, revoked=False,
                       expires_at=self.expiry, scopes=["read_api"])
            self.issued[self.current] = row
            return dict(row, token=self.side + "-private-" + str(index))
        if method == "DELETE" and status == 204 and path == self.current:
            self.current = None
            self.deleted.append(path)
            return None
        elif method == "GET":
            return dict(self.issued[path])
        else:
            raise AssertionError("unexpected request")

    def _exchange(self, role, method, path):
        if role != "bot" or method != "GET":
            raise AssertionError("unexpected bot operation")
        if not self.current or self.tokens[role] != self.side + "-private-" + self.current.split("/")[-1]:
            return 401, {}
        if path == "/user":
            return 200, dict(id=self.issued[self.current]["user_id"], bot=True, is_admin=False)
        if path == self.project:
            return 200, dict(id=14)
        if path == "/projects/15":
            return 404, {}
        if path == self.project + "/repository/branches/main":
            return 200, dict(name="main", can_push=False, commit=dict(id=self.commits[0]))
        raise AssertionError("unexpected resource")


class BotCycle(unittest.TestCase):
    def setUp(self):
        self.fresh_pair()

    def fresh_pair(self):
        self.a, self.b = self.pair = [Tenant(side) for side in fixtures.SIDES]
        self.rows = {}

    def test_two_scopes_two_origins_rotate_then_revoke(self):
        bots.cycle(self.pair, self.rows)
        self.assertEqual(bots.differences(self.rows), [])
        for tenant in self.pair:
            self.assertEqual(tenant.deleted, ["/projects/14/access_tokens/2", "/groups/12/access_tokens/4"])
            self.assertEqual(tenant.tokens, {"owner": tenant.side, "anonymous": ""})
            for scope in ("project", "group"):
                for phase in ("issued", "rotated", "replaced", "revoked"):
                    self.assertEqual(self.rows[tenant.side][scope][phase], bots.expected(phase))
        self.assertNotIn(b"-private-", ledger.encode(self.rows))

    def test_reject_changed_grant_reused_secret_or_switched_actor(self):
        for key, value in (("scopes", ["api"]), ("access_level", 40), ("user_id", 2), ("user_id", 77),
                           ("active", 1), ("id", True), ("resource_id", 15), ("token", "reference-private-1"),
                           ("token", "candidate"), ("token", "x\ninvalid")):
            self.fresh_pair()
            give = self.b.request

            def change(*args, **kwargs):
                raw = give(*args, **kwargs)
                if args[1] == "POST" and (args[2].endswith("rotate") or key == "token"):
                    return dict(raw, **{key: value})
                return raw

            with self.subTest(key=key), patch.object(self.b, "request", side_effect=change), \
                    self.assertRaises(fixtures.FixtureError):
                bots.cycle(self.pair, self.rows)
            self.assertNotIn("bot", self.b.tokens)

    def test_readback_cannot_return_a_secret(self):
        give = self.a.request

        def leak(*args, **kwargs):
            raw = give(*args, **kwargs)
            return dict(raw, token="hidden") if args[1] == "GET" else raw

        with patch.object(self.a, "request", side_effect=leak), self.assertRaises(fixtures.FixtureError):
            bots.cycle(self.pair, self.rows)
        self.assertNotIn(b"hidden", ledger.encode(self.rows))

    def test_swapped_user_or_wrong_tip_is_not_an_observation(self):
        for target, body in (("/user", {"id": 2, "bot": True}), ("/user", {"id": 20, "bot": False}),
                             ("/projects/14", {"id": 15}), ("/projects/14/repository/branches/main",
                              dict(name="main", can_push=False, commit=dict(id="b"*40)))):
            self.fresh_pair()
            ask = self.a._exchange
            with self.subTest(target=target), patch.object(self.a, "_exchange", side_effect=lambda r, m, p:
                    (200, body) if p == target else ask(r, m, p)), self.assertRaises(fixtures.FixtureError):
                bots.cycle(self.pair, self.rows)
            self.assertNotIn("bot", self.a.tokens)

    def test_unexpected_personal_project_access_is_preserved(self):
        ask = self.b._exchange

        def probe(role, method, path):
            code, data = ask(role, method, path)
            return (200, {"id": 15}) if code == 404 else (code, data)

        with patch.object(self.b, "_exchange", side_effect=probe):
            bots.cycle(self.pair, self.rows)
        delta = bots.differences(self.rows)
        self.assertEqual(len(delta), 4)
        self.assertTrue(all(d["side"] == "candidate" and d["probe"] == "personal" for d in delta))

    def test_replay_rejects_malformed_or_missing_steps(self):
        bots.cycle(self.pair, self.rows)
        for patch_row in ({"user": True}, {"main": 199}, {"token": "private"}, {"can_push": 0},
                          {"can_push": None}, {"user": 401}):
            rows = deepcopy(self.rows)
            rows["candidate"]["group"]["issued"].update(patch_row)
            with self.assertRaises(ValueError):
                bots.differences(rows)
        del self.rows["reference"]["project"]["replaced"]
        with self.assertRaises(ValueError):
            bots.differences(self.rows)

    def test_equal_failures_on_both_sides_block_the_fixture(self):
        bots.cycle(self.pair, self.rows)
        for side in fixtures.SIDES:
            self.rows[side]["group"]["revoked"]["user"] = 200
        graph = fixtures.plan(35)
        access = {s: graph["roles"] for s in fixtures.SIDES}
        report = local.report(graph, access, "a"*64, bot=self.rows)
        self.assertEqual((report["format_version"], report["outcome"], len(report["differences"])), (5, "difference", 2))
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertFalse(report["paired"])
        with self.assertRaises(ValueError):
            local.report(graph, access, "a"*64, bot=self.rows, expiry={})

    def test_replay_rebuilds_verdict_before_accepting_new_receipt(self):
        bots.cycle(self.pair, self.rows)
        graph = fixtures.plan(35)
        access = {s: deepcopy(graph["roles"]) for s in fixtures.SIDES}
        access["reference"]["admin"]["personal"] = 404
        report = local.report(graph, access, "b"*64, bot=self.rows)
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"observed.json"
        path.write_bytes(ledger.encode(report))
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="b"*64, verify=path,
                               admin_cycle=False, share_cycle=False, expiry_cycle=False, bot_cycle=True,
                               sha256=ledger.digest(path.read_bytes()))
        self.assertEqual(local.verify(args), report)
        report["bot_cycle"]["candidate"]["project"]["rotated"]["can_push"] = True
        path.write_bytes(ledger.encode(report))
        with self.assertRaisesRegex(ValueError, "receipt"):
            local.verify(args)
        args.sha256 = ledger.digest(path.read_bytes())
        with self.assertRaisesRegex(ValueError, "changed access evidence"):
            local.verify(args)

    def test_rotation_cannot_reissue_same_credential(self):
        give = self.a.request

        def reuse(*args, **kwargs):
            raw = give(*args, **kwargs)
            return dict(raw, token="reference-private-1") if args[2].endswith("/rotate") else raw

        with patch.object(self.a, "request", side_effect=reuse), self.assertRaises(fixtures.FixtureError):
            bots.cycle(self.pair, self.rows)
        self.assertNotIn("bot", self.a.tokens)
        self.assertEqual(self.b.calls, [])
