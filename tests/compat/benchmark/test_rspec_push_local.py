"""T01 CLI checks with file-only Git and synthetic HTTP replies. No listeners."""
import base64
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rspec_push_local as runner


def reads():
    return {key: dict(project_status=200, branch_status=200, public=True, main=True) for key in ("id", "path")}


def observation():
    result = dict(stable_refs=True, cases={})
    for key, (line, actor) in runner.upstream.MAPPING.items():
        parent = actor == "parent"
        push = dict(exit=0, decision="accepted") if parent else dict(exit=128, decision="denied")
        row = dict(line=line, membership=actor, operation="push", reads=reads(), push=push)
        if not parent:
            row["receive_get"] = {key: dict(status=403, media="text/plain", body="ce_exact")
                                  for key in ("before", "restart")}
        for stage in ("initial", "restart"):
            state = dict(git_content=True, api_content=True) if parent else dict(no_new_branch=True)
            row[stage] = dict(state, reads=reads(), owner_heads=True, actor_heads=True)
        result["cases"][key] = row
    return result


class PushLocal(unittest.TestCase):
    def setUp(self):
        self.report = observation()
        self.parent, self.subgroup = self.report["cases"].values()

    def test_denial_needs_upstream_text_and_git_failure(self):
        for code, error, expected in (
            (128, b"remote: " + runner.DENIAL, "denied"),
            (1, b"[remote rejected] other", "remote_rejected"),
            (128, b"fatal: The requested URL returned error: 403", "http_403"),
            (128, b"fatal: The requested URL returned error: 404", "http_404"),
            (128, b"connection refused", "unknown"),
            (-9, runner.DENIAL, "unknown"),
            (0, runner.DENIAL, "accepted"),
        ):
            with self.subTest(code=code, expected=expected):
                decision = runner.classify(SimpleNamespace(returncode=code, stderr=error))
                self.assertEqual(decision, expected)
                self.subgroup["push"] = dict(exit=code, decision=decision)
                if expected == "unknown":
                    with self.assertRaisesRegex(ValueError, "unknown transport"):
                        runner.verdict(self.report)
                else:
                    self.assertEqual(runner.verdict(self.report), "local_match" if expected == "denied" else "difference")

    def test_receive_discovery_requires_exact_wire_contract(self):
        origin = runner.local.Local("http://127.0.0.1:10101", SimpleNamespace(poll=lambda: None))
        for status, media, body, expected in (
            (403, "text/plain; charset=utf-8", runner.WIRE_BODY, "local_match"),
            (403, "application/json", runner.WIRE_BODY, "difference"),
            (403, "text/plain", runner.DENIAL, "difference"),
            (403, "text/plain", runner.WIRE_BODY + b"\n", "difference"),
            (404, "text/plain", runner.WIRE_BODY, "difference"),
            (404, "text/plain", b"Not found", "difference"),
            (403, "text/plain", b"private fixture payload", "difference"),
        ):
            with self.subTest(status=status, media=media), patch.object(runner.http.client, "HTTPConnection") as start:
                conn = start.return_value
                response = conn.getresponse.return_value
                response.status = status
                response.getheader.return_value = media
                response.read.return_value = body
                result = runner.receive_read(origin, "synthetic-only")
                start.assert_called_once_with("127.0.0.1", 10101, timeout=12)
                self.assertEqual(conn.request.call_args.args,
                                 ("GET", "/fixture/sample.git/info/refs?service=git-receive-pack"))
                conn.close.assert_called_once_with()
                response.read.assert_called_once_with(4097)
                self.assertNotIn("private fixture", repr(result))
                self.assertNotIn("synthetic-only", repr(result))
                self.subgroup["receive_get"]["restart"] = result
                self.assertEqual(runner.verdict(self.report), expected)

    def test_git_missing_repository_needs_exact_origin_and_repeated_http_404(self):
        url = "http://127.0.0.1:10101/fixture/sample.git"
        result = SimpleNamespace(returncode=128, stderr=f"remote: Not found\nfatal: repository '{url}/' not found\n".encode())
        self.assertEqual(runner.classify(result, url + "-other"), "unknown")
        self.assertEqual(runner.classify(result, url), "missing_repository")
        self.subgroup["push"] = dict(exit=128, decision="missing_repository")
        self.subgroup["receive_get"]["before"] = dict(status=404, media="text/plain", body="not_found")
        with self.assertRaisesRegex(ValueError, "unknown transport"):
            runner.verdict(self.report)
        self.subgroup["receive_get"]["restart"] = dict(status=404, media="text/plain", body="not_found")
        self.assertEqual(runner.verdict(self.report), "difference")
        self.subgroup["push"]["decision"] = "unknown"
        with self.assertRaisesRegex(ValueError, "unknown transport"):
            runner.verdict(self.report)

    def test_missing_or_unavailable_discovery_blocks_a_match(self):
        for status in (401, 403.0, 429, 500, 503):
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "incomplete Git discovery"):
                self.subgroup["receive_get"]["before"]["status"] = status
                runner.verdict(self.report)
        del self.subgroup["receive_get"]["before"]
        with self.assertRaisesRegex(ValueError, "incomplete Git discovery"):
            runner.verdict(self.report)

    def test_discovery_refuses_external_and_stale_origins(self):
        for base, dead in (("http://fixture.invalid", None), ("http://127.0.0.1:10101", 0)):
            origin = runner.local.Local(base, SimpleNamespace(poll=lambda: dead))
            with patch.object(runner.http.client, "HTTPConnection") as conn:
                with self.assertRaises(ValueError):
                    runner.receive_read(origin, "synthetic-only")
                conn.assert_not_called()

    def test_both_actors_and_two_complete_observations_are_required(self):
        self.assertEqual(runner.verdict(self.report), "local_match")
        with patch.dict(self.parent, {"membership": "subgroup"}), self.assertRaises(ValueError):
            runner.verdict(self.report)
        del self.subgroup["restart"]
        with self.assertRaises(KeyError):
            runner.verdict(self.report)
        self.report["cases"].popitem()
        with self.assertRaises(ValueError):
            runner.verdict(self.report)

    def test_changed_heads_or_unwanted_branches_fail(self):
        for state, field in ((self.report, "stable_refs"), (self.parent["restart"], "actor_heads"),
                             (self.parent["initial"], "owner_heads"), (self.parent["restart"], "api_content"),
                             (self.parent["initial"], "git_content"), (self.subgroup["restart"], "no_new_branch"),
                             (self.subgroup["initial"], "actor_heads")):
            with self.subTest(field=field), patch.dict(state, {field: False}):
                self.assertEqual(runner.verdict(self.report), "difference")

    def test_reads_must_prove_both_paths_before_and_after(self):
        self.parent["restart"]["reads"]["id"]["main"] = False
        self.assertEqual(runner.verdict(self.report), "difference")
        self.subgroup["reads"]["path"]["project_status"] = 404
        with self.assertRaisesRegex(ValueError, "unverified actor"):
            runner.verdict(self.report)

    def test_changed_bytes_or_commit_id_do_not_match(self):
        body = dict(file_path="test.txt", ref="topic", commit_id="a" * 40, encoding="base64",
                    content=base64.b64encode(runner.content("subgroup")).decode())
        answer = dict(status=200, body=body)
        self.assertIs(runner.file_matches(answer, "topic", "a" * 40, "subgroup"), True)
        for key in body:
            with self.subTest(field=key), patch.dict(body, {key: "changed"}):
                self.assertIs(runner.file_matches(answer, "topic", "a" * 40, "subgroup"), False)

    def test_failed_checks_do_not_hide_missing_later_fields(self):
        state = self.parent["restart"]
        state["owner_heads"] = False
        with patch.dict(state), self.assertRaises((KeyError, ValueError)):
            del state["api_content"]
            runner.verdict(self.report)
        state["reads"]["id"]["main"] = False
        del state["reads"]["path"]["main"]
        with self.assertRaises((KeyError, ValueError)):
            runner.verdict(self.report)

    def test_incomplete_discovery_after_initial_difference_is_blocked(self):
        self.subgroup["receive_get"]["before"]["status"] = 404
        del self.subgroup["receive_get"]["restart"]["media"]
        with self.assertRaises(ValueError):
            runner.verdict(self.report)

    def test_numbers_and_strings_cannot_stand_in_for_observations(self):
        state = self.subgroup["initial"]
        for obj, key, value in ((state, "no_new_branch", 1), (self.report, "stable_refs", "yes"),
                                (state["reads"]["path"], "branch_status", 200.0),
                                (state["reads"]["id"], "public", 1)):
            with self.subTest(key=key), patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                runner.verdict(self.report)

    def test_origin_must_be_owned_loopback(self):
        for base, dead in (("http://fixture.invalid", None), ("http://127.0.0.1:10101", 0)):
            origin = runner.local.Local(base, SimpleNamespace(poll=lambda: dead))
            with self.assertRaises(ValueError):
                runner.clone(None, origin, {}, "parent", "before", "a" * 40)

    def test_real_git_file_transport_reclone_and_readback(self):
        with tempfile.TemporaryDirectory() as work:
            self.exercise(Path(work))

    def exercise(self, root):
        git = runner.local.git_ops
        execute = git._git
        env = git._environment(root) | {"GIT_ALLOW_PROTOCOL": "file"}
        origin = runner.local.Local("http://127.0.0.1:10101", SimpleNamespace(poll=lambda: None))
        ids = {"parent": 3, "subgroup": 4}
        tokens = {name: "fixture-" + name for name in runner.fixture.NAMES}
        seed = root / "seed"
        git._local(root, env, "init", "--template=", "-b", "main", str(seed))
        (seed / "README.md").write_text("Fixture", encoding="ascii")
        git._local(seed, env, "add", "README.md")
        git._local(seed, env, "commit", "-m", "Initial")
        for group, path in runner.fixture.GROUPS.items():
            repo = root / path / "sample.git"
            repo.parent.mkdir(parents=True, exist_ok=True)
            git._local(root, env, "clone", "--bare", "--template=", str(seed), str(repo))
            if group == "parent":
                hook = repo / "hooks/pre-receive"
                hook.parent.mkdir(exist_ok=True)
                hook.write_bytes(b"#!/bin/sh\necho '" + runner.DENIAL + b"' >&2\nexit 1\n")
                hook.chmod(0o700)

        count = {"push": 0, "clone": 0}

        def file_only(cwd, config, *args):
            if args[0] in ("push", "clone", "ls-remote"):
                url = next(a for a in args if a.startswith(origin.base + "/"))
                actor = ("owner" if args[0] == "ls-remote" else
                         "parent" if "/nested/" in url else "subgroup")
                expected = git._auth(runner.fixture.NAMES[actor], tokens[actor])
                self.assertEqual(config["GIT_CONFIG_VALUE_0"], expected["GIT_CONFIG_VALUE_0"])
                self.assertFalse(any(token in arg for token in tokens.values() for arg in args))
                config = config | {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{root}/.insteadOf",
                                   "GIT_CONFIG_VALUE_0": origin.base + "/"}
                if args[0] in count:
                    count[args[0]] += 1
            return execute(cwd, config | {"GIT_ALLOW_PROTOCOL": "file"}, *args)

        report = {"cases": {}}
        reply = dict(status=403, media="text/plain", body="ce_exact")
        with (patch.object(git, "_git", file_only), patch.object(runner.fixture, "reads", return_value=reads()),
              patch.object(runner, "receive_read", return_value=reply) as discover):
            before = runner.fixture.refs(root, origin, tokens)
            proposals = runner.perform(root, origin, tokens, ids, before, report)
            push = next(iter(proposals.values()))
            answer = dict(status=200, body=dict(file_path="test.txt", ref=push["branch"], commit_id=push["tip"],
                                                encoding="base64", content=base64.b64encode(
                                                    runner.content("subgroup")).decode()))
            with patch.object(runner.client, "exchange", return_value=answer):
                args = (root, origin, tokens, ids, proposals, report)
                first = runner.readback(*args, "initial")
                report["stable_refs"] = runner.readback(*args, "restart") == first
        self.assertEqual(discover.call_count, 2)
        for call in discover.call_args_list:
            self.assertEqual(call.args, (origin, tokens["subgroup"]))
        self.assertEqual(count, {"push": 2, "clone": 6})
        self.assertEqual(runner.verdict(report), "local_match")


if __name__ == "__main__":
    unittest.main()
