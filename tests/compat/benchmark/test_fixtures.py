"""Two disposable in-process HTTP origins. No Docker or external service."""
import base64
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, unquote, urlsplit

import fixtures
import fixtures_local

NOW = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


class Repository:
    def __init__(self, side):
        self.side = side
        self.history = []
        self.trees = {}
        self.refs = {}
        self.removed = []

    def request(self, method, keys, query, body, owner, reporter, fault):
        missing = (404, {"message": "private-response-text"})
        if not (owner or reporter and method == "GET" or fault == "git_visible"):
            return missing
        if keys == ["commits"] and method == "POST":
            branch = body["branch"]
            parent = self.refs.get(branch)
            oid = hashlib.sha256(f"{self.side}/{len(self.history)}".encode()).hexdigest()[:40]
            tree = self.trees.get(parent, {}).copy()
            for action in body["actions"]:
                path = action["file_path"]
                if action["action"] == "delete" and path in tree:
                    del tree[path]
                elif action["action"] == "create" and path not in tree and action["encoding"] == "base64":
                    raw = base64.b64decode(action["content"], validate=True)
                    digest = hashlib.sha256(raw).hexdigest()
                    tree[path] = dict(file_path=path, size=len(raw), content_sha256=digest, blob_id=digest[:40],
                                      last_commit_id=oid, content=action["content"], encoding="base64")
                else:
                    return 400, {}
            self.refs[branch] = oid
            self.trees[oid] = tree
            commit = dict(id=oid, title=body["commit_message"], parent_ids=[parent] if parent else [])
            self.history.insert(0, commit)
            return 201, dict(commit, id="bad") if fault == "bad_oid" else commit
        if keys == ["commits"]:
            if query.get("ref_name") != ["main"]:
                return missing
            rows = [dict(item) for item in self.history]
            if fault == "wrong_parent":
                rows[0]["parent_ids"] = []
            if fault == "wrong_title":
                rows[0]["title"] = "private-response-text"
            if fault == "extra_commit":
                rows.append(rows[0])
            return 200, rows
        if keys[0] == "branches":
            if method == "POST":
                name = body["branch"]
                if name in self.refs or body["ref"] not in self.trees:
                    return 400, {}
                self.refs[name] = body["ref"]
                return 201, dict(name=name, commit=dict(id=self.refs[name]))
            if len(keys) == 1:
                rows = [dict(name=name, commit=dict(id=tip)) for name, tip in self.refs.items()]
                if fault == "wrong_tip":
                    rows[0]["commit"]["id"] = self.history[-1]["id"]
                return 200, rows
            name = keys[1]
            if name not in self.refs:
                return missing
            if method == "DELETE":
                if fault != "retained_ref":
                    self.removed.append(name)
                    del self.refs[name]
                return 204, None
            return 200, dict(name=name, commit=dict(id=self.refs[name]))
        ref = query["ref"][0]
        oid = self.refs.get(ref, ref)
        tree = self.trees.get(oid, {})
        if keys == ["tree"]:
            rows = [dict(path=path, type="blob", id=entry["blob_id"]) for path, entry in tree.items()]
            if fault == "extra_file":
                rows.append(dict(path="unexpected.bin", type="blob", id="0"*40))
            if fault == "wrong_blob":
                rows[0]["id"] = "a"*40
            return 200, rows
        if keys[0] == "files":
            path = unquote(keys[1])
            if path not in tree and ((fault == "retained_file" and ref in self.trees)
                                     or (fault == "stale_resolves" and ref == "retired")):
                tree = self.trees[self.refs["main"]]
            if path not in tree:
                return missing
            row = dict(tree[path], ref=ref, commit_id=oid)
            if fault == "corrupt_file" and ref == "main":
                row["content"] = base64.b64encode(bytes(row["size"])).decode()
            if fault == "bad_base64":
                row["content"] += "!"
            if fault == "wrong_digest":
                row["content_sha256"] = "0"*64
            if fault == "lost_original" and oid == self.history[-1]["id"]:
                return missing
            if fault == "wrong_last_commit":
                row["last_commit_id"] = self.history[-1]["id"]
            return 200, row
        return missing


class Store:
    def __init__(self, side):
        self.side = side
        self.fault = None
        self.users = {1: dict(id=1, username="root", is_admin=True)}
        self.auth = {"private-admin-"+side: 1}
        self.groups = {}
        self.projects = {}
        self.direct = {}
        self.dates = {}
        self.inherited = {}
        self.sibling = {}
        self.share = None
        self.issues = []
        self.issue_start = NOW
        self.repository = Repository(side)
        self.fork = None
        self.fork_polls = 0
        self.calls = 0
        self.changes = []

    def cli(self, command, name):
        self.changes.append((command, name))
        if command == "create-user":
            uid = len(self.users)+1
            self.users[uid] = dict(id=uid, username=name)
            token = "private-cli-" + self.side + name
            self.auth[token] = uid
            return token.encode()
        user = next(row for row in self.users.values() if row["username"] == name)
        if command == "grant-instance-admin":
            user["is_admin"] = True
            if self.fault == "secret_membership":
                self.direct[user["id"]] = 10
            if self.fault == "changed_identity":
                user["id"] += 100
            if self.fault == "cli_error":
                raise RuntimeError("private-control-failure")
        elif command == "revoke-instance-admin" and self.fault != "failed_revoke":
            user.pop("is_admin")
        return b""

    def request(self, method, path, body, token):
        self.calls += 1
        route = urlsplit(path)
        keys = route.path.removeprefix("/api/v4/").split("/")
        actor = self.auth.get(token)
        user = self.users.get(actor, {})
        admin = user.get("is_admin", False)
        absent = (404, {"message": "private-response-text"})
        if user.get("state") == "blocked" and self.fault != "blocked_leak":
            return 403, {"message": "private-response-text"}
        if keys == ["user"]:
            if self.fault == "missing_time" and not admin:
                return 200, dict(self.users[actor], created_at=None)
            return (200, self.users[actor]) if actor in self.users else absent
        if admin and keys == ["users"] and method == "POST":
            uid = len(self.users)+1
            date = NOW + timedelta(hours=2) if self.fault == "clock" else NOW
            if self.fault == "future_creation":
                date += timedelta(seconds=20)
            elif self.fault == "creation_offset":
                date = (NOW+timedelta(seconds=5)).astimezone(timezone(timedelta(hours=9)))
            self.users[uid] = dict(id=uid, username=body["username"], is_admin=False, created_at=date.isoformat())
            if self.fault == "compact_creation":
                return 201, dict(id=uid, username=body["username"], is_admin=False)
            if self.fault == "time_disagreement":
                return 201, dict(self.users[uid], created_at=(date+timedelta(seconds=1)).isoformat())
            return 201, self.users[uid]
        if admin and keys[0] == "users" and keys[2:] == ["personal_access_tokens"]:
            uid = int(keys[1])
            name = "a" if self.fault == "collision" else self.side
            pat = f"private-pat-{name}-{uid}"
            self.auth[pat] = 1 if self.fault == "swapped" else uid
            return 201, dict(token=pat, expires_at=body["expires_at"])
        if admin and keys[0] == "users":
            account = self.users[int(keys[1])]
            if keys[2:] in (["block"], ["unblock"]) and method == "POST":
                self.changes.append(keys[2])
                if self.fault != "no_block":
                    account["state"] = "blocked" if keys[2] == "block" else "active"
                return 201, True
            return 200, dict(account, state=account.get("state", "active"))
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
            if row["path"] == "empty" and keys[2:3] == ["members"]:
                if method == "POST":
                    self.changes.append("join")
                    self.sibling[body["user_id"]] = body["access_level"]
                    return 201, body
                uid = int(keys[3])
                if method == "DELETE":
                    self.changes.append("leave")
                    if self.fault != "lost_cleanup":
                        self.sibling.pop(uid)
                    return 204, None
                if uid in self.sibling:
                    return 200, dict(self.users[uid], access_level=self.sibling[uid])
                return absent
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
        if keys[2:] == ["share"] and method == "POST" and actor == project["owner"]:
            self.changes.append("share")
            group = self.groups[body["group_id"]]
            cap = 30 if self.fault == "wrong_cap" else body["group_access"]
            self.share = dict(group_id=group["id"], group_full_path=group["full_path"], group_access_level=cap)
            return 201, body
        if keys[2:3] == ["share"] and method == "DELETE" and int(keys[3]) == self.share["group_id"]:
            self.changes.append("unshare")
            self.share = None
            return 204, None
        granted = self.share is not None or self.fault == "stale_share" and "unshare" in self.changes
        shared = actor in self.sibling and granted and project["path"] == "private"
        if keys[2:] == ["fork"] and method == "POST" and actor == project["owner"] and self.repository.history:
            fid = len(self.projects)+1
            parent = dict(id=pid, path_with_namespace=project["path_with_namespace"])
            if self.fault == "wrong_origin":
                parent["id"] = fid
            path = self.users[actor]["username"]+"/"+body["path"]
            self.projects[fid] = dict(body, id=fid, path_with_namespace=path, owner=actor, forked_from_project=parent,
                                      import_status="scheduled")
            self.fork = self.repository if self.fault == "linked_refs" else deepcopy(self.repository)
            return 201, self.projects[fid]
        if not keys[2:]:
            if actor == project["owner"] and project["path"] == "private":
                return 200, dict(project, shared_with_groups=[self.share] if self.share else [])
            if shared or self.fault == "share_fork" and granted and actor in self.sibling:
                return 200, project
            if user.get("username") == "f04operator" and admin and self.fault == "wrong_probe":
                return 200, dict(project, id=1000)
            if user.get("username") == "f04outsider" and self.fault == "cycle_leak":
                return 200, project
            if (user.get("username") == "f04operator" and self.fault == "cycle_leak"
                    and ("revoke-instance-admin", "f04operator") in self.changes):
                return 200, project
            if admin and self.fault == "non_member_admin" and project["visibility"] == "private":
                return absent
            if self.fault == "fork_visible_to_guest" and "forked_from_project" in project and self.direct.get(actor) == 10:
                return 200, project
            if (admin or actor == project["owner"] or project["visibility"] == "public"
                    or actor and project["visibility"] == "internal" or project["path"] == "private"
                    and (actor in self.direct or actor in self.inherited or self.fault == "visible")):
                if "import_status" in project:
                    self.fork_polls += 1
                    if self.fault == "fork_failed":
                        return 200, dict(project, import_status="failed")
                    if self.fault == "fork_stalled" or self.fault == "fork_delay" and self.fork_polls == 1:
                        return 200, dict(project, import_status="started")
                    return 200, dict(project, import_status="finished")
                return 200, project
            return absent
        if keys[2] == "members":
            if method in ("POST", "PUT") and "expires_at" in body:
                uid = body["user_id"] if method == "POST" else int(keys[3])
                expiry = body["expires_at"]
                self.changes.append((method, expiry))
                if method == "PUT" and uid not in self.direct:
                    return absent
                if expiry == "2026-12-31":
                    self.direct.pop(uid, None)
                    if self.fault != "expired_roster":
                        self.dates.pop(uid, None)
                elif expiry == "2027-01-02":
                    self.direct[uid] = body["access_level"]
                    self.dates[uid] = expiry
                else:
                    return 400, {}
                return (201 if method == "POST" else 200), dict(self.users[uid], access_level=body["access_level"],
                                                              expires_at=None if self.fault == "lost_date" else expiry)
            if method == "GET" and keys[-1].isdigit():
                uid = int(keys[-1])
                if uid in self.dates:
                    member = 1 if self.fault == "expiry_identity" else uid
                    days = None if self.fault == "missing_date" else self.dates[uid]
                    if self.fault == "short_date" and len(keys) == 4:
                        days = "2027-1-2"
                    if self.fault == "compact_date" and len(keys) == 5:
                        days = "20270102"
                    return 200, dict(self.users[uid], id=member, access_level=20, expires_at=days)
                if len(keys) == 4:
                    return absent
            if keys[3:4] == ["all"] and len(keys) == 5:
                uid = int(keys[4])
                if not granted or uid not in self.sibling:
                    return absent
                subject = self.users[uid]
                member = 1 if self.fault == "lost_identity" else uid
                return 200, dict(subject, id=member, access_level=30 if self.fault == "too_high" else 20)
            if method == "POST":
                self.direct[body["user_id"]] = body["access_level"]
                return 201, body
            if method == "DELETE":
                if self.fault != "revoke":
                    del self.direct[int(keys[3])]
                    self.dates.pop(int(keys[3]), None)
                return 204, None
            levels = self.direct | self.inherited if keys[3:] == ["all"] else self.direct
            if "forked_from_project" in project:
                levels = {project["owner"]: 50}
            return 200, [dict(id=uid, access_level=level) for uid, level in levels.items()
                         if self.fault != "missing_grant" or level != 30]
        if keys[2:] == ["issues"]:
            if method == "POST":
                author = 1 if self.fault == "author" else actor
                index = len(self.issues)
                iid = (101 if self.side == "a" else 507) + index*2
                created = self.issue_start + timedelta(milliseconds=index)
                self.issues.append(dict(body, id=index+1, iid=iid, project_id=pid, author=dict(id=author),
                                        created_at=created.isoformat(), updated_at=created.isoformat(), state="opened"))
                return 201, self.issues[-1]
            query = parse_qs(route.query)
            size = int(query["per_page"][0])
            page = int(query["page"][0])
            rows = self.issues[::-1]
            if self.fault == "duplicate_page" and page == 2:
                return 200, rows[:1]
            if self.fault == "issue_boundary":
                rows[size-1], rows[size] = rows[size], rows[size-1]
            return 200, rows[(page-1)*size:page*size]
        if keys[2] == "issues" and method == "GET":
            return next(((200, row) for row in self.issues if row["iid"] == int(keys[3])), absent)
        if keys[2] == "repository" and project["path"] == "private":
            if actor in self.dates and keys[3:] == ["branches", "main"]:
                return 200, dict(name="main", commit=dict(id=self.repository.refs["main"]),
                                 can_push=self.fault == "expiry_push")
            if shared and keys[3:] == ["branches", "main"]:
                tip = "0"*40 if self.fault == "wrong_branch" else self.repository.refs["main"]
                return 200, dict(name="main", commit=dict(id=tip), can_push=self.fault == "push_allowed")
            return self.repository.request(method, keys[3:], parse_qs(route.query), body,
                                           actor == project["owner"], self.direct.get(actor) == 20, self.fault)
        if keys[2] == "repository" and "forked_from_project" in project:
            return self.fork.request(method, keys[3:], parse_qs(route.query), body,
                                     actor == project["owner"], self.fault == "fork_visible",
                                     "corrupt_file" if self.fault == "fork_corrupt" else None)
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

    do_GET = do_POST = do_PUT = do_DELETE = handle_api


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

    def reset_stores(self):
        for server, side in zip(self.servers, ("a", "b"), strict=True):
            server.store = Store(side)

    def test_seed_twice_then_another_seed(self):
        for profile in fixtures.PROFILES:
            with self.subTest(profile=profile):
                self.reset_stores()
                first = self.run_pair(profile=profile)
                self.assertEqual(first["expires_at"], "2027-01-02")
                self.assertEqual(first["different_ids"]["projects"], 4)
                self.assertEqual(first["different_ids"]["users"], 6)
                self.assertNotEqual(first["markers"]["reference"], first["markers"]["candidate"])
                for sensitive in ("private-pat-", "private-admin-", "private-response-text", "password", "@example.org"):
                    self.assertNotIn(sensitive, json.dumps(first) + repr(self.a))
                self.reset_stores()
                self.assertEqual(first, self.run_pair(profile=profile))
                self.reset_stores()
                changed = fixtures.provision(self.a, self.b, seed=36, profile=profile, clock=lambda: NOW)
                for key in ("plan_sha256", "observed_sha256", "repository_sha256"):
                    self.assertNotEqual(first[key], changed[key])

    def test_local_diagnostic_never_credits_a_ce_pair(self):
        binary = Path(__file__)
        args = SimpleNamespace(binary=binary, binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                               profile="small", seed=35, shard=0, admin_cycle=False, share_cycle=False, expiry_cycle=False,
                               bot_cycle=False)
        result = self.run_pair()
        with patch.object(fixtures_local, "installation", side_effect=[nullcontext(self.a), nullcontext(self.b)]), \
                patch.object(fixtures, "provision", return_value=result) as provision:
            row = fixtures_local.run(args)
        provision.assert_called_once_with(self.a, self.b, seed=35, profile="small", shard=0)
        self.assertFalse(row["paired"])
        self.assertEqual(row["behavioral_passes"], 0)
        self.assertEqual(row["instances"], 2)
        self.assertEqual(row["repository_sha256"], result["repository_sha256"])
        self.assertNotIn("private-", json.dumps(row))
        self.assertEqual(row["outcome"], "local_match")
        self.assertEqual(row["differences"], [])
        self.assertEqual(row["access"], dict.fromkeys(fixtures.SIDES, result["graph"]["roles"]))
        self.assertEqual(self.replay(json.dumps(row))[0], 0)
        for key, value in (("different_ids", dict(row["different_ids"], projects=0)),
                           ("commits", 4), ("repository_sha256", "private-response-text")):
            with self.subTest(key=key):
                code, out, err = self.replay(json.dumps(dict(row, **{key: value})))
                self.assertEqual(code, 2)
                self.assertNotIn("private-response-text", out + err)

    def cli(self, *args):
        sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        argv = ["fixtures_local.py", "--binary-sha256", sha, "--seed", "35", *args]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                patch("sys.argv", argv), patch.object(fixtures_local.signal, "signal"):
            code = fixtures_local.main()
        return code, out.getvalue(), err.getvalue()

    def replay(self, data, receipt=None, *, cycle=False, share=False, expiry=False):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "visibility.json"
            path.write_bytes(data.encode())
            with patch.object(fixtures_local, "installation", side_effect=AssertionError) as install:
                result = self.cli("--verify", str(path), "--sha256", receipt or hashlib.sha256(data.encode()).hexdigest(),
                                  *(["--admin-cycle"] if cycle else []), *(["--share-cycle"] if share else []),
                                  *(["--expiry-cycle"] if expiry else []))
            install.assert_not_called()
            return result

    def run_cycle(self, flag="--admin-cycle", *, clock=lambda: NOW):
        def invoke(store, binary, command, name):
            self.assertEqual(binary, str(Path(__file__).resolve()))
            return store.cli(command, name)

        original = fixtures.provision
        origins = [nullcontext(fixtures_local.LocalOrigin(origin.lease, origin.verify, origin.admin,
                                                          server.store, Path(__file__).resolve()))
                   for origin, server in zip((self.a, self.b), self.servers, strict=True)]
        with patch.object(fixtures_local, "installation", side_effect=origins), \
                patch.object(fixtures_local.local.snapshot, "invoke", side_effect=invoke), \
                patch.object(fixtures, "provision", side_effect=lambda *a, **k: original(*a, clock=clock, **k)):
            code, data, error = self.cli("--binary", __file__, flag)
        for private in ("private-", "http:", "/projects/", "password", "@example.org"):
            self.assertNotIn(private, data + error)
        return code, data, error

    def expiry_run(self):
        return self.run_cycle("--expiry-cycle")

    def test_expiry_cycle_round_trip_at_year_boundary(self):
        code, data, error = self.expiry_run()
        self.assertEqual((code, error), (0, ""))
        row = json.loads(data)
        self.assertEqual(row["format_version"], 4)
        self.assertFalse(row["paired"])
        self.assertEqual(row["behavioral_passes"], 0)
        self.assertNotIn("2027-01-02", data)
        denied = dict(private=404, personal=404, main=404, can_push=None,
                      direct=404, direct_level=None, direct_days=None,
                      effective=404, effective_level=None, effective_days=None)
        allowed = dict(private=200, personal=404, main=200, can_push=False,
                       direct=200, direct_level=20, direct_days=2,
                       effective=200, effective_level=20, effective_days=2)
        for side, server in zip(fixtures.SIDES, self.servers, strict=True):
            self.assertEqual(row["expiry_cycle"][side], dict(before=denied, active=allowed, expired=denied,
                                                             renewed=allowed, revoked=denied))
            self.assertEqual(server.store.changes, [("POST", "2027-01-02"), ("PUT", "2026-12-31"),
                                                     ("POST", "2027-01-02")])
            self.assertFalse(server.store.dates)
        self.assertEqual(self.replay(data, expiry=True)[0], 0)
        self.assertEqual(self.replay(data, share=True)[0], 2)
        self.assertEqual(self.replay(data)[0], 2)

    def test_expiry_does_not_hide_baseline_failures(self):
        for server in self.servers:
            server.store.fault = "non_member_admin"
        code, data, _ = self.expiry_run()
        self.assertEqual(code, 1)
        row = json.loads(data)
        self.assertEqual(len(row["differences"]), 4)
        self.assertEqual(set(row["expiry_cycle"]), set(fixtures.SIDES))
        self.assertEqual(self.replay(data, expiry=True)[0], 1)

    def test_expiry_preserves_matching_faults_on_both_sides(self):
        for fault, phase, probe in (("expired_roster", "expired", "effective"),
                                    ("missing_date", "renewed", "direct_days"),
                                    ("expiry_push", "active", "can_push")):
            with self.subTest(fault=fault):
                self.reset_stores()
                for server in self.servers:
                    server.store.fault = fault
                code, data, _ = self.expiry_run()
                self.assertEqual(code, 1)
                row = json.loads(data)
                self.assertEqual([e["side"] for e in row["differences"]
                                  if e["phase"] == phase and e["probe"] == probe], list(fixtures.SIDES))
                self.assertEqual(self.replay(data, expiry=True)[0], 1)

    def test_expiry_cannot_accept_a_missing_date_or_wrong_identity_on_grant(self):
        for fault in ("lost_date", "expiry_identity"):
            with self.subTest(fault=fault):
                self.reset_stores()
                self.servers[0].store.fault = fault
                code, data, _ = self.expiry_run()
                self.assertEqual((code, data), (2, ""))

    def test_expiry_invalid_on_utc_rollover(self):
        def clock():
            return NOW + timedelta(seconds=int(bool(self.servers[0].store.dates)))

        code, data, error = self.run_cycle("--expiry-cycle", clock=clock)
        self.assertEqual((code, data), (2, ""))
        self.assertIn("UTC date changed", error)
        self.assertEqual(self.servers[0].store.changes, [("POST", "2027-01-02")])
        self.assertFalse(self.servers[1].store.changes)

    def test_expiry_rejects_noncanonical_direct_and_effective_dates(self):
        for fault in ("short_date", "compact_date"):
            self.reset_stores()
            for server in self.servers:
                server.store.fault = fault
            code, data, error = self.expiry_run()
            self.assertEqual((code, data), (2, ""))
            self.assertIn("invalid expiry date", error)
            self.assertNotIn("2027", error)

    def test_expiry_cycle_uses_injected_utc_instead_of_local_calendar(self):
        local = NOW.astimezone(timezone(timedelta(hours=9)))
        code, data, error = self.run_cycle("--expiry-cycle", clock=lambda: local)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(data)["behavioral_passes"], 0)
        self.assertEqual(self.servers[0].store.changes[1], ("PUT", "2026-12-31"))

    def test_expiry_replay_rejects_changed_renewal_or_missing_phase(self):
        data = self.expiry_run()[1]
        for key, value in (("direct_days", True), ("effective_days", "2"), ("effective_level", 10),
                           ("main", 404), ("can_push", 0), ("personal", 200)):
            with self.subTest(key=key):
                row = json.loads(data)
                row["expiry_cycle"]["candidate"]["renewed"][key] = value
                self.assertEqual(self.replay(json.dumps(row), expiry=True)[0], 2)
        row = json.loads(data)
        del row["expiry_cycle"]["reference"]["expired"]
        self.assertEqual(self.replay(json.dumps(row), expiry=True)[0], 2)
        self.assertEqual(self.replay(data, "0"*64, expiry=True)[0], 2)

    def test_share_cycle_requires_effective_role_and_isolated_fork(self):
        code, data, error = self.run_cycle("--share-cycle")
        self.assertEqual((code, error), (0, ""))
        row = json.loads(data)
        self.assertEqual(row["format_version"], 3)
        self.assertEqual(row["access"], dict.fromkeys(fixtures.SIDES, fixtures.plan(35)["roles"]))
        self.assertEqual(row["behavioral_passes"], 0)
        self.assertFalse(row["paired"])
        denied = dict(account="active", group_level=30, share_level=None, effective=404,
                      effective_level=None, user=200, private=404, personal=404, main=404, can_push=None)
        allowed = dict(denied, share_level=20, private=200, main=200, can_push=False,
                       effective=200, effective_level=20)
        blocked = dict(account="blocked", group_level=None, share_level=20, effective=None,
                       effective_level=None, user=403, private=403, personal=403, main=403, can_push=None)
        for side, server in zip(fixtures.SIDES, self.servers, strict=True):
            self.assertEqual(row["share_cycle"][side], dict(before=denied, shared=allowed,
                             blocked=blocked, restored=allowed, revoked=denied))
            self.assertEqual(server.store.sibling, {})
            self.assertIsNone(server.store.share)
            self.assertEqual(server.store.changes, ["join", "share", "block", "unblock", "unshare", "leave"])
        self.assertEqual(self.replay(data, share=True)[0], 0)
        self.assertEqual(self.replay(data, cycle=True)[0], 2)
        self.assertEqual(self.replay(data)[0], 2)

    def test_share_cycle_preserves_baseline_admin_differences(self):
        for server in self.servers:
            server.store.fault = "non_member_admin"
        code, data, _ = self.run_cycle("--share-cycle")
        self.assertEqual(code, 1)
        row = json.loads(data)
        self.assertEqual(len(row["differences"]), 4)
        self.assertTrue(all(d["role"] == "admin" for d in row["differences"]))
        self.assertEqual(set(row["share_cycle"]), set(fixtures.SIDES))
        self.assertEqual(self.replay(data, share=True)[0], 1)

    def test_share_cycle_detects_status_and_cap_regressions_even_on_both_origins(self):
        for fault, phase, probe in (("too_high", "shared", "effective_level"),
                                    ("push_allowed", "restored", "can_push"),
                                    ("blocked_leak", "blocked", "user"),
                                    ("stale_share", "revoked", "main"),
                                    ("share_fork", "shared", "personal")):
            with self.subTest(fault=fault):
                self.reset_stores()
                for server in self.servers:
                    server.store.fault = fault
                code, data, _ = self.run_cycle("--share-cycle")
                self.assertEqual(code, 1)
                row = json.loads(data)
                self.assertEqual([e["side"] for e in row["differences"]
                                  if e["phase"] == phase and e["probe"] == probe], list(fixtures.SIDES))
                self.assertNotIn("observed_sha256", row)
                self.assertEqual(self.replay(data, share=True)[0], 1)

    def test_share_cycle_missing_setup_or_cleanup_blocks_evidence(self):
        for fault in ("no_block", "lost_identity", "wrong_branch", "wrong_cap", "lost_cleanup"):
            with self.subTest(fault=fault):
                self.reset_stores()
                store = self.servers[0].store
                store.fault = fault
                code, data, _ = self.run_cycle("--share-cycle")
                self.assertEqual((code, data), (2, ""))
                self.assertEqual(store.changes[-2:], ["unshare", "leave"])
                if "block" in store.changes:
                    self.assertIn("unblock", store.changes)

    def test_share_cycle_replay_rejects_missing_or_inconsistent_controls(self):
        data = self.run_cycle("--share-cycle")[1]
        self.assertEqual(self.replay(data, receipt="b"*64, share=True)[0], 2)
        for key, value in (("share_level", None), ("group_level", 30.0), ("account", "blocked"),
                           ("main", 404), ("effective_level", 30), ("user", True), ("can_push", 0),
                           ("secret", "private-response-text")):
            with self.subTest(key=key):
                row = json.loads(data)
                row["share_cycle"]["reference"]["shared"][key] = value
                code, out, error = self.replay(json.dumps(row), share=True)
                self.assertEqual(code, 2)
                self.assertNotIn("private-response-text", out + error)
        row = json.loads(data)
        del row["share_cycle"]["candidate"]["revoked"]
        self.assertEqual(self.replay(json.dumps(row), share=True)[0], 2)
        self.reset_stores()
        self.assertEqual(self.replay(json.dumps(self.visibility_failure()), share=True)[0], 2)

    def test_admin_cycle_retains_original_matrix_and_checks_unrelated_nonmembers(self):
        code, data, error = self.run_cycle()
        self.assertEqual((code, error), (0, ""))
        row = json.loads(data)
        self.assertEqual(row["format_version"], 2)
        self.assertEqual(row["access"], dict.fromkeys(fixtures.SIDES, fixtures.plan(35)["roles"]))
        self.assertEqual(row["outcome"], "local_match")
        self.assertEqual(row["behavioral_passes"], 0)
        self.assertFalse(row["paired"])
        denied = dict(is_admin=False, member=False, private=404, personal=404)
        allowed = dict(is_admin=True, member=False, private=200, personal=200)
        for side, server in zip(fixtures.SIDES, self.servers, strict=True):
            self.assertEqual(row["cycle"][side], {
                phase: dict(operator=allowed if phase == "granted" else denied, outsider=denied)
                for phase in ("before", "granted", "revoked")})
            self.assertEqual(server.store.changes, [("create-user", "f04operator"), ("create-user", "f04outsider"),
                                                    ("grant-instance-admin", "f04operator"),
                                                    ("revoke-instance-admin", "f04operator")])
        self.assertEqual(self.replay(data, cycle=True)[0], 0)
        self.assertEqual(self.replay(data)[0], 2)

    def test_cycle_collects_both_denials_even_when_original_access_fails(self):
        for server in self.servers:
            server.store.fault = "non_member_admin"
        code, data, _ = self.run_cycle()
        self.assertEqual(code, 1)
        row = json.loads(data)
        self.assertEqual(row["outcome"], "difference")
        self.assertEqual(len(row["differences"]), 8)
        self.assertEqual([d for d in row["differences"] if "phase" in d], [
            dict(side=side, role="operator", phase="granted", project=project, status=404, expected=200)
            for side in fixtures.SIDES for project in ("private", "personal")])
        self.assertEqual(self.replay(data, cycle=True)[0], 1)

    def test_cycle_alone_can_block_when_outsider_or_revoked_admin_can_read(self):
        self.servers[1].store.fault = "cycle_leak"
        code, data, _ = self.run_cycle()
        self.assertEqual(code, 1)
        row = json.loads(data)
        self.assertEqual(len(row["differences"]), 8)
        self.assertTrue(all(d["side"] == "candidate" and d["expected"] == 404 and d["status"] == 200
                            for d in row["differences"]))
        self.assertNotIn("repository_sha256", row)
        self.assertEqual(self.replay(data, cycle=True)[0], 1)

    def test_cycle_invalid_states_and_lost_control_are_lab_errors(self):
        for fault in ("secret_membership", "wrong_probe", "failed_revoke", "changed_identity", "cli_error"):
            with self.subTest(fault=fault):
                self.reset_stores()
                self.servers[0].store.fault = fault
                code, data, _ = self.run_cycle()
                self.assertEqual((code, data), (2, ""))
                self.assertEqual(self.servers[0].store.changes[-1], ("revoke-instance-admin", "f04operator"))

    def test_cycle_rechecks_lease_before_local_grant(self):
        origin = fixtures_local.LocalOrigin(self.a.lease, self.b.verify, self.a.admin, {}, Path(__file__))
        with patch.object(fixtures_local.local.snapshot, "invoke") as invoke:
            with self.assertRaisesRegex(fixtures.FixtureError, "lease changed"):
                origin.cli("grant-instance-admin", "f04operator")
            invoke.assert_not_called()

    def test_cycle_cannot_replay_legacy_evidence(self):
        row = self.visibility_failure()
        self.assertEqual(self.replay(json.dumps(row), cycle=True)[0], 2)

    def test_cycle_replay_requires_all_phases_and_verified_grant_state(self):
        row = json.loads(self.run_cycle()[1])
        for key, value in (("is_admin", False), ("is_admin", 1), ("member", True), ("private", 404),
                           ("personal", 200.0), ("extra", "private-response-text")):
            with self.subTest(key=key):
                changed = deepcopy(row)
                changed["cycle"]["reference"]["granted"]["operator"][key] = value
                code, out, err = self.replay(json.dumps(changed), cycle=True)
                self.assertEqual(code, 2)
                self.assertNotIn("private-response-text", out + err)
        del row["cycle"]["candidate"]["revoked"]
        self.assertEqual(self.replay(json.dumps(row), cycle=True)[0], 2)

    def visibility_failure(self):
        for server in self.servers:
            server.store.fault = "non_member_admin"
        original = fixtures.provision
        with patch.object(fixtures_local, "installation", side_effect=[nullcontext(self.a), nullcontext(self.b)]), \
                patch.object(fixtures, "provision", side_effect=lambda *a, **k: original(*a, clock=lambda: NOW, **k)):
            code, data, error = self.cli("--binary", __file__)
        self.assertEqual(code, 1)
        self.assertIn("candidate admin personal HTTP 404, expected 200", error)
        self.assertTrue(data)
        for private in ("private-response-text", "private-admin-", "private-pat-", "http:", "/projects/", "password"):
            self.assertNotIn(private, data + error)
        return json.loads(data)

    def test_denials_retain_all_64_statuses_and_block_replay(self):
        row = self.visibility_failure()
        self.assertEqual(row["outcome"], "difference")
        self.assertFalse(row["paired"])
        self.assertEqual(row["behavioral_passes"], 0)
        self.assertNotIn("repository_sha256", row)
        expected = fixtures.plan(35)["roles"]
        expected["admin"].update(personal=404, private=404)
        self.assertEqual(row["access"], dict.fromkeys(fixtures.SIDES, expected))
        self.assertEqual(row["differences"], [
            dict(side=side, role="admin", project=alias, status=404, expected=200)
            for side in fixtures.SIDES for alias in ("private", "personal")])
        self.assertEqual(self.replay(json.dumps(row))[0], 1)

    def test_replay_rejects_malformed_or_relabelled_evidence(self):
        row = self.visibility_failure()
        for key, value in (("behavioral_passes", False), ("paired", True), ("outcome", "local_match"),
                           ("seed", 36), ("plan_sha256", "0"*64), ("binary_sha256", "f"*64),
                           ("differences", []), ("access", {}), ("extra", "private-response-text")):
            with self.subTest(key=key):
                code, out, err = self.replay(json.dumps(dict(row, **{key: value})))
                self.assertEqual(code, 2)
                self.assertNotIn("private-response-text", out + err)
        for value in (None, True, 404.0, 100, 600, "private-response-text", 200):
            with self.subTest(value=value):
                changed = deepcopy(row)
                changed["access"]["reference"]["admin"]["private"] = value
                code, out, err = self.replay(json.dumps(changed))
                self.assertEqual(code, 2)
                self.assertNotIn("private-response-text", out + err)
        data = json.dumps(row)
        self.assertEqual(self.replay(data, "0"*64)[0], 2)
        self.assertEqual(self.replay('{"paired":true,' + data[1:])[0], 2)
        del row["access"]["reference"]["guest"]
        self.assertEqual(self.replay(json.dumps(row))[0], 2)

    def test_incomplete_fixture_emits_no_access_evidence(self):
        with patch.object(fixtures_local, "installation", side_effect=[nullcontext(self.a), nullcontext(self.b)]), \
                patch.object(fixtures, "provision", side_effect=fixtures.FixtureError("lease changed")):
            code, out, err = self.cli("--binary", __file__)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("lease changed", err)

    def test_failed_teardown_supersedes_an_access_difference(self):
        @contextmanager
        def unexpected_ci():
            with self.assertRaises(fixtures.AccessMismatch):
                yield self.b
            raise fixtures.FixtureError("unexpected CI activity")

        self.servers[1].store.fault = "non_member_admin"
        original = fixtures.provision
        with patch.object(fixtures_local, "installation", side_effect=[nullcontext(self.a), unexpected_ci()]), \
                patch.object(fixtures, "provision", side_effect=lambda *a, **k: original(*a, clock=lambda: NOW, **k)):
            code, out, err = self.cli("--binary", __file__)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("unexpected CI activity", err)

    def test_local_binary_mismatch_refused_before_startup(self):
        args = SimpleNamespace(binary=Path(__file__), binary_sha256="0"*64, profile="small", seed=35, shard=0)
        with patch.object(fixtures_local, "installation", side_effect=AssertionError), \
                self.assertRaisesRegex(fixtures.FixtureError, "binary mismatch"):
            fixtures_local.run(args)

    def test_populated_pages(self):
        result = self.run_pair(profile="populated")
        self.assertEqual(result["graph"]["counts"]["issues"], 21)
        self.assertEqual(len(self.servers[1].store.issues), 21)

    def issue_filter(self, route, change):
        request = fixtures.client.request

        def alter(base, token, method, path, body):
            code, headers, data = request(base, token, method, path, body)
            if not data or "/issues" not in path:
                return code, headers, data
            operation = "create" if method == "POST" else "list" if "?" in path else "detail"
            if operation == route:
                change(data)
            return code, headers, data

        return patch.object(fixtures.client, "request", alter)

    def test_issue_detail_uses_posted_iid_on_each_origin(self):
        reads = []
        with self.issue_filter("detail", lambda row: reads.append(row["iid"])):
            result = self.run_pair(profile="populated")
        expected = [row["iid"] for server in self.servers for row in reversed(server.store.issues)]
        self.assertEqual(reads, expected)
        self.assertNotIn("created_at", json.dumps(result))
        self.assertNotIn("updated_at", json.dumps(result))
        self.assertNotIn("iid", json.dumps(result))

    def test_issue_creation_requires_unique_positive_iids(self):
        for iid in (True, 0, -1, "7", 7.0, None, 19):
            with self.subTest(iid=iid), self.issue_filter("create", lambda row, iid=iid: row.update(iid=iid)):
                self.reset_stores()
                with self.assertRaisesRegex(fixtures.FixtureError, "issue"):
                    self.run_pair(profile="populated" if iid == 19 else "small")
                self.assertEqual(len(self.servers[0].store.issues), 2 if iid == 19 else 1)
                self.assertFalse(self.servers[1].store.projects)

    def test_issue_creation_bounds_both_ends_of_each_post(self):
        for offset in (-5000001, 5000001):
            with self.subTest(offset=offset):
                self.reset_stores()
                self.servers[0].store.issue_start = NOW + timedelta(microseconds=offset)
                with self.assertRaisesRegex(fixtures.FixtureError, "clock outside issue"):
                    self.run_pair(after_access=lambda _: self.fail("unexpected access cycle"))
                self.assertFalse(self.servers[1].store.projects)

    def test_issue_dates_can_differ_across_origins_and_offsets(self):
        self.servers[0].store.issue_start = NOW - timedelta(seconds=5)
        self.servers[1].store.issue_start = NOW + timedelta(seconds=5)

        def reformat(row):
            for field in ("created_at", "updated_at"):
                instant = datetime.fromisoformat(row[field])
                row[field] = instant.astimezone(timezone(timedelta(hours=9))).isoformat()

        with self.issue_filter("detail", reformat):
            self.run_pair()

    def test_issue_creation_date_requires_an_instant(self):
        for value in (None, "private-corrupt", "2026-12-31T23:59:59"):
            with self.subTest(value=value), self.issue_filter("create", lambda row, v=value: row.update(created_at=v)):
                self.reset_stores()
                with self.assertRaisesRegex(fixtures.FixtureError, "time") as error:
                    self.run_pair()
                self.assertNotIn("private-", str(error.exception))
                self.assertFalse(self.servers[1].store.projects)

    def test_issue_creation_does_not_reuse_the_first_request_window(self):
        def clock():
            return NOW + timedelta(seconds=10 if self.servers[0].store.issues else 0)

        with self.assertRaisesRegex(fixtures.FixtureError, "clock outside issue"):
            fixtures.provision(self.a, self.b, seed=35, profile="populated", clock=clock)
        self.assertEqual(len(self.servers[0].store.issues), 2)
        self.assertFalse(self.servers[1].store.projects)

    def test_issue_update_must_follow_creation_inside_the_post_window(self):
        for value in ((NOW - timedelta(microseconds=1)).isoformat(),
                      (NOW + timedelta(seconds=5, microseconds=1)).isoformat(),
                      None, "private-invalid", NOW.replace(tzinfo=None).isoformat()):
            with self.subTest(value=value), self.issue_filter("create", lambda row, v=value: row.update(updated_at=v)):
                self.reset_stores()
                with self.assertRaisesRegex(fixtures.FixtureError, "time") as error:
                    self.run_pair()
                self.assertNotIn("private-", str(error.exception))
                self.assertFalse(self.servers[1].store.projects)

    def test_issue_update_can_reach_the_window_end_across_the_new_year(self):
        def delayed_update(data):
            for row in data if isinstance(data, list) else [data]:
                row["updated_at"] = (NOW + timedelta(seconds=5)).isoformat()

        with (self.issue_filter("create", delayed_update), self.issue_filter("list", delayed_update),
              self.issue_filter("detail", delayed_update)):
            self.run_pair()

    def test_issue_order_permits_equal_timestamps(self):
        def freeze(data):
            for row in data if isinstance(data, list) else [data]:
                row["created_at"] = NOW.isoformat()

        with self.issue_filter("create", freeze), self.issue_filter("list", freeze), self.issue_filter("detail", freeze):
            self.run_pair(profile="populated")

    def test_identical_issue_iid_swap_in_pages_is_rejected(self):
        def swap(rows):
            if len(rows) > 1:
                rows[0]["iid"], rows[1]["iid"] = rows[1]["iid"], rows[0]["iid"]

        with self.issue_filter("list", swap), self.assertRaisesRegex(fixtures.FixtureError, "issue"):
            self.run_pair(profile="populated")

    def test_issue_pages_must_be_ordered_across_the_page_boundary(self):
        for server in self.servers:
            server.store.fault = "issue_boundary"
        with self.assertRaisesRegex(fixtures.FixtureError, "issue order"):
            self.run_pair(profile="populated")

    def test_issue_readback_rejects_changed_instant_on_either_route(self):
        def change(data):
            row = data[0] if isinstance(data, list) else data
            row["created_at"] = (NOW + timedelta(microseconds=1)).isoformat()

        for route in ("list", "detail"):
            with self.subTest(route=route), self.issue_filter(route, change):
                self.reset_stores()
                with self.assertRaisesRegex(fixtures.FixtureError, "issue"):
                    self.run_pair()

    def test_checkpoint_rejects_an_unexpected_issue_update_on_either_route(self):
        tenants = []
        self.run_pair(after_access=tenants.extend)

        def changed(data):
            row = data[0] if isinstance(data, list) else data
            row["updated_at"] = (NOW + timedelta(microseconds=1)).isoformat()

        for route in ("list", "detail"):
            with self.subTest(route=route), self.issue_filter(route, changed):
                for tenant in tenants:
                    with self.assertRaisesRegex(fixtures.FixtureError, "changed issue in " + route):
                        tenant.issue_readback()

    def test_issue_detail_rejects_a_foreign_or_closed_issue(self):
        for field, value in (("id", True), ("iid", 8), ("project_id", 55), ("author", {"id": 1}),
                             ("title", "private-other"), ("state", "closed")):
            change = {field: value}
            with self.subTest(field=field), self.issue_filter("detail", lambda row, c=change: row.update(c)):
                self.reset_stores()
                with self.assertRaisesRegex(fixtures.FixtureError, "issue") as error:
                    self.run_pair()
                self.assertNotIn("private-", str(error.exception))

    def test_checkpoint_readback_rechecks_original_issue_binding(self):
        tenants = []
        self.run_pair(after_access=tenants.extend)
        self.servers[0].store.issues[0]["iid"] += 1
        with self.assertRaisesRegex(fixtures.FixtureError, "issue"):
            tenants[0].readback()

    def test_creation_time_must_be_read_from_each_identity(self):
        self.servers[1].store.fault = "compact_creation"
        self.run_pair()
        self.reject_faults({"missing_time": "creation time", "time_disagreement": "creation time"})

    def test_git_readback_normalizes_only_physical_commit_ids(self):
        result = self.run_pair()
        git = result["graph"]["git"]
        self.assertEqual(result["graph"]["version"], 2)
        self.assertEqual(git["tips"], {"main": 2, "point-000": 0})
        self.assertEqual(result["graph"]["projects"]["personal"]["fork_of"], "private")
        self.assertNotEqual(git["original"]["sha256"], git["files"]["проверка.bin"]["sha256"])
        expected = dict(titles=git["titles"], tips=git["tips"], original=git["original"]["sha256"],
                        files={path: row["sha256"] for path, row in git["files"].items()})
        self.assertEqual(result["repository_sha256"], fixtures.checksum(expected))
        left, right = [server.store.repository for server in self.servers]
        self.assertNotEqual(left.refs["main"], right.refs["main"])
        for repository in (left, right):
            self.assertEqual(repository.removed, ["retired"])
            self.assertEqual(set(repository.refs), set(git["tips"]))
            self.assertNotIn(repository.refs["main"], json.dumps(result))
            new, deleted, original = [repository.trees[row["id"]] for row in repository.history]
            self.assertNotIn("проверка.bin", deleted)
            for tree, expected in ((original, git["original"]), (new, git["files"]["проверка.bin"])):
                encoded = tree["проверка.bin"]["content"]
                raw = base64.b64decode(encoded, validate=True)
                self.assertEqual(len(raw), 1024)
                self.assertIn(b"\x00", raw)
                self.assertEqual(hashlib.sha256(raw).hexdigest(), expected["sha256"])
                self.assertNotIn(encoded, json.dumps(result))

    def test_waits_for_async_personal_fork(self):
        self.servers[0].store.fault = "fork_delay"
        with patch("time.sleep") as sleep:
            self.run_pair()
        sleep.assert_called_once()
        for server in self.servers:
            self.assertEqual(server.store.fork.refs, server.store.repository.refs)
            self.assertEqual(server.store.fork.removed, [])

    def test_both_admin_denials_are_reported_without_reclassifying_them(self):
        for server in self.servers:
            server.store.fault = "non_member_admin"
        with self.assertRaises(fixtures.FixtureError) as error:
            self.run_pair()
        for side in fixtures.SIDES:
            for alias in ("private", "personal"):
                self.assertIn(f"{side} admin {alias} HTTP 404, expected 200", str(error.exception))
        for private in ("private-response-text", "private-admin-", "http:", "/projects/"):
            self.assertNotIn(private, str(error.exception))

    def test_one_unexpected_project_grant_blocks_the_pair(self):
        self.servers[1].store.fault = "fork_visible_to_guest"
        with self.assertRaisesRegex(fixtures.FixtureError, "candidate guest personal HTTP 200, expected 404") as error:
            self.run_pair()
        self.assertEqual(error.exception.access["candidate"]["guest"]["personal"], 200)
        self.assertEqual(error.exception.access["reference"]["guest"]["personal"], 404)

    def test_fork_readback_rejects_wrong_parent_visibility_or_content(self):
        self.reject_faults({"wrong_origin": "fork parent", "linked_refs": "HTTP", "fork_visible": "HTTP",
                            "fork_failed": "fork import", "fork_corrupt": "content"})

    def test_stalled_import_has_limited_polls(self):
        self.servers[0].store.fault = "fork_stalled"
        with patch("time.sleep"), self.assertRaisesRegex(fixtures.FixtureError, "fork import"):
            self.run_pair()
        self.assertEqual(self.servers[0].store.fork_polls, 60)
        self.assertEqual(self.servers[1].store.projects, {})

    def test_git_history_and_branch_failures(self):
        self.reject_faults({"bad_oid": "commit id", "wrong_parent": "history", "wrong_title": "history",
                            "extra_commit": "history", "retained_ref": "HTTP", "wrong_tip": "branch",
                            "stale_resolves": "HTTP"})

    def test_git_file_and_access_failures(self):
        self.reject_faults({"retained_file": "HTTP", "lost_original": "HTTP", "extra_file": "tree",
                            "wrong_blob": "blob", "corrupt_file": "content", "bad_base64": "content",
                            "wrong_digest": "content", "wrong_last_commit": "file", "git_visible": "HTTP"})

    def reject_faults(self, failures):
        for fault, label in failures.items():
            with self.subTest(fault=fault):
                self.reset_stores()
                self.servers[1].store.fault = fault
                with self.assertRaisesRegex(fixtures.FixtureError, label) as error:
                    self.run_pair(profile="populated" if fault == "duplicate_page" else "small")
                self.assertNotIn("private-", str(error.exception))

    def test_identical_git_corruption_is_rejected(self):
        for server in self.servers:
            server.store.fault = "corrupt_file"
        with self.assertRaisesRegex(fixtures.FixtureError, "content"):
            self.run_pair()

    def test_capacity_across_midnight(self):
        clock = Mock(return_value=NOW)
        result = fixtures.provision(self.a, self.b, seed=35, profile="capacity", clock=clock,
                                    after_access=lambda _: setattr(clock, "return_value", NOW+timedelta(seconds=20)))
        self.assertEqual(result["expires_at"], "2027-01-02")
        self.assertEqual(result["graph"]["counts"]["issues"], 101)
        self.assertEqual([len(server.store.issues) for server in self.servers], [101, 101])
        for server in self.servers:
            repository = server.store.repository
            self.assertEqual(len(repository.history), 64)
            self.assertEqual(len(repository.refs), 32)
            tree = repository.trees[repository.refs["main"]]
            self.assertEqual(len(tree), 64)
            self.assertEqual(sum(row["size"] for row in tree.values()), 524288)
            self.assertEqual(repository.trees[repository.refs["point-000"]]["проверка.bin"]["size"], 1024**2)

    def test_failures_never_credited_or_echoed(self):
        self.reject_faults({"marker": "marker", "swapped": "swapped", "collision": "cross-origin",
                            "missing_grant": "membership", "clock": "clock", "visible": "HTTP",
                            "revoke": "HTTP", "author": "wrong issue", "duplicate_page": "wrong issue"})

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
        clock = Mock(return_value=NOW)
        with self.assertRaisesRegex(fixtures.FixtureError, "deadline"):
            fixtures.provision(self.a, self.b, seed=35, clock=clock,
                               after_access=lambda _: setattr(clock, "return_value", NOW+timedelta(seconds=601)))

    def test_matching_future_creation_cannot_hide_behind_later_work(self):
        for server in self.servers:
            server.store.fault = "future_creation"
        clock = Mock(return_value=NOW)
        with self.assertRaisesRegex(fixtures.FixtureError, "clock"):
            fixtures.provision(self.a, self.b, seed=35, clock=clock,
                               after_access=lambda _: setattr(clock, "return_value", NOW+timedelta(seconds=30)))
        self.assertFalse(self.servers[0].store.projects)

    def test_stale_compact_creation_fails_on_delayed_candidate(self):
        self.servers[0].store.issue_start += timedelta(seconds=6)
        self.servers[1].store.fault = "compact_creation"

        def clock():
            return NOW+timedelta(seconds=6 if self.servers[0].store.projects else 0)

        with self.assertRaisesRegex(fixtures.FixtureError, "clock"):
            fixtures.provision(self.a, self.b, seed=35, clock=clock)
        self.assertFalse(self.servers[1].store.projects)

    def test_creation_offset_and_exact_five_second_tolerance(self):
        self.servers[0].store.fault = "creation_offset"
        self.assertEqual(self.run_pair()["expires_at"], "2027-01-02")

    def test_delayed_response_can_confirm_creation_inside_the_request_window(self):
        for server in self.servers:
            server.store.fault = "future_creation"
            server.store.issue_start += timedelta(seconds=20)

        def clock():
            return NOW+timedelta(seconds=20 if len(self.servers[0].store.users) > 1 else 0)

        result = fixtures.provision(self.a, self.b, seed=35, clock=clock)
        self.assertEqual(result["expires_at"], "2027-01-02")

    def test_checkpoint_readbacks_do_not_inherit_the_provision_deadline(self):
        tenants = []
        clock = Mock(return_value=NOW)
        fixtures.provision(self.a, self.b, seed=35, clock=clock, after_access=tenants.extend)
        clock.side_effect = AssertionError
        self.assertEqual([tenant.project_access() for tenant in tenants], [fixtures.plan(35)["roles"]]*2)

    def test_backwards_clock_between_origins_fails_before_next_write(self):
        def clock():
            count = self.servers[0].store.calls
            return NOW+timedelta(seconds=int(count == 1))

        with self.assertRaisesRegex(fixtures.FixtureError, "clock"):
            fixtures.provision(self.a, self.b, seed=35, clock=clock)
        self.assertEqual(len(self.servers[0].store.users), 1)

    def test_frozen_utc_does_not_extend_monotonic_deadline_during_lease_check(self):
        with patch.object(fixtures.time, "monotonic_ns", return_value=0) as elapsed:
            def verify():
                if self.servers[0].store.calls == 3:
                    elapsed.return_value = 600_000_000_001
                return self.a.lease

            self.a = replace(self.a, verify=verify)
            with self.assertRaisesRegex(fixtures.FixtureError, "deadline"):
                self.run_pair()
        self.assertEqual(len(self.servers[0].store.users), 1)
        self.assertEqual(len(self.servers[1].store.users), 1)

    def test_profile_and_shard_boundaries(self):
        capacity = fixtures.plan(35, "capacity")
        self.assertEqual(capacity["counts"]["issues"], 101)
        git = capacity["git"]
        self.assertEqual((git["commits"], git["branches"], git["file_bytes"]), (64, 32, 8192))
        self.assertNotEqual(git["files"], fixtures.plan(35, "capacity", shard=1)["git"]["files"])
        self.assertNotEqual(git["files"], fixtures.plan(36, "capacity")["git"]["files"])
        self.assertNotEqual(capacity["groups"]["root"], fixtures.plan(35, "capacity", shard=1)["groups"]["root"])
        for seed in (-1, True, 2**32, "13"):
            with self.assertRaisesRegex(fixtures.FixtureError, "invalid"):
                fixtures.plan(seed)


if __name__ == "__main__":
    unittest.main()
