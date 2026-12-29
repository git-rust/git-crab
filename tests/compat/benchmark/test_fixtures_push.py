"""Private F04 Git push and independent owner readback controls."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fixtures
import fixtures_local as local
import fixtures_overlap as overlap
import fixtures_push as push
import ledger


def outcome(code, out=b"", err=b""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class Push(unittest.TestCase):
    def setUp(self):
        graph = fixtures.plan(35)
        lease = fixtures.Lease("http://127.0.0.1:8123", 1, "lab", "pg", "git")
        origin = fixtures.Origin(lease, Mock(return_value=lease), "unused")
        self.tenant = SimpleNamespace(
            side="candidate", graph=graph, origin=origin, commits=[str(i)*40 for i in range(1, 4)],
            ids={"projects": {"private": 11, "personal": 12}}, request=Mock(side_effect=self.cleanup),
            paths={"private": graph["groups"]["root"]["path"] + "/division/team/private",
                   "personal": graph["users"]["owner"] + "/personal"},
            tokens={"owner": "owner-placeholder", "outsider": "outsider-placeholder"})
        self.tips = {k: self.tenant.commits[i] for k, i in graph["git"]["tips"].items()}
        self.refs = {alias: self.tips.copy() for alias in self.tenant.paths}
        self.codes = {"private": "created", "personal": "hidden"}
        self.apply = {"private": True, "personal": False}
        self.cross = False
        self.substitute = False
        self.original = push.git_ops._git
        self.calls = []
        self.enterContext(patch.object(push.git_ops, "_git", side_effect=self.git))

    def cleanup(self, actor, method, path, **options):
        self.assertEqual((actor, method), ("owner", "DELETE"))
        alias, = (key for key, pid in self.tenant.ids["projects"].items() if path.startswith(f"/projects/{pid}/"))
        del self.refs[alias][path.rsplit("/", 1)[-1]]

    def git(self, root, env, *args):
        if args[0] not in ("push", "ls-remote"):
            self.assertNotIn("GIT_CONFIG_VALUE_0", env)
            return self.original(root, env, *args)
        role = "outsider" if args[0] == "push" else "owner"
        credentials = push.git_ops._auth(self.tenant.graph["users"][role], self.tenant.tokens[role])
        for key, value in credentials.items():
            if env.get(key) != value:
                self.fail(f"Unexpected Git authentication setting for {key}")
        self.assertNotIn("placeholder", str(args))
        self.assertNotIn("Authorization", str(args))
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "http")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertFalse(any(k.lower().endswith("_proxy") for k in env))
        url, = (arg for arg in args if arg.startswith("http://127.0.0.1:8123/"))
        alias = url.split("/")[-1].removesuffix(".git")
        self.calls.append((args[0], alias))
        if args[0] == "ls-remote":
            raw = "".join(f"{oid}\trefs/heads/{name}\n" for name, oid in self.refs[alias].items())
            return outcome(0, raw.encode())
        self.assertEqual(args[1], "--porcelain")
        name = args[-1].removeprefix("HEAD:refs/heads/")
        self.assertTrue(name.startswith("f04-push-"))
        tip = self.original(root, push.git_ops._environment(root), "rev-parse", "HEAD").stdout.decode().strip()
        if self.apply[alias]:
            self.refs[alias][name] = self.tenant.commits[0] if self.substitute else tip
        if self.cross and alias == "private":
            self.refs["personal"][name] = tip
        if self.codes[alias] == "created":
            return outcome(0, f"To {url}\n*\t{args[-1]}\t[new branch]\nDone\n".encode())
        if self.codes[alias] == "forbidden":
            return outcome(128, err=f"fatal: unable to access '{url}/': The requested URL returned error: 403\n".encode())
        return outcome(128, err=f"fatal: repository '{url}/' not found\n".encode())

    def test_allowed_push_and_denied_fork_leave_original_tips(self):
        row = push.probe(self.tenant, "promoted")
        self.assertEqual(row, dict(git_push="created", git_ref=True, fork_push="hidden", fork_ref=False))
        self.assertEqual([a for cmd, a in self.calls if cmd == "push"], ["private", "personal"])
        self.assertEqual(self.refs, dict.fromkeys(self.refs, self.tips))
        self.tenant.request.assert_called_once()

    def test_revocation_and_reporter_are_different_denials(self):
        self.apply["private"] = False
        for reason in ("hidden", "forbidden"):
            self.codes["private"] = reason
            row = push.probe(self.tenant, "revoked")
            self.assertEqual((row["git_push"], row["git_ref"]), (reason, False))
        self.tenant.request.assert_not_called()

    def test_lost_push_and_effect_after_denial_are_independent(self):
        self.apply["private"] = False
        self.apply["personal"] = True
        row = push.probe(self.tenant, "promoted")
        self.assertEqual(row, dict(git_push="created", git_ref=False, fork_push="hidden", fork_ref=True))
        self.assertEqual(self.refs, dict.fromkeys(self.refs, self.tips))

    def test_unexpected_fork_ref_stops_before_second_push(self):
        self.cross = True
        with self.assertRaises(fixtures.FixtureError):
            push.probe(self.tenant, "promoted")
        self.assertNotIn(("push", "personal"), self.calls)

    def test_changed_existing_tip_stops_before_first_write(self):
        self.refs["personal"]["main"] = "9"*40
        with self.assertRaises(fixtures.FixtureError):
            push.probe(self.tenant, "direct")
        self.assertFalse(any(cmd == "push" for cmd, _ in self.calls))

    def test_malformed_or_duplicate_advertised_branch_is_not_a_tip(self):
        row = b"1"*40 + b"\trefs/heads/main\n"
        with tempfile.TemporaryDirectory() as root:
            session = push.Session(self.tenant, Path(root))
            for data in (row + row, row + b"2"*40 + row[40:], row[1:], row.replace(b"heads", b"tags")):
                with patch.object(session, "remote", return_value=outcome(0, data)):
                    with self.assertRaises(fixtures.FixtureError):
                        session.heads("private")

    def test_existing_commit_cannot_substitute_for_newly_pushed_tip(self):
        self.substitute = True
        with self.assertRaises(fixtures.FixtureError):
            push.probe(self.tenant, "promoted")
        self.assertNotIn(("push", "personal"), self.calls)
        self.tenant.request.assert_not_called()

    def test_successful_cleanup_response_must_remove_the_ref(self):
        self.tenant.request.side_effect = None
        with self.assertRaises(fixtures.FixtureError):
            push.probe(self.tenant, "promoted")

    def test_lost_lease_after_first_push_stops_the_fork_probe(self):
        self.tenant.origin.verify.side_effect = [self.tenant.origin.lease]*5 + [None]
        with self.assertRaises(ValueError):
            push.probe(self.tenant, "promoted")
        self.assertIn(("push", "private"), self.calls)
        self.assertNotIn(("push", "personal"), self.calls)

    def test_swapped_route_and_unverified_lease_do_not_reach_git(self):
        private = self.tenant.paths["private"]
        self.tenant.paths["private"] = self.tenant.paths["personal"]
        with self.assertRaises(fixtures.FixtureError):
            push.probe(self.tenant, "direct")
        self.tenant.paths["private"] = private
        self.tenant.origin.verify.return_value = None
        with self.assertRaises(ValueError):
            push.probe(self.tenant, "direct")
        self.assertFalse(self.calls)

    def test_failed_connection_or_wrong_ref_is_not_an_access_verdict(self):
        url = "http://127.0.0.1:8123/lab/private.git"
        for result in (outcome(128, err=b"connection refused"), outcome(1, err=b"error: 403"),
                       outcome(128, err=b"fatal: repository 'another' not found"),
                       outcome(0, out=f"To {url}\n*\tHEAD:refs/heads/wrong\t[new branch]\nDone\n".encode())):
            with self.assertRaises(fixtures.FixtureError):
                push.classify(result, url, "HEAD:refs/heads/probe")

    def test_real_git_porcelain_distinguishes_new_branch_from_no_op(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, target = root / "source", root / "target.git"
        source.mkdir()
        target.mkdir()
        env = push.git_ops._environment(source) | {"GIT_ALLOW_PROTOCOL": "file"}
        push.git_ops._local(source, env, "init", "--template=", "-b", "probe")
        push.git_ops._local(target, env, "init", "--template=", "--bare")
        push.git_ops._local(source, env, "commit", "--allow-empty", "-m", "fixture [skip ci]")
        spec = "HEAD:refs/heads/f04-push-promoted"
        args = source, env, "push", "--porcelain", str(target), spec
        self.assertEqual(push.classify(self.original(*args), str(target), spec), "created")
        repeated = self.original(*args)
        self.assertEqual(repeated.returncode, 0)
        with self.assertRaises(fixtures.FixtureError):
            push.classify(repeated, str(target), spec)


class Evidence(unittest.TestCase):
    def setUp(self):
        self.rows = {s: {k: overlap.expected(k, push=True) for k in overlap.PHASES} for s in fixtures.SIDES}
        self.graph = fixtures.plan(35)
        self.access = {s: deepcopy(self.graph["roles"]) for s in fixtures.SIDES}

    def test_expected_push_history_preserves_reporter_downgrade_and_revocation(self):
        rows = list(self.rows["reference"].values())
        self.assertEqual([r["git_push"] for r in rows], [
            "hidden", "forbidden", "created", "forbidden", "created",
            "created", "created", "hidden", "created", "hidden"])
        self.assertTrue(all(r["fork_push"] == "hidden" and not r["fork_ref"] for r in rows))
        self.assertEqual(overlap.differences(self.rows, push=True), [])

    def test_git_differences_survive_green_rest_and_branch_flags(self):
        self.rows["candidate"]["revoked"].update(git_push="created", git_ref=True)
        self.rows["reference"]["direct"].update(fork_ref=True)
        self.assertEqual([r["probe"] for r in overlap.differences(self.rows, push=True)],
                         ["fork_ref", "git_push", "git_ref"])

    def test_malformed_or_partial_transports_block_replay(self):
        for key, value in (("fork_ref", 0), ("git_ref", 1), ("git_push", "failed"), ("fork_push", 404)):
            rows = deepcopy(self.rows)
            rows["reference"]["direct"][key] = value
            with self.assertRaises(ValueError):
                overlap.differences(rows, push=True)
        with self.assertRaises(ValueError):
            overlap.differences(self.rows, writes=True)
        del self.rows["candidate"]["promoted"]["create"]
        with self.assertRaises(ValueError):
            overlap.differences(self.rows, push=True)

    def test_receipt_replay_includes_original_access_matrix_and_fork_denials(self):
        for side in fixtures.SIDES:
            self.access[side]["admin"].update(private=404, personal=404)
        result = local.report(self.graph, self.access, "a"*64, overlap=self.rows, push=True)
        self.assertEqual((result["format_version"], result["paired"], result["behavioral_passes"]), (10, False, 0))
        self.assertEqual(len(result["differences"]), 4)
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"git.json"
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="a"*64, verify=path,
                               admin_cycle=False, share_cycle=False, expiry_cycle=False, bot_cycle=False, push_cycle=True)

        def verify():
            path.write_bytes(ledger.encode(result))
            args.sha256 = ledger.digest(path.read_bytes())
            return local.verify(args)

        self.assertEqual(verify(), result)
        args.push_cycle, args.branch_cycle = False, True
        with self.assertRaises(ValueError):
            verify()
        args.push_cycle, args.branch_cycle = True, False
        result["overlap_cycle"]["reference"]["revoked"]["fork_ref"] = True
        with self.assertRaises(ValueError):
            verify()
