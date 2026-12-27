"""Offline controls. No CE credentials, databases, Git servers or network."""
from base64 import b64encode
from copy import deepcopy
from email.message import Message
from itertools import product
import json
from pathlib import Path
import runpy
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ce_access as lab


def examples():
    docs = {}
    for phase in lab.PHASES:
        rows = []
        for case in lab.CASES:
            actor, transport, action = case
            visible = lab.PLAN[case]
            form = lab.CONTRACT["VISIBLE_FORM"][transport]
            status = (0 if visible else 128) if transport in ("git_http", "ssh") else (200 if visible else 404)
            write = action in lab.CONTRACT["WRITES"]
            if write and visible and transport == "rest":
                status = 201
            elif action == "protected_tag":
                status = 403
            rows.append(lab.observation(phase, case, status, form if visible else "denied", visible if write else None))
        docs[phase] = lab.document(phase, rows)
    return docs


class Access(unittest.TestCase):
    def test_native_filters_must_each_run_exactly_one_case(self):
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        with patch("builtins.print") as run:
            run.return_value = summary
            lab.baseline(run)
            self.assertEqual(run.call_count, 4)
            self.assertEqual(len({call.args[-1] for call in run.call_args_list}), 4)
        for call in run.call_args_list:
            self.assertEqual(call.args[:8], (
                "cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server"))
        for bad in ("", summary * 2, summary.replace("1 passed", "0 passed"), summary.replace("0 ignored", "1 ignored")):
            with self.assertRaises(ValueError):
                lab.baseline(lambda *args, **kwargs: bad)

    def test_all_client_observations_and_unchanged_token_after_removal(self):
        self.observe_clients()

    def test_second_membership_replay_cannot_restore_developer_access(self):
        for phase in ("converted", "restored"):
            for grant in ("direct", "effective"):
                with self.subTest(phase=phase, grant=grant), self.assertRaises(ValueError):
                    self.observe_clients((phase, grant))

    def test_transfer_requires_the_same_authenticated_accounts(self):
        for phase in lab.PHASES:
            for actor in ("reporter", "maintainer"):
                with self.subTest(phase=phase, actor=actor), self.assertRaises(ValueError):
                    self.observe_clients(changed_user=(phase, actor))

    def test_active_rest_credentials_need_denial_instead_of_failed_authentication(self):
        cases = (
            ("reporter", "transferred_project"), ("guest", "expired_grant"),
            ("developer", "removed_write"), ("developer", "membership_replay"), ("developer", "scoped_write"),
            ("outsider", "project"), ("outsider", "confidential_issue"), ("outsider", "internal_note"),
            ("guest", "confidential_issue"), ("guest", "internal_note"),
        )
        for phase, (actor, action) in product(lab.PHASES, cases):
            docs = examples()
            row, = [r for r in docs[phase]["observations"]
                    if r["transport"] == "rest" and r["actor"] == actor and r["action"] == action]
            for status in (403, 404):
                row["status"] = status
                self.assertTrue(lab.review(docs)["candidate_passed"])
            row["status"] = 401
            with self.subTest(phase=phase, actor=actor, action=action):
                self.assertEqual(lab.CONTRACT["compare"](docs)["blockers"],
                                 [[phase, actor, "rest", action, "inconclusive_response"]])
            write = action in lab.CONTRACT["WRITES"]
            row.update(status=201 if write else 200, actual="allow", effect="persisted" if write else "visible",
                       representation="object")
            with self.assertRaises(lab.AccessMismatch) as error:
                lab.review(docs)
            self.assertEqual(error.exception.args[0]["extra_permissions"], 1)

    def test_anonymous_blocked_and_revoked_rest_credentials_can_return_401(self):
        docs = examples()
        for doc in docs.values():
            for row in doc["observations"]:
                if row["transport"] == "rest" and (row["actor"] in ("anonymous", "blocked")
                                                    or row["action"] == "revoked_token"):
                    row["status"] = 401
        self.assertTrue(lab.review(docs)["candidate_passed"])

    def observe_clients(self, returned_grant=None, changed_user=None):
        actors = {name: name for name in lab.ACTORS[1:]} | {"anonymous": None}
        ids = {actor: n for n, actor in enumerate(actors, 1)}
        project = "/api/v4/projects/13"
        note = {"id": 41, "internal": True, "body": lab.NOTE}
        protected = {"title": lab.SECRET, "iid": 2, "confidential": True}
        details = {"id": 13, "path_with_namespace": lab.ROUTE, "visibility": "private"}
        visible = {"guest", "reporter", "developer", "maintainer", "owner"}
        readers = visible - {"guest"}
        phases = {}

        for phase in lab.PHASES:
            removed = []
            writes = []
            replays = []
            pat_reads = []
            expiry = "2099-12-31"
            prefix = "access" if phase == "source" else ""
            dates = {"guest": "2022-01-02T03:04:05.001Z", "developer": "2022-01-02T03:04:05.002Z",
                     "maintainer": "2022-01-02T03:04:05.003Z", "reporter": "2022-01-02T03:04:05.004Z"}
            saved = set()
            grant = lab.Grant(13, 9, ids["guest"], expiry)
            expired = []

            def expire(identity):
                self.assertEqual(identity, ids["guest"])
                self.assertEqual(replays, [2])
                expired.append(identity)

            snapshot = lab.Snapshot(Path("."), {"project_id": 13, "sha": "b" * 40, "jobs": [{"id": 9}]},
                                    b"archive", grant, 21, dates)
            public = "ssh-ed25519 " + "A" * 68
            keys = [{"id": 21, "can_push": False, "key": public}]
            moved = details | {"path_with_namespace": "landing/archive"}

            def mock_api(base, token, path, method="GET", body=None, expected=200):
                if path == "/api/v4/user":
                    if "transfer" in saved and changed_user == (phase, token):
                        return {"id": ids["outsider"], "username": prefix + "outsider"}
                    if token == "readonly":
                        self.assertFalse(removed)
                        pat_reads.append("active")
                        token = "developer"
                    return {"id": ids[token], "username": prefix + token}
                if path == project + "/deploy_keys":
                    return keys
                if path == project + "/deploy_keys/21":
                    self.assertEqual((token, method, expected), ("owner", "DELETE", 204))
                    keys.clear()
                    return None
                if path == "/api/v4/groups":
                    return {"id": 99, "visibility": "private", "full_path": "landing"}
                if path.startswith("/api/v4/groups/"):
                    self.assertEqual((token, method), ("owner", "GET"))
                    row = {"id": ids["reporter"], "username": prefix + "reporter", "access_level": 20,
                           "created_at": dates["reporter"],
                           "web_url": base + "/" + prefix + "reporter"}
                    return [row] if "?query=" in path else row
                if path.startswith(project + "/protected_"):
                    return [{"name": "locked-*", "push_access_levels": [{"access_level": 40}],
                             "create_access_levels": [{"access_level": 40}]}]
                if path == project + "/issues/1/notes":
                    return [note]
                if path == project + "/issues?scope=all":
                    self.assertEqual(token, "owner")
                    return writes
                self.assertNotEqual(path, project + "/members", "Guest must come from the source export")
                if method == "DELETE":
                    self.assertNotEqual(path, project + f"/members/{ids['guest']}")
                    removed.append(path)
                    return None
                if "/personal_access_tokens" in path:
                    return {"id": 18, "token": "readonly"}
                if "/members/" in path:
                    actor, = [name for name in ids if str(ids[name]) == path.split("/")[-1]]
                    row = {"id": ids[actor], "access_level": lab.CONTRACT["ROLES"][actor][1],
                           "expires_at": expiry if actor == "guest" else None}
                    if actor in dates:
                        row["created_at"] = dates[actor]
                        if phase == "source":
                            row["created_by"] = {"id": ids["owner"]}
                    return row
                self.assertEqual(path, project)
                return moved if "transfer" in saved else details

            def mock_request(base, token, path, method="GET", body=None):
                if len(replays) == 2:
                    if returned_grant == (phase, "direct") and path == project + f"/members/{ids['developer']}":
                        self.assertEqual(token, "owner")
                        return 200, json.dumps({"id": ids["developer"], "access_level": 30}).encode()
                    if returned_grant == (phase, "effective") and token == "developer" and path == project:
                        return 200, json.dumps(details).encode()
                if path == "/api/v4/user" and token == "readonly":
                    self.assertIn("/api/v4/personal_access_tokens/18", removed)
                    pat_reads.append(len(replays))
                    return 401, b"revoked"
                if path == project + "/transfer":
                    self.assertEqual((token, method, body), ("owner", "PUT", {"namespace": 99}))
                    saved.add("transfer")
                    return 200, json.dumps(moved).encode()
                if path == project + "/repository/tags":
                    if token == "developer":
                        return 400, b"protected tag"
                    saved.add(body["tag_name"])
                    return 201, json.dumps({"name": body["tag_name"], "commit": {"id": snapshot.sha}}).encode()
                if path.startswith(project + "/repository/"):
                    self.assertEqual(token, "owner")
                    name = path.split("/")[-1]
                    if name in saved:
                        return 200, json.dumps({"name": name, "commit": {"id": snapshot.sha}}).encode()
                    return 404, b"absent"
                if path == project + "/jobs/9/artifacts" and token in readers:
                    return 200, snapshot.archive
                if path == project:
                    if "transfer" in saved:
                        return (200, json.dumps(moved).encode()) if token == "maintainer" else (404, b"hidden")
                    if token == "guest" and expired:
                        return 404, b"expired"
                    if token == "readonly":
                        authorized = not removed
                    else:
                        authorized = token in visible and project + f"/members/{ids[token]}" not in removed
                    if authorized:
                        return 200, json.dumps(details).encode()
                if path == project + "/issues" and token == "developer" and len(removed) == 1:
                    issue = {"title": body["title"], "project_id": 13, "author": {"id": ids[token]}, "id": 27}
                    writes.append(issue)
                    return 201, json.dumps(issue).encode()
                if path == "/api/graphql":
                    value = {"fullPath": lab.ROUTE} if token in visible else None
                    return 200, json.dumps({"data": {"project": value}}).encode()
                if path.startswith(project + "/issues/") and token in readers:
                    return 200, json.dumps(protected if path.endswith("/2") else note).encode()
                if path == project + "/package" and token in readers:
                    return 200, b"fixture"
                return (403 if token == "blocked" else 404), b"hidden"

            def git(*args, credentials, **kwargs):
                if credentials:
                    self.assertEqual(credentials[0], prefix + credentials[1])
                if "push" in args:
                    if credentials[1] == "developer":
                        return SimpleNamespace(returncode=1, stderr=b"protected branch")
                    saved.add(args[-1].split("/")[-1])
                    return SimpleNamespace(returncode=0)
                if credentials and credentials[1] in readers:
                    return SimpleNamespace(returncode=0, stdout=b"b" * 40 + b"\trefs/heads/main\n")
                return SimpleNamespace(returncode=128, stdout=b"", stderr=b"authentication failed")

            def download(base, path, credentials):
                self.assertEqual(path, "old-action")
                if credentials and credentials[1] in readers and not removed:
                    return 200, lab.probes.ASSET
                return 404, b"hidden"

            def ssh(command, spec):
                if not keys:
                    return SimpleNamespace(returncode=128, stderr=b"Permission denied (publickey)", stdout=b"")
                if command == "push":
                    self.assertTrue(spec.endswith("deploy-should-fail"))
                    message = (b"ERROR: This deploy key does not have write access to this project."
                               if phase == "source" else b"exec request failed")
                    return SimpleNamespace(returncode=128, stderr=message, stdout=b"")
                return SimpleNamespace(returncode=0, stdout=b"b" * 40 + b"\trefs/heads/main\n")

            def session(base, cookie, identity):
                self.assertEqual((cookie, identity), ("old cookie", 13))
                return (404, "denied") if removed else (200, "html")

            probes = []

            def rendered(actor):
                probes.append(actor)
                if actor in visible and project + f"/members/{ids[actor]}" not in removed:
                    return 200, "dom"
                return 404, "denied"

            fake = SimpleNamespace(PAYLOAD=b"fixture", PACKAGE="/package", wait_for=lambda read, message: self.assertTrue(read()),
                                   smoke=SimpleNamespace(git=git, auth=lambda *pair: pair))
            with patch.dict(lab.sys.modules, {"ci_migration_drain": fake, "run": fake}), \
                    patch("ce_import.stage"), \
                    patch.object(Path, "read_text", return_value=public), \
                    patch.object(lab.sessions, "login", return_value="old cookie"), \
                    patch.object(lab.sessions, "tree", side_effect=session), \
                    patch.object(lab.sessions, "browser") as browser, \
                    patch.object(lab.probes, "download_path", return_value="old-action") as action, \
                    patch.object(lab.probes, "lfs_request", side_effect=download), \
                    patch.object(lab, "api", side_effect=mock_api), patch.object(lab, "request", side_effect=mock_request):
                browser.return_value.__enter__.return_value.side_effect = rendered
                phases[phase] = lab.observe(phase, "test", {}, snapshot, "admin", actors,
                                            lambda: replays.append(len(removed)), actors, "before block", ssh, 21, expire)
            action.assert_called_once_with("test", (prefix + "developer", "developer"), ce=phase == "source")
            self.assertEqual(probes, [*lab.ACTORS, "developer"])
            cookies = browser.call_args.args[-1]
            self.assertEqual(cookies["blocked"], "before block")
            self.assertIsNone(cookies["anonymous"])
            self.assertEqual(cookies["developer"], "old cookie")
            self.assertEqual(keys, [])
            self.assertEqual(saved, {"locked-branch-maintainer", "locked-tag-maintainer", "transfer"})
            self.assertEqual([row["title"] for row in writes], ["write"])
            self.assertEqual(removed, ["/api/v4/personal_access_tokens/18", project + f"/members/{ids['developer']}"])
            self.assertEqual(expired, [ids["guest"]])
            self.assertEqual(replays, [2, 2])
            self.assertEqual(pat_reads, ["active", 0, 1, 2])
        self.assertEqual(lab.review(phases)["lost_permissions"], 0)

    def test_revocation_requires_an_active_account_and_an_invalid_pat(self):
        for active_id, status in ((8, 401), (7, 200), (7, 403), (7, 404), (7, 500)):
            with self.subTest(active_id=active_id, status=status), \
                    patch.object(lab, "api", return_value={"id": active_id}), \
                    patch.object(lab, "request", return_value=(status, b"private profile")):
                with self.assertRaises(ValueError) as caught:
                    lab.check_revoked_pat("test", "active", 7, "revoked")
                self.assertNotIn("private profile", str(caught.exception))

    def test_lfs_rejects_redirects_different_objects_and_credential_substitution(self):
        base = "http://127.0.0.1:1241"
        path = "/" + lab.ROUTE + ".git/gitlab-lfs/objects/" + lab.probes.OID
        obj = {"oid": lab.probes.OID, "size": len(lab.probes.ASSET)}

        def download(href, header=None):
            action = {"href": href, "header": header or {}}
            reply = {"objects": [obj | {"actions": {"download": action}}]}
            with patch.object(lab.probes, "lfs_request", return_value=(200, json.dumps(reply).encode())):
                return lab.probes.download_path(base, "developer")

        self.assertEqual(download(base + path), path)
        for url in (base + path + "?signed=1", base + path[:-1], base + "/api/v4/user", "http://example.invalid" + path):
            with self.assertRaises(ValueError):
                download(url)
        with self.assertRaises(ValueError):
            download(base + path, {"Authorization": "other"})
        with patch.object(lab.probes, "HTTPConnection") as connector, self.assertRaises(ValueError):
            lab.probes.lfs_request("http://example.invalid", path, "developer")
        connector.assert_not_called()

    def test_lfs_batch_accepts_the_same_ce_user_but_returns_only_the_path(self):
        base = "http://127.0.0.1:1241"
        path = "/" + lab.ROUTE + ".git/gitlab-lfs/objects/" + lab.probes.OID

        def basic(value):
            return "Basic " + b64encode(value).decode()

        def download(header, ce=True, user=b"accessdeveloper"):
            action = {"href": base + path, "header": header}
            obj = {"oid": lab.probes.OID, "size": len(lab.probes.ASSET), "actions": {"download": action}}
            with patch.object(lab.probes, "lfs_request", return_value=(200, json.dumps({"objects": [obj]}).encode())) as batch:
                auth = basic(user + b":fixture")
                result = lab.probes.download_path(base, auth, ce=ce)
                batch.assert_called_once_with(base, "/" + lab.ROUTE + ".git/info/lfs/objects/batch", auth, batch=True)
                return result

        refreshed = {"Authorization": basic(b"accessdeveloper:temporary")}
        self.assertEqual(download(refreshed), path)
        owner = {"Authorization": basic(b"accessowner:temporary")}
        self.assertEqual(download(owner, user=b"accessowner"), path)
        with self.assertRaises(ValueError):
            download(refreshed, ce=False)
        invalid = (owner, {"Authorization": "Bearer other"}, {"Authorization": "Basic !"},
                   {"Authorization": basic(b"accessdeveloper:")}, {"Authorization": basic(b"accessdeveloper:invalid\r\n")},
                   refreshed | {"Cookie": "other"}, {"Authorization": None})
        for case, header in enumerate(invalid):
            with self.subTest(case=case), self.assertRaises(ValueError):
                download(header)

    def test_denials_cannot_be_faked_by_missing_bytes_or_failed_transports(self):
        for status, data in ((404, lab.probes.ASSET[:40]), (200, b""), (500, b"failure"), (302, b"redirect")):
            with self.assertRaises(ValueError):
                lab.probes.binary_form(status, data, lab.probes.ASSET)
        with self.assertRaises(ValueError):
            lab.probes.push_form(SimpleNamespace(returncode=128, stderr=b"connection refused"))
        with self.assertRaises(ValueError):
            lab.probes.tag_form(400, b"bad input", "name", "sha")
        for levels in ([{"access_level": 30}], [{"access_level": 40, "user_id": 1}],
                       [{"access_level": 40}, {"access_level": 0}]):
            with self.assertRaises(ValueError):
                lab.probes.check_rule({"name": "locked-*", "push_access_levels": levels}, "push_access_levels")

    def test_every_extended_case_is_required_in_every_phase(self):
        docs = examples()
        for phase in lab.PHASES:
            rows = docs[phase]["observations"]
            for row in rows:
                if row["action"] in lab.CONTRACT["WRITES"]:
                    original = row["effect"]
                    row["effect"] = "unchanged" if original == "persisted" else "persisted"
                    with self.assertRaises(ValueError):
                        lab.review(docs)
                    row["effect"] = original
                    row["observer"] = None
                    with self.assertRaises(ValueError):
                        lab.review(docs)
                    row["observer"] = "owner"
                if row["transport"] in ("artifact", "lfs", "ssh", "web", "browser") or row["action"] in (
                        "transferred_project", "expired_grant"):
                    original = row["actual"]
                    row["actual"] = "deny" if original == "allow" else "allow"
                    with self.assertRaises(ValueError):
                        lab.review(docs)
                    row["actual"] = original

    def test_ssh_client_pins_the_key_in_the_file_used_by_git(self):
        env = {key: "" for key in ("PATH", "HOME", "LANG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
        with tempfile.TemporaryDirectory() as work, patch.object(
                lab.sys, "path", [str(lab.ROOT / "tests/compat"), *lab.sys.path]), patch("run.smoke.git") as git:
            for material in ("A" * 68, "B" * 68):
                public = "ssh-ed25519 " + material
                client = lab.probes.ssh_client(Path(work), env, 2222, public + " fixture")
                client("ls-remote", "refs/heads/main")
                options = shlex.split(git.call_args.args[0]["GIT_SSH_COMMAND"])
                self.assertIn("StrictHostKeyChecking=yes", options)
                self.assertIn("HostKeyAlias=forge-test", options)
                path, = [arg.split("=", 1)[1] for arg in options if arg.startswith("UserKnownHostsFile=")]
                self.assertEqual(Path(path).read_text(), "forge-test " + public + "\n")

    def test_deploy_key_import_must_match_the_source_id_and_replay_removal(self):
        report = {"imported": 1, "matched": 0, "removed": 0, "locally_modified": 0,
                  "keys": [{"source_id": 21, "target_id": 9, "action": "imported"}]}
        self.assertEqual(lab.probes.key_receipt(report, 21, "imported"), 9)
        for previous, source, expected in ((report, 22, "imported"), (report, 21, "removed"),
                                          (report | {"matched": 1}, 21, "imported")):
            with self.assertRaises(ValueError):
                lab.probes.key_receipt(previous, source, expected)
        for message in (b"host key verification failed", b"connection refused", b"permission denied: timed out"):
            with self.assertRaises(ValueError):
                lab.probes.ssh_form(SimpleNamespace(returncode=128, stderr=message, stdout=b""), "b" * 40)

    def test_ce_read_only_key_denial_requires_a_failed_push_and_working_transport(self):
        denial = b"ERROR: This deploy key does not have write access to this project."
        sha = "b" * 40
        reply = SimpleNamespace(returncode=0, stderr=denial, stdout=b"")
        self.assertEqual(lab.probes.ssh_form(reply, sha, writing=True), "refs")
        for code, writing, error, output in (
            (128, False, denial, b""), (255, True, denial, b""), (128, True, denial, b"refs"),
            (128, True, denial + b"\nConnection refused", b""), (128, True, b"No write access", b""),
        ):
            with self.subTest(code=code, writing=writing, error=error), self.assertRaises(ValueError):
                reply = SimpleNamespace(returncode=code, stderr=error, stdout=output)
                lab.probes.ssh_form(reply, sha, writing=writing)

    def test_cookie_login_and_project_identity_are_checked_without_following_redirects(self):
        base = "http://127.0.0.1:42"
        first, second = Message(), Message()
        first["Set-Cookie"] = "lab=initial; HttpOnly; Path=/"
        second["Set-Cookie"] = "lab=signed; HttpOnly; Path=/"
        second["Location"] = base + "/"
        initial = (200, first, '<meta name="csrf-token" content="synthetic">')
        with patch.object(lab.sessions, "page", side_effect=[initial, (302, second, "")]) as call:
            cookie = lab.sessions.login(base, "developer", "example")
            self.assertEqual(cookie, "lab=signed")
            self.assertEqual(call.call_args.args[2], "lab=initial")
            self.assertEqual(call.call_args.args[3]["authenticity_token"], "synthetic")
        html = f'<body data-project-id="13" data-project-full-path="{lab.ROUTE}">'
        with patch.object(lab.sessions, "page", return_value=(200, first, html)):
            self.assertEqual(lab.sessions.tree(base, cookie, 13), (200, "html"))
            with self.assertRaises(ValueError):
                lab.sessions.tree(base, cookie, 15)
        for status, body in ((404, html), (200, "blank"), (302, ""), (500, "error")):
            with patch.object(lab.sessions, "page", return_value=(status, second, body)), self.assertRaises(ValueError):
                lab.sessions.tree(base, cookie, 13)

    def test_blocked_browser_credential_must_have_read_the_tree_before_account_block(self):
        for result in ((404, "denied"), (302, "login")):
            with patch.object(lab.sessions, "login", return_value="lab=old"), \
                    patch.object(lab.sessions, "tree", return_value=result) as tree, self.assertRaises(ValueError):
                lab.sessions.before_block("fixture", "blocked", "example", 13)
            tree.assert_called_once_with("fixture", "lab=old", 13)

    def test_all_92_cases_required_before_emitting_the_complete_comparison(self):
        docs = examples()
        result = lab.review(docs)
        self.assertEqual(result["phases"], 3)
        self.assertEqual(result["cases_per_phase"], 92)
        self.assertEqual(result["missing_per_phase"], dict.fromkeys(lab.PHASES, 0))
        self.assertIs(result["candidate_passed"], True)
        with patch("builtins.print") as output:
            lab.report(docs)
        self.assertEqual(output.call_count, 276)
        for call in output.call_args_list:
            row = json.loads(call.args[0])
            self.assertEqual(set(row), lab.CONTRACT["FIELDS"])
            self.assertIn((row["actor"], row["transport"], row["action"]), lab.PLAN)
            self.assertEqual(row["actual"], row["expected"])
        row = next(r for r in docs["restored"]["observations"] if r["actor"] == "outsider" and r["transport"] == "graphql")
        row.update(status=200, representation="masked")
        changed = lab.review(docs)
        self.assertEqual(changed["status_differences"], 1)
        self.assertEqual(changed["representation_differences"], 1)

    def test_failed_comparison_separates_missing_rows_and_auth_changes(self):
        docs = examples()
        docs["source"]["observations"].pop()
        for role, changed in (("owner", "deny"), ("outsider", "allow")):
            row = next(item for item in docs["restored"]["observations"]
                       if item["actor"] == role and item["action"] == "project")
            row["actual"] = changed
        with patch("builtins.print") as output, self.assertRaises(lab.AccessMismatch) as error:
            lab.report(docs)
        output.assert_not_called()
        result = error.exception.args[0]
        self.assertIs(result["candidate_passed"], False)
        self.assertEqual(result["missing_per_phase"], {"source": 1, "converted": 0, "restored": 0})
        self.assertEqual((result["extra_permissions"], result["lost_permissions"], result["blockers"]), (1, 1, 3))

    def test_invalid_or_private_fields_are_never_printed(self):
        for key in ("actor", "role", "transport", "status", "representation", "unexpected"):
            docs = examples()
            docs["source"]["observations"][0][key] = "private"
            with patch("builtins.print") as output, self.assertRaises(ValueError) as error:
                lab.report(docs)
            self.assertNotIn("private", str(error.exception))
            output.assert_not_called()

    def test_expiry_runs_only_for_the_exact_temporary_guest_and_expected_lab(self):
        grant = lab.Grant(13, 9, 3, "2099-12-31")
        cid = "b" * 64
        with patch("ce_access_expiry.run", return_value="LAB_EXPIRED=1\n") as run:
            grant.source(cid, 3)
            self.assertEqual(run.call_args.args, ("docker", "exec", "-i", cid, "gitlab-rails", "runner", "-"))
            body = run.call_args.kwargs["data"]
            self.assertIn(b"RemoveExpiredMembersWorker.new.perform", body)
            self.assertIn(b"travel_to", body)
            self.assertIn(b"Member.expired.ids == [member.id]", body)
            self.assertNotIn(b"destroy", body)
            self.assertNotIn(b"update", body)
            run.reset_mock()
            for container, guest in (("bad", 3), (cid, 4), (cid, True)):
                with self.assertRaises(ValueError):
                    grant.source(container, guest)
            run.assert_not_called()
        for bad in ((-1, 9, 3, "2099-12-31"), (13, "9", 3, "2099-12-31"), (13, 9, False, "2099-12-31"),
                    (13, 9, 3, "2099-12-31'"), (13, 9, 3, "2099-02-31")):
            with self.assertRaises(ValueError):
                lab.Grant(*bad)
        for marker in ("", "LAB_EXPIRED=0\n", "LAB_EXPIRED=1\nLAB_EXPIRED=1\n"):
            with patch("ce_access_expiry.run", return_value=marker), self.assertRaises(ValueError):
                grant.source(cid, 3)

    def test_local_expiry_requires_a_single_imported_grant_on_the_current_socket(self):
        grant = lab.Grant(13, 9, 3, "2099-12-31")
        root = Path("/tmp/fixture/converted")
        dsn = "postgresql://test@localhost/postgres?host=%2Ftmp%2Ffixture%2Fconverted%2Fsocket"
        env = {"DATABASE_URL": dsn}
        with patch("ce_access_expiry.run", return_value="1\n") as run:
            grant.local(root, env, 7)
            self.assertEqual(run.call_args.args[:2], ("psql", dsn))
            sql = run.call_args.kwargs["data"]
            self.assertIn(b"gitlab_member_imports", sql)
            self.assertIn(b"m.role='guest'", sql)
            self.assertNotIn(b"DELETE", sql)
            run.reset_mock()
            for url in (dsn.replace("localhost", "example.invalid"), dsn.replace("converted", "restored"),
                        dsn + "&host=example.invalid"):
                with self.assertRaises(ValueError):
                    grant.local(root, {"DATABASE_URL": url}, 7)
            run.assert_not_called()
        for result in ("", "0\n", "1\n1\n"):
            with patch("ce_access_expiry.run", return_value=result), self.assertRaises(ValueError):
                grant.local(root, env, 7)

    def test_missing_extra_or_gained_access_and_changed_inheritance_block(self):
        for phase in lab.PHASES:
            for kind in ("missing", "extra", "guest", "reporter", "bad_status", "not_persisted"):
                docs = examples()
                rows = docs[phase]["observations"]
                if kind == "missing":
                    rows.pop()
                elif kind == "extra":
                    rows.append(rows[0])
                elif kind == "bad_status":
                    rows[0]["status"] = 500
                elif kind == "not_persisted":
                    next(r for r in rows if r["action"] == "write")["effect"] = "unchanged"
                else:
                    row = next(r for r in rows if r["actor"] == kind and r["action"] == "confidential_issue")
                    row["actual"] = "deny" if kind == "reporter" else "allow"
                with self.assertRaises(ValueError):
                    lab.review(docs)

    def test_wrong_private_object_or_body_leak_does_not_count_as_denial(self):
        for status, data in ((404, lab.NOTE.encode()), (200, b'{"body":"another"}'), (500, b"failed")):
            with self.assertRaises(ValueError):
                lab.read_form(status, data, {"body": lab.NOTE})
        self.assertEqual(lab.read_form(200, json.dumps({"body": lab.NOTE}).encode(), {"body": lab.NOTE}), "object")
        self.assertEqual(lab.read_form(404, b"missing", {"title": lab.SECRET}), "denied")

    def test_graphql_must_return_the_intended_project_or_explicit_null(self):
        self.assertEqual(lab.graph_form(200, b'{"data":{"project":null}}'), "masked")
        for raw in (b'{"errors":[{}],"data":{"project":null}}', b'{"data":{}}',
                    b'{"data":{"project":{"fullPath":"other"}}}'):
            with self.assertRaises(ValueError):
                lab.graph_form(200, raw)

    def test_git_transport_error_is_not_an_authorization_decision(self):
        sha = "a" * 40
        reply = SimpleNamespace(returncode=128, stdout=b"", stderr=b"connection refused")
        with self.assertRaises(ValueError):
            lab.git_form(reply, sha)
        reply.stderr = b"fatal: Authentication failed"
        self.assertEqual(lab.git_form(reply, sha), "denied")
        reply.returncode, reply.stdout = 0, b"b" * 40 + b"\trefs/heads/main\n"
        with self.assertRaises(ValueError):
            lab.git_form(reply, sha)
        reply.stdout = sha.encode() + b"\trefs/heads/main\n"
        self.assertEqual(lab.git_form(reply, sha), "refs")

    def test_creation_pins_private_jobs_and_exports_exact_subgroup_owner(self):
        ids = {"access" + name: i for i, name in enumerate(lab.ACTORS[1:], 1)}
        groups = [dict(id=11, name="Migration", path="migration", parent_id=None, visibility="private"),
                  dict(id=12, name="Nested", path="nested", parent_id=11, visibility="private")]
        project = dict(id=13, visibility="private", path_with_namespace=lab.ROUTE, public_jobs=False)
        requests = []

        def api(base, token, path, method="GET", body=None, expected=200):
            if path == "/api/v4/users":
                name = body["username"]
                return dict(id=ids[name], username=name, is_admin=False)
            if path.endswith("/personal_access_tokens"):
                return {"token": int(path.split("/")[-2])}
            if path == "/api/v4/user":
                return {"id": token}
            if path == "/api/v4/groups":
                return groups[int("parent_id" in body)]
            if path == "/api/v4/projects":
                requests.append(body)
                return project
            self.assertTrue(path.endswith("/members"))
            return {"id": body["user_id"], "access_level": body["access_level"]}

        def grant(source, role, access):
            user = ids["access" + role]
            return dict(id=source * 100 + user, source_id=source, source_type="Namespace", user_id=user,
                        access_level=access, state=0, eligible=True, created_at="2026-03-04T05:06:07.002000Z")

        owner = grant(12, "owner", 50)

        class GroupsSaved(Exception):
            pass

        def capture(nested):
            def run(*args, data):
                if data != lab.GRANTS:
                    name = args[-1].split("=")[1]
                    return json.dumps(dict(id=ids[name], username=name, user_type=0, state="active",
                                           external=False, verified_primary_email=None))
                if args[-1] == "kind=Project":
                    raise GroupsSaved
                rows = [grant(11, "owner", 50), grant(11, "reporter", 20)] if "source_id=11" in args else nested
                return "\n".join(map(json.dumps, rows))

            with tempfile.TemporaryDirectory() as work, patch.object(lab, "api", side_effect=api), \
                    patch("ce_lab.run", side_effect=run), patch("ce_import.stage"), \
                    patch.dict(lab.sys.modules, {"ci_migration_drain": SimpleNamespace(
                        PACKAGE=None, PAYLOAD=None, capture_package=None, smoke=None)}):
                with self.assertRaises(GroupsSaved):
                    lab.capture(Path(work), {}, {"FORGE_TEST_CE_URL": "local", "QA_TOKEN": "fixture"}, "a" * 64)
                self.assertEqual(json.loads(Path(work, "groups/12/members.ndjson").read_text()), owner)

        capture([owner])
        self.assertIs(requests[0].get("public_jobs"), False)
        for rows in ([], [grant(12, "owner", 40)], [grant(12, "reporter", 50)], [owner, grant(12, "reporter", 20)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                capture(rows)
        for wrong in (True, None, 0):
            project["public_jobs"] = wrong
            with self.subTest(public_jobs=wrong), self.assertRaises(ValueError):
                capture([owner])

    def test_group_scope_and_user_must_match_exported_grant(self):
        row = {"id": 20, "source_id": 7, "source_type": "Namespace", "user_id": 3,
               "access_level": 20, "state": 0, "eligible": True}
        lab.check_grants([row], "Namespace", 7, {3: 20})
        for change in ({"access_level": 30}, {"state": 1}, {"source_type": "Project"}, {"source_id": 8},
                       {"user_id": 9}, {"eligible": False}):
            with self.assertRaises(ValueError):
                lab.check_grants([row | change], "Namespace", 7, {3: 20})
        with self.assertRaises(ValueError):
            lab.check_grants([row, deepcopy(row)], "Namespace", 7, {3: 20})

    def test_project_dates_follow_mapped_users_and_never_infer_a_grantor(self):
        ids = {"guest": 4, "developer": 6, "maintainer": 5}
        rows = [{"user_id": n, "created_at": f"2022-01-02T03:04:05.00{n}999Z"} for n in (5, 6, 4)]
        dates = lab.direct_dates(rows, ids)
        self.assertEqual(dates, {name: f"2022-01-02T03:04:05.00{n}Z" for name, n in ids.items()})
        for invalid in (None, "2022-01-02", "2022-01-02T03:04:05.123456"):
            with self.assertRaises(ValueError):
                lab.direct_dates([rows[0] | {"created_at": invalid}, *rows[1:]], ids)
        member = {"id": 17, "access_level": 10, "created_at": dates["guest"]}
        original = member | {"created_by": {"id": 22}}
        lab.check_direct(original, "guest", 17, dates, 22)
        lab.check_direct(member, "guest", 17, dates, None)
        for bad in (original, member | {"created_by": None}, member | {"created_at": dates["developer"]},
                    member | {"access_level": 20}, member | {"id": 4}):
            with self.assertRaises(ValueError):
                lab.check_direct(bad, "guest", 17, dates, None)
        with self.assertRaises(ValueError):
            lab.check_direct(original, "guest", 17, dates, 23)

    def test_nested_reporter_profile_requires_the_right_origin_and_outsider_denial(self):
        source = [{"user_id": 7, "created_at": "2022-01-02T03:04:05.999999Z"},
                  {"user_id": 4, "created_at": "2022-01-02T03:04:05.004999Z"}]
        dates = lab.direct_dates(source, {"reporter": 4}, ("reporter",))
        self.assertEqual(dates, {"reporter": "2022-01-02T03:04:05.004Z"})
        row = {"id": 43, "username": "reporter", "access_level": 20, "web_url": "test/reporter",
               "created_at": dates["reporter"]}

        def verify(rows, denial):
            with patch.object(lab, "api", side_effect=rows) as api, patch.object(lab, "request", return_value=denial):
                lab.check_reporter("test", "owner", "outsider", 43, "reporter", dates["reporter"])
                self.assertEqual([call.args[2] for call in api.call_args_list], [
                    "/api/v4/groups/" + route + suffix
                    for route in ("migration/members", "migration/members/all", "migration%2Fnested/members/all")
                    for suffix in ("/43", "?query=reporter")])

        good = [row, [row]] * 3
        verify(good, (404, b"missing"))
        for change in ({"web_url": None}, {"web_url": "elsewhere/reporter"}, {"access_level": 30}, {"id": 41},
                       {"created_at": None}, {"created_at": "2022-01-02T03:04:05.999Z"}):
            with self.assertRaises(ValueError):
                verify([*good[:-1], [row | change]], (404, b"missing"))
        for denial in ((200, b"empty"), (500, b"error"), (403, b"test/reporter")):
            with self.assertRaises(ValueError):
                verify(good, denial)

    def test_export_fixture_grants_guest_only_in_scope_and_before_expiry(self):
        fixture = runpy.run_path(lab.ROOT / "tests/import_members.py")
        grant = {"id": 13, "source_id": 4352, "source_type": "Namespace", "user_id": 6,
                 "access_level": 10, "expires_at": "2099-12-31"}
        with tempfile.TemporaryDirectory() as work:
            tree = Path(work)
            (tree / "_all.ndjson").write_text("4351\n4352\n4353\n4354\n")
            for number, parent in ((4351, None), (4352, 4351), (4353, 4352), (4354, 4351)):
                (tree / f"{number}.json").write_text(json.dumps({"path": str(number), "parent_id": parent}))
            members = tree / "4352/members.ndjson"
            members.parent.mkdir()
            members.write_text(json.dumps(grant))
            visible = fixture["guest_groups"]
            self.assertEqual(visible(tree, "2099-12-30"), {"migrated/4352": 10, "migrated/4352/4353": 10})
            self.assertEqual(visible(tree, "2099-12-31"), {})
            for denied in ({"source_id": 4351}, {"user_id": 7}, {"member_role_id": 1},
                           {"user": {"state": "blocked"}}, {"forge_import_restricted": True}):
                members.write_text(json.dumps(grant | denied))
                self.assertEqual(visible(tree, "2099-12-30"), {})
            members.write_text(json.dumps(grant | {"source_type": "Project", "source_id": 5}))
            self.assertEqual(visible(tree, "2099-12-30"), {})
            self.assertTrue(fixture["has_guest"](members, "Project", 5, "2099-12-30"))

    def test_guest_expiry_and_exact_level_are_required_at_capture_and_on_each_copy(self):
        future = "2099-12-31"
        grant = {"id": 13, "source_id": 7, "source_type": "Project", "user_id": 3,
                 "access_level": 10, "state": 0, "eligible": True, "expires_at": future}
        lab.check_grants([grant], "Project", 7, {3: 10}, future)
        lab.check_guest({"id": 3, "access_level": 10, "expires_at": future}, 3, future)
        for change in ({"expires_at": None}, {"expires_at": "2099-12-30"}, {"access_level": 20}):
            with self.assertRaises(ValueError):
                lab.check_grants([grant | change], "Project", 7, {3: 10}, future)
            with self.assertRaises(ValueError):
                lab.check_guest({"id": 3, "access_level": 10, "expires_at": future} | change, 3, future)
        with self.assertRaises(ValueError):
            lab.check_grants([grant | {"eligible": False}], "Project", 7, {3: 10}, future)
        with self.assertRaises(ValueError):
            lab.check_guest({"id": 4, "access_level": 10, "expires_at": future}, 3, future)

    def test_restored_or_inconclusive_access_after_guest_removal_fails_closed(self):
        valid = {"id": 13, "path_with_namespace": lab.ROUTE, "visibility": "private"}
        for status, body in [(200, json.dumps(valid).encode()), (500, b""), (404, lab.SECRET.encode())]:
            with patch.object(lab, "request", return_value=(status, body)), self.assertRaises(ValueError):
                lab.check_removed_member("test", "owner", "guest", 3, "scope", valid)

    def test_private_actor_identity_mismatch_or_wrong_target_is_rejected(self):
        with patch.object(lab, "HTTPConnection") as connector:
            for url in ("http://example.invalid", "http://127.0.0.1:13/admin", "https://127.0.0.1:13"):
                with self.assertRaises(ValueError):
                    lab.request(url, "credential", "/api/v4/user")
            connector.assert_not_called()


if __name__ == "__main__":
    unittest.main()
