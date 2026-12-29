"""Exercise F04 service accounts independently of access-token bots."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import fixtures
import fixtures_group_share as groups
import fixtures_local as local
import fixtures_service as service
import ledger


class Tenant:
    request = fixtures.Tenant.request
    project = "/projects/30"
    expiry = "2031-01-03"

    def __init__(self, side, graph):
        self.side, self.graph = side, graph
        self.origin = SimpleNamespace(lease=SimpleNamespace(admin_id=1))
        self.ids = dict(users=dict(owner=2), projects=dict(private=30, personal=31, company=32))
        self.tokens = dict(owner="member", admin="admin")
        self.identity = dict(id=9, username=graph["groups"]["root"]["path"] + "service", external=True)
        self.pat = dict(id=12, token=side + "-sensitive", user_id=9, scopes=["read_api"], expires_at=self.expiry,
                        active=True, revoked=False)
        self.created = self.granted = self.revoked = False
        self.overrides = {}
        self.calls = []

    def _exchange(self, role, method, path, body=None):
        key = role, method, path
        self.calls.append(key)
        if key in self.overrides:
            return self.overrides[key]
        if path == "/service_accounts":
            if role != "admin":
                return (401 if role == "anonymous" else 403), {}
            if method == "GET":
                return 200, [self.identity] if self.created else []
            if method == "POST" and body == dict(username=self.identity["username"]):
                self.created = True
                return 201, self.identity
        if key == ("admin", "POST", "/users/9/personal_access_tokens"):
            if body["scopes"] == ["read_api"] and body["expires_at"] == self.expiry:
                return 201, self.pat
        if key == ("owner", "POST", self.project + "/members") and body == dict(user_id=9, access_level=20):
            self.granted = True
            return 201, dict(id=9, access_level=20)
        if key == ("owner", "DELETE", self.project + "/members/9"):
            self.granted = False
            return 204, None
        if key == ("admin", "DELETE", "/personal_access_tokens/12"):
            self.revoked = True
            return 204, None
        if role == "service" and method == "GET" and self.tokens[role] == self.pat["token"]:
            if self.revoked:
                return 401, {}
            if path == "/user":
                return 200, dict(self.identity, is_admin=False)
            if path == self.project and self.granted:
                return 200, dict(id=30)
            if path in (self.project, "/projects/31", "/projects/32"):
                return 404, {}
        raise AssertionError("unexpected service operation")


class Service(unittest.TestCase):
    def setUp(self):
        self.graph = fixtures.plan(35)
        self.access = {s: deepcopy(self.graph["roles"]) for s in fixtures.SIDES}
        self.a, self.b = self.pair = [Tenant(s, self.graph) for s in fixtures.SIDES]
        self.rows = {}

    def collect(self):
        service.cycle(self.pair, self.rows)
        return local.report(self.graph, self.access, "a"*64, service=self.rows)

    def test_issue_grant_remove_and_retire(self):
        result = self.collect()
        self.assertEqual((result["format_version"], result["differences"]), (7, []))
        for tenant in self.pair:
            self.assertTrue(tenant.revoked)
            self.assertFalse(tenant.granted)
            self.assertNotIn("service", tenant.tokens)
            self.assertEqual(tenant.calls.count(("service", "GET", "/user")), 4)
        self.assertNotIn(b"sensitive", ledger.encode(result))
        self.assertNotIn(self.a.identity["username"].encode(), ledger.encode(result))

    def test_unavailable_creation_keeps_both_denials_and_baseline(self):
        for tenant in self.pair:
            tenant.overrides["admin", "POST", "/service_accounts"] = (404, {})
            self.access[tenant.side]["admin"]["personal"] = 404
        result = self.collect()
        self.assertEqual(len(result["differences"]), 4)
        replayed = ledger.decode(ledger.encode(self.rows))
        self.assertEqual(service.differences(replayed), service.differences(self.rows))
        self.assertEqual(len(self.a.calls), 4)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])

    def test_reject_manufactured_phases_after_failed_creation(self):
        self.collect()
        self.rows["reference"]["create"] = 404
        with self.assertRaises(ValueError):
            service.differences(self.rows)

    def test_external_default_and_independent_user_are_mandatory(self):
        for update in (dict(id=1), dict(id=2), dict(id=True), dict(external=False), dict(token="unexpected")):
            with self.subTest(update=update), self.assertRaises(fixtures.FixtureError):
                self.a.overrides["admin", "POST", "/service_accounts"] = (201, self.a.identity | update)
                service.cycle(self.pair, {})

    def test_reject_preexisting_service_or_missing_creation(self):
        for rows in ([self.a.identity], []):
            self.a.overrides["admin", "GET", "/service_accounts"] = (200, rows)
            with self.assertRaises(fixtures.FixtureError):
                service.cycle(self.pair, {})

    def test_reject_wrong_scope_expiry_and_identity(self):
        for update in (dict(scopes=["api"]), dict(expires_at="2099-01-01"), dict(user_id=2), dict(active=1)):
            with self.subTest(update=update), self.assertRaises(fixtures.FixtureError):
                self.a.pat.update(update)
                service.cycle(self.pair, {})
            self.a = self.pair[0] = Tenant("reference", self.graph)

    def test_credential_reuse_across_origins_is_rejected(self):
        self.b.pat["token"] = self.a.pat["token"]
        with self.assertRaises(fixtures.FixtureError):
            self.collect()

    def test_cleanup_on_wrong_grant(self):
        self.a.overrides["owner", "POST", self.a.project + "/members"] = (201, dict(id=9, access_level=30))
        with self.assertRaises(fixtures.FixtureError):
            self.collect()
        self.assertTrue(self.a.revoked)
        self.assertIn(("owner", "DELETE", self.a.project + "/members/9"), self.a.calls)
        self.assertNotIn("service", self.a.tokens)

    def test_wrong_actor_or_project_cannot_be_counted(self):
        for path, row in (("/user", dict(self.a.identity, id=2)), ("/projects/31", dict(id=30))):
            tenant = Tenant("reference", self.graph)
            tenant.overrides["service", "GET", path] = 200, row
            with self.assertRaises(fixtures.FixtureError):
                service.cycle([tenant, self.b], {})
            self.assertTrue(tenant.revoked)

    def test_never_accept_symmetric_visibility_after_removal(self):
        self.collect()
        for side in fixtures.SIDES:
            self.rows[side]["removed"]["private"] = 200
        self.assertEqual(len(service.differences(self.rows)), 2)

    def test_strict_receipt_and_verdict_replay(self):
        self.b.overrides["owner", "GET", "/service_accounts"] = 200, []
        result = self.collect()
        self.assertEqual(len(result["differences"]), 1)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "report.json"
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="a"*64, verify=path,
                               admin_cycle=False, share_cycle=False, bot_cycle=False, expiry_cycle=False,
                               service_cycle=True)
        for record in (result, dict(result, differences=[])):
            path.write_bytes(ledger.encode(record))
            args.sha256 = ledger.digest(path.read_bytes())
            if record is result:
                self.assertEqual(local.verify(args), result)
            else:
                with self.assertRaises(ValueError):
                    local.verify(args)
        for update in (dict(create=True), dict(admin=999), dict(token="secret"), dict(granted=None)):
            rows = deepcopy(self.rows)
            rows["candidate"].update(update)
            with self.assertRaises(ValueError):
                service.differences(rows)

    def test_mixed_cycles_fail(self):
        self.collect()
        other = {s: {phase: groups.expected(phase) for phase in groups.PHASES} for s in fixtures.SIDES}
        with self.assertRaisesRegex(ValueError, "choose one access cycle"):
            local.report(self.graph, self.access, "a"*64, service=self.rows, group_share=other)
