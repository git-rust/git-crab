"""F04 fast-forward controls across direct and inherited role changes."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fixtures
import fixtures_local as local
import fixtures_overlap as overlap
import fixtures_protected as protected
import fixtures_push as push
import ledger

URL = "http://127.0.0.1:8123/lab/private.git"


def result(code, refspec=None, outcome="", error=b""):
    output = f"To {URL}\n{outcome[0]}\t{refspec}\t{outcome[1:]}\nDone\n".encode() if refspec else b""
    return SimpleNamespace(returncode=code, stdout=output, stderr=error)


class FastForward(unittest.TestCase):
    def setUp(self):
        self.graph = fixtures.plan(35)
        self.tenant = SimpleNamespace(graph=self.graph, side="reference", project="/projects/11",
                                      request=self.request, _exchange=self.read)
        self.rule = None
        self.mode = "forward"
        self.changes = True
        self.cross = False
        self.accept_cleanup = True
        self.parents = []
        self.enterContext(patch.object(push, "Session", side_effect=self.session))

    def session(self, tenant, root):
        env = push.git_ops._environment(root)
        self.root, self.env = root, env
        push.git_ops._local(root, env, "init", "--template=", "-b", "base")
        push.git_ops._local(root, env, "commit", "--allow-empty", "-m", "F04 seed")
        first = push.git_ops._local(root, env, "rev-parse", "HEAD").decode().strip()
        tenant.commits = [first, "2"*40, "3"*40]
        self.baseline = {"main": "3"*40, "point-000": first}
        self.tips = {k: self.baseline.copy() for k in ("private", "personal")}
        return SimpleNamespace(env=env, urls={"private": URL}, heads=lambda alias: self.tips[alias].copy(),
                               remote=self.remote, original=self.baseline.copy())

    def request(self, role, method, path, body=None, *, status=200, shape=dict):
        self.assertEqual(role, "owner")
        name = path.split("/")[-1]
        if "/protected_branches" in path:
            if method == "POST":
                self.assertIsNone(self.rule)
                self.assertEqual(status, 201)
                self.rule = dict(name=body["name"], allow_force_push=body["allow_force_push"],
                                 push_access_levels=[dict(access_level=body["push_access_level"])],
                                 merge_access_levels=[dict(access_level=body["merge_access_level"])])
            elif method == "DELETE":
                self.assertEqual(name, self.rule["name"])
                self.rule = None
            else:
                self.assertEqual(status, 404 if self.rule is None else 200)
            return self.rule
        if method == "POST":
            name = body["branch"]
            self.assertNotIn(name, self.tips["private"])
            self.tips["private"][name] = body["ref"]
        if method == "DELETE":
            self.assertIsNone(self.rule)
            self.assertNotIn(name, self.baseline)
            if self.accept_cleanup:
                del self.tips["private"][name]
            return None
        return dict(name=name, protected=bool(self.rule and name == self.rule["name"]),
                    commit=dict(id=self.tips["private"][name]), can_push=True)

    def read(self, role, method, path):
        self.assertEqual((role, method), ("outsider", "GET"))
        if self.mode == "hidden":
            return 404, dict(message="Not Found")
        return 200, self.request("owner", "GET", path)

    def remote(self, role, command, *args):
        if command == "fetch":
            self.assertEqual(role, "owner")
            return result(0)
        self.assertEqual((role, command), ("outsider", "push"))
        self.assertEqual(args[:-1], ("--porcelain", URL))
        tip, name = args[-1].split(":refs/heads/")
        old = self.tips["private"][name]
        parent = push.git_ops._local(self.root, self.env, "rev-parse", tip+"^").decode().strip()
        self.assertEqual(old, parent)
        self.parents.append((name, old, tip))
        if self.changes:
            self.tips["private"][name] = tip
        if self.cross:
            self.tips["personal"][name] = tip
        if self.mode == "hidden":
            return result(128, error=f"fatal: repository '{URL}/' not found\n".encode())
        if self.mode == "protected":
            return result(1, args[-1], "![remote rejected] (pre-receive hook declined)",
                          b"remote: protected branch requires a merge request")
        return result(0, args[-1], f" {old[:7]}..{tip[:7]}")

    def test_denied_objects_do_not_enter_the_next_accepted_history(self):
        with protected.handoff(self.tenant) as probe:
            self.mode, self.changes = "hidden", False
            denied = probe("before")
            self.mode, self.changes = "forward", True
            first = probe("promoted")
            second = probe("stronger_direct")
            self.assertEqual(denied["protected_push"], "hidden")
            self.assertIs(denied["protected_advanced"], False)
            self.assertEqual(first["protected_push"], "forward")
            self.assertIs(second["control_advanced"], True)
        self.assertEqual(self.parents[0][1], self.parents[2][1])
        self.assertEqual(self.parents[2][2], self.parents[4][1])
        self.assertEqual(self.tips, dict.fromkeys(self.tips, self.baseline))
        self.assertIsNone(self.rule)

    def test_success_and_denial_cannot_override_actual_refs(self):
        with protected.handoff(self.tenant) as probe:
            self.changes = False
            lost = probe("promoted")
            self.changes, self.mode = True, "protected"
            leaked = probe("team_fallback")
        self.assertEqual((lost["protected_push"], lost["protected_advanced"]), ("forward", False))
        self.assertEqual((leaked["protected_push"], leaked["protected_advanced"]), ("protected", True))

    def test_changed_fork_or_wrong_project_tip_blocks(self):
        for fault in ("fork", "main"):
            self.cross = fault == "fork"
            with self.subTest(fault=fault), self.assertRaises(fixtures.FixtureError):
                with protected.handoff(self.tenant) as probe:
                    if fault == "main":
                        self.tips["private"]["main"] = "9"*40
                    probe("promoted")
            self.rule = None

    def test_changed_rule_stops_before_a_push(self):
        for change in (dict(allow_force_push=True), dict(push_access_levels=[dict(access_level=30)]),
                       dict(push_access_levels=[dict(access_level=40, deploy_key_id=1)]),
                       dict(merge_access_levels=[]), dict(name="main")):
            with self.subTest(change=change), self.assertRaises(fixtures.FixtureError):
                with protected.handoff(self.tenant) as probe:
                    self.rule.update(change)
                    probe("promoted")
            self.rule = None
        self.assertEqual(self.parents, [])

    def test_missing_denial_message_blocks_before_push(self):
        self.tenant._exchange = lambda *_: (404, {"message": " "})
        with self.assertRaises(fixtures.FixtureError):
            with protected.handoff(self.tenant) as probe:
                probe("revoked")
        self.assertEqual(self.parents, [])

    def test_ignored_cleanup_is_not_success(self):
        self.accept_cleanup = False
        with self.assertRaises(fixtures.FixtureError):
            with protected.handoff(self.tenant) as probe:
                probe("promoted")

    def test_wrong_ref_unrelated_hook_and_non_forward_are_not_verdicts(self):
        old, tip = "1"*40, "2"*40
        refspec = tip + ":refs/heads/f04-guard"
        denied = "![remote rejected] (pre-receive hook declined)"
        for reply in (result(1, refspec, denied, b"hook unavailable"),
                      result(0, refspec+"-other", " 1111111..2222222"),
                      result(0, refspec, " 0000000..2222222"), result(0, refspec, " 1111111..3333333"),
                      result(0, refspec, "=[up to date]"), result(0, refspec, "+1111111...2222222")):
            with self.assertRaises(fixtures.FixtureError):
                protected.classify(reply, URL, refspec, old, tip)


class Matrix(unittest.TestCase):
    def setUp(self):
        self.rows = {s: {k: overlap.expected(k, protected=True) for k in overlap.PHASES} for s in fixtures.SIDES}

    def test_control_and_protected_rights_separate_after_removing_maintainer(self):
        rows = list(self.rows["reference"].values())
        self.assertEqual([r["protected_push"] for r in rows], [
            "hidden", "forbidden", "protected", "forbidden", "forward", "forward",
            "protected", "hidden", "protected", "hidden"])
        self.assertEqual([r["control_advanced"] for r in rows],
                         [False, False, True, False, True, True, True, False, True, False])
        self.assertEqual(overlap.differences(self.rows, protected=True), [])

    def test_readback_and_actual_permissions_are_independent(self):
        self.rows["reference"]["team_fallback"].update(protected_advanced=True)
        self.rows["candidate"]["revoked"].update(control_push="forward")
        changes = overlap.differences(self.rows, protected=True)
        self.assertEqual([row["probe"] for row in changes], ["protected_advanced", "control_push"])

    def test_reject_incomplete_or_untyped_evidence(self):
        for field, value in (("protected_push", "denied"), ("protected_advanced", 1),
                             ("control_read", True), ("control_allowed", 1)):
            rows = deepcopy(self.rows)
            rows["candidate"]["promoted"][field] = value
            with self.assertRaises(ValueError):
                overlap.differences(rows, protected=True)
        with self.assertRaises(ValueError):
            overlap.differences(self.rows, push=True)
        del self.rows["reference"]["direct"]["protected_push"]
        with self.assertRaises(ValueError):
            overlap.differences(self.rows, protected=True)

    def test_report_rejects_ambiguous_evidence_modes(self):
        graph = fixtures.plan(35)
        access = {s: deepcopy(graph["roles"]) for s in fixtures.SIDES}
        with self.assertRaises(ValueError):
            local.report(graph, access, "a"*64, overlap=self.rows, branch=True, protected=True)

    def test_replay_preserves_admin_differences_and_rejects_rehashed_ref_substitution(self):
        graph = fixtures.plan(35)
        access = {s: deepcopy(graph["roles"]) for s in fixtures.SIDES}
        for side in fixtures.SIDES:
            access[side]["admin"].update(private=404, personal=404)
        record = local.report(graph, access, "a"*64, overlap=self.rows, protected=True)
        self.assertEqual((record["format_version"], record["paired"], record["behavioral_passes"]), (11, False, 0))
        self.assertEqual(len(record["differences"]), 4)
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"protected.json"
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="a"*64, verify=path,
                               admin_cycle=False, share_cycle=False, expiry_cycle=False, bot_cycle=False,
                               protected_cycle=True)

        def replay():
            path.write_bytes(ledger.encode(record))
            args.sha256 = ledger.digest(path.read_bytes())
            return local.verify(args)

        self.assertEqual(replay(), record)
        self.rows["candidate"]["revoked"]["protected_advanced"] = True
        with self.assertRaises(ValueError):
            replay()
