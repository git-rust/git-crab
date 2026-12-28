"""Two disposable in-process HTTP origins. No Docker or external service."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import fixtures

NOW = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


class Store:
    def __init__(self, side):
        self.side = side
        self.fault = None
        self.users = {1: dict(id=1, username="root", is_admin=True)}
        self.auth = {"private-admin-"+side: 1}
        self.groups = {}
        self.projects = {}
        self.direct = {}
        self.inherited = {}
        self.issues = []
        self.calls = 0

    def request(self, method, path, body, token):
        self.calls += 1
        route = urlsplit(path)
        keys = route.path.removeprefix("/api/v4/").split("/")
        actor = self.auth.get(token)
        admin = actor == 1
        absent = (404, {"message": "private-response-text"})
        if keys == ["user"]:
            return (200, self.users[actor]) if actor in self.users else absent
        if admin and keys == ["users"] and method == "POST":
            uid = len(self.users)+1
            date = NOW + timedelta(hours=2) if self.fault == "clock" else NOW
            self.users[uid] = dict(id=uid, username=body["username"], is_admin=False, created_at=date.isoformat())
            return 201, self.users[uid]
        if admin and keys[0] == "users" and keys[2:] == ["personal_access_tokens"]:
            uid = int(keys[1])
            name = "a" if self.fault == "collision" else self.side
            pat = f"private-pat-{name}-{uid}"
            self.auth[pat] = 1 if self.fault == "swapped" else uid
            return 201, dict(token=pat, expires_at=body["expires_at"])
        if keys == ["groups"] and method == "POST":
            gid = len(self.groups)+1
            prefix = self.groups[body["parent_id"]]["full_path"] + "/" if "parent_id" in body else ""
            self.groups[gid] = dict(body, id=gid, full_path=prefix+body["path"])
            self.inherited[actor] = 50
            return 201, self.groups[gid]
        if keys[0] == "groups":
            if not keys[1].isdigit():
                return next(((200, g) for g in self.groups.values() if g["full_path"] == keys[1]), absent)
            row = self.groups[int(keys[1])]
            if keys[2:] == ["members"] and method == "POST":
                self.inherited[body["user_id"]] = body["access_level"]
                return 201, body
            if keys[2:] == ["projects"]:
                return 200, []
            if self.fault == "marker" and "description" in row:
                return 200, dict(row, description="other")
            return 200, row
        if keys == ["projects"] and admin and method == "GET":
            return 200, list(self.projects.values())[:1]
        if keys == ["projects"] and method == "POST":
            pid = len(self.projects)+1
            prefix = (self.groups[body["namespace_id"]]["full_path"] if "namespace_id" in body
                      else self.users[actor]["username"])
            self.projects[pid] = dict(body, id=pid, path_with_namespace=prefix+"/"+body["path"], owner=actor)
            return 201, self.projects[pid]
        if keys[0] != "projects":
            return absent
        pid = int(keys[1])
        project = self.projects[pid]
        if not keys[2:]:
            if (admin or actor == project["owner"] or project["visibility"] == "public"
                    or actor and project["visibility"] == "internal" or project["path"] == "private"
                    and (actor in self.direct or actor in self.inherited or self.fault == "visible")):
                return 200, project
            return absent
        if keys[2] == "members":
            if method == "POST":
                self.direct[body["user_id"]] = body["access_level"]
                return 201, body
            if method == "DELETE":
                if self.fault != "revoke":
                    del self.direct[int(keys[3])]
                return 204, None
            levels = self.direct | self.inherited if keys[3:] == ["all"] else self.direct
            return 200, [dict(id=uid, access_level=level) for uid, level in levels.items()
                         if self.fault != "missing_grant" or level != 30]
        if keys[2:] == ["issues"]:
            if method == "POST":
                author = 1 if self.fault == "author" else actor
                self.issues.append(dict(body, id=len(self.issues)+1, project_id=pid, author=dict(id=author)))
                return 201, self.issues[-1]
            query = parse_qs(route.query)
            size = int(query["per_page"][0])
            page = int(query["page"][0])
            if self.fault == "duplicate_page" and page == 2:
                return 200, self.issues[:1]
            return 200, self.issues[(page-1)*size:page*size]
        return absent


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_api(self):
        amount = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(amount)) if amount else None
        code, data = self.server.store.request(self.command, self.path, body, self.headers.get("PRIVATE-TOKEN"))
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if code != 204:
            self.wfile.write(json.dumps(data).encode())

    do_GET = do_POST = do_DELETE = handle_api


class TestPair(unittest.TestCase):
    def setUp(self):
        self.servers = []
        self.a, self.b = [self.new_server(name) for name in ("a", "b")]

    def new_server(self, name):
        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.servers.append(server)
        server.store = Store(name)
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        lease = fixtures.Lease(f"http://127.0.0.1:{server.server_port}", 1, name, name+"-pg", name+"-git")
        return fixtures.Origin(lease, lambda: lease, "private-admin-"+name)

    def run_pair(self, **args):
        return fixtures.provision(self.a, self.b, seed=35, clock=lambda: NOW, **args)

    def test_seed_twice_then_another_seed(self):
        first = self.run_pair()
        self.assertEqual(first["expires_at"], "2027-01-02")
        self.assertEqual(first["different_ids"]["projects"], 4)
        self.assertEqual(first["different_ids"]["users"], 6)
        self.assertNotEqual(first["markers"]["reference"], first["markers"]["candidate"])
        for sensitive in ("private-pat-", "private-admin-", "private-response-text", "password", "@example.org"):
            self.assertNotIn(sensitive, json.dumps(first) + repr(self.a))
        for seed in (35, 36):
            for server, side in zip(self.servers, ("a", "b"), strict=True):
                server.store = Store(side)
            result = fixtures.provision(self.a, self.b, seed=seed, clock=lambda: NOW)
            if seed == 35:
                self.assertEqual(first, result)
            else:
                self.assertNotEqual(first["plan_sha256"], result["plan_sha256"])
                self.assertNotEqual(first["observed_sha256"], result["observed_sha256"])

    def test_populated_pages(self):
        result = self.run_pair(profile="populated")
        self.assertEqual(result["graph"]["counts"]["issues"], 21)
        self.assertEqual(len(self.servers[1].store.issues), 21)

    def test_capacity_across_midnight(self):
        times = iter((NOW, NOW+timedelta(seconds=20)))
        result = fixtures.provision(self.a, self.b, seed=35, profile="capacity", clock=lambda: next(times))
        self.assertEqual(result["expires_at"], "2027-01-02")
        self.assertEqual(result["graph"]["counts"]["issues"], 101)
        self.assertEqual([len(server.store.issues) for server in self.servers], [101, 101])

    def test_failures_never_credited_or_echoed(self):
        for fault, label in (("marker", "marker"), ("swapped", "swapped"), ("collision", "cross-origin"),
                             ("missing_grant", "membership"), ("clock", "clock"),
                             ("visible", "HTTP"), ("revoke", "HTTP"), ("author", "wrong issue"),
                             ("duplicate_page", "wrong issue")):
            with self.subTest(fault=fault):
                for server, name in zip(self.servers, ("a", "b"), strict=True):
                    server.store = Store(name)
                self.servers[1].store.fault = fault
                with self.assertRaisesRegex(fixtures.FixtureError, label) as error:
                    self.run_pair(profile="populated" if fault == "duplicate_page" else "small")
                self.assertNotIn("private-", str(error.exception))

    def test_shared_backend_refused(self):
        self.servers[0].store.auth[self.b.admin] = 1
        self.servers[1].store = self.servers[0].store
        with self.assertRaisesRegex(fixtures.FixtureError, "HTTP"):
            self.run_pair()
        self.assertEqual(len(self.servers[0].store.users), 7)

    def test_no_reseed_into_an_existing_tenant(self):
        self.run_pair()
        with self.assertRaisesRegex(fixtures.FixtureError, "HTTP"):
            self.run_pair()
        self.assertEqual(len(self.servers[0].store.users), 7)

    def test_external_targets_are_refused_before_any_connection(self):
        with patch.object(fixtures.client, "request", side_effect=AssertionError):
            for base in ("http://example.org:9000", "http://localhost:9000", "http://127.0.0.1:1023",
                         "http://127.0.0.1:65536", "http://127.0.0.1:3000/api", "https://127.0.0.1:9001"):
                with self.subTest(base=base), self.assertRaisesRegex(fixtures.FixtureError, "loopback"):
                    self.b = replace(self.b, lease=replace(self.b.lease, base=base))
                    self.run_pair()

    def test_overlapping_resources_are_refused_before_any_connection(self):
        with patch.object(fixtures.client, "request", side_effect=AssertionError):
            for attr in ("owner", "base", "database", "repositories"):
                with self.subTest(attr=attr), self.assertRaisesRegex(fixtures.FixtureError, "overlapping"):
                    b = replace(self.b, lease=replace(self.b.lease, **{attr: getattr(self.a.lease, attr)}))
                    fixtures.provision(self.a, b, seed=1)
            with self.assertRaisesRegex(fixtures.FixtureError, "shared credential"):
                fixtures.provision(self.a, replace(self.b, admin=self.a.admin), seed=1)

    def test_live_lease_rechecked_before_writes(self):
        own = self.a.lease
        self.a = replace(self.a, verify=lambda: own if self.servers[0].store.calls < 3 else self.b.lease)
        with self.assertRaisesRegex(fixtures.FixtureError, "lease changed"):
            self.run_pair()
        self.assertEqual(len(self.servers[0].store.users), 1)

    def test_clock_bounds(self):
        times = iter((NOW, NOW+timedelta(seconds=601)))
        with self.assertRaisesRegex(fixtures.FixtureError, "deadline"):
            fixtures.provision(self.a, self.b, seed=35, clock=lambda: next(times))

    def test_profile_and_shard_boundaries(self):
        capacity = fixtures.plan(35, "capacity")
        self.assertEqual(capacity["counts"]["issues"], 101)
        self.assertEqual(capacity["planned_only"]["git"], dict(commits=64, branches=32, file_bytes=8192))
        self.assertNotEqual(capacity["groups"]["root"], fixtures.plan(35, "capacity", shard=1)["groups"]["root"])
        for seed in (-1, True, 2**32, "13"):
            with self.assertRaisesRegex(fixtures.FixtureError, "invalid"):
                fixtures.plan(seed)


if __name__ == "__main__":
    unittest.main()
