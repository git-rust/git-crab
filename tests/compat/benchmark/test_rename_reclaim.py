"""Private path reuse and a Git remote retained across both restarts."""
import base64
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import ledger
import rename
import rename_data as data
import rename_local
import rename_reclaim as reclaim

BASE = "http://127.0.0.1:10100"
OLD_HEAD = "a"*40
NEW_HEAD = "b"*40
DIGEST = ledger.digest(data.PROOF)


def project(pid, path, group):
    return dict(id=pid, path_with_namespace=path, visibility="private", namespace=dict(id=group),
                http_url_to_repo=BASE+"/"+path+".git")


def setup():
    journey = rename.Journey(Mock(base=BASE), {})
    journey.pid, journey.copy, journey.head = 7, 8, OLD_HEAD
    journey.tracked.update({data.SOURCE: 17, data.TARGET: 18})
    return journey


def run(fault=False, adjust=None, read=None):
    j = setup()
    original = project(7, data.FINAL, 18)
    replacement = project(9, data.OLD, 17)
    fork = dict(id=8, visibility="private", path_with_namespace=data.FORK, forked_from_project=original)
    paths = {"7": data.FINAL, "9": data.OLD, "8": data.FORK, "qa-source%2Forigin": data.OLD,
             "qa-target%2Forigin": data.MOVED, "qa-target%2Frenamed": data.FINAL}

    def request(method, url, actor, payload, _media):
        status, location, raw, media = 200, None, b"", "application/json"
        if method == "POST":
            status, body = 201, replacement
        else:
            path = paths[url.split("?")[0].split("/")[4]]
            body = {data.OLD: replacement, data.FINAL: original, data.FORK: fork}.get(path)
            if actor not in ("owner", "reporter" if path == data.OLD else "maintainer"):
                status, body = 404, {"message": "404 Project Not Found"}
            elif path == data.MOVED:
                status, media = 301, None
                location = BASE+"/api/v4/projects/7?license=true"
                raw = (data.PREFIX+location).encode()
            elif "/repository/files/" in url:
                body = dict(commit_id=NEW_HEAD if path == data.OLD else OLD_HEAD,
                            encoding="base64", content_sha256=DIGEST,
                            content=base64.b64encode(data.PROOF).decode())
        reply = dict(status=status, location=location, body=deepcopy(body), raw=raw, type=media)
        if adjust:
            adjust(j.prefix, method, url, actor, reply)
        return reply

    def fetch(journey, path):
        if read:
            return read(journey, path)
        tip = NEW_HEAD if path == data.OLD and journey.prefix in reclaim.POST else OLD_HEAD
        return dict(head=tip, git_exit=0, sha256=DIGEST)

    j.client.request.side_effect = request
    with patch.object(reclaim, "fetch", side_effect=fetch), patch.object(reclaim, "push", return_value=NEW_HEAD):
        for stage in ("before", "moved", "initial.verify", "restart.verify"):
            j.prefix = stage
            reclaim.retained(j)
        reclaim.create(j)
        for stage in reclaim.POST:
            reclaim.observe(j, stage, fault)
    return j


class Reclaim(unittest.TestCase):
    def test_project_identity_and_six_reads_across_route_changes(self):
        j = run()
        self.assertEqual(len(j.rows), 42)
        self.assertEqual(reclaim.check(j.rows, False), [])
        self.assertEqual([row["selector"] for row in j.rows if row["differences"]], [])
        reads = [r for r in j.rows if r["selector"].endswith(".reclaim.fetch")]
        self.assertEqual([r["head"] for r in reads], [OLD_HEAD]*4+[NEW_HEAD]*2)
        self.assertEqual({r["sha256"] for r in reads}, {DIGEST})
        self.assertEqual({r["repository"] for r in reads}, {data.OLD})
        self.assertEqual([r["status"] for r in j.rows].count(301), 4)
        self.assertEqual([r["status"] for r in j.rows].count(404), 12)

    def test_fresh_success_and_identical_file_do_not_prove_the_join(self):
        j = run(True)
        self.assertEqual(reclaim.check(j.rows, True), ["reclaim.fetch"])
        changed, = [r for r in j.rows if r["differences"]]
        self.assertEqual((changed["selector"], changed["repository"], changed["git_exit"], changed["head"],
                          changed["sha256"], changed["differences"]),
                         (reclaim.CONTROL, data.MOVED, 0, OLD_HEAD, DIGEST, ["commit"]))
        with self.assertRaises(ValueError):
            reclaim.check(j.rows, False)

    def test_same_git_url_new_path_wrong_tip_is_still_a_failure(self):
        def read(journey, path):
            return dict(head=OLD_HEAD, git_exit=0, sha256=DIGEST)
        j = run(read=read)
        self.assertEqual(len([r for r in j.rows if r["differences"] == ["commit"]]), 2)
        self.assertEqual(reclaim.check(j.rows, False), [])

    def test_control_requires_both_fetch_success_and_original_commit(self):
        for change in (dict(git_exit=128), dict(head="c"*40), dict(head=NEW_HEAD), dict(sha256="0"*64)):
            def read(journey, path):
                expected = NEW_HEAD if journey.prefix in reclaim.POST else OLD_HEAD
                return dict(head=expected, git_exit=0, sha256=DIGEST) | (change if path == data.MOVED else {})
            with self.assertRaises(ValueError):
                reclaim.check(run(True, read=read).rows, True)

    def test_unchanged_commit_and_payload_cannot_cross_the_file_api(self):
        def corrupt(stage, method, url, actor, reply):
            if stage == reclaim.POST[-1] and "/repository/files/" in url:
                reply["body"]["commit_id"] = OLD_HEAD
        j = run(adjust=corrupt)
        bad, = [r for r in j.rows if r["differences"]]
        self.assertEqual(bad["differences"], ["commit"])
        self.assertEqual(reclaim.check(j.rows, False), ["reclaim.replacement.file"])

    def test_wrong_visibility_owner_or_fork_rejected(self):
        for wrong in (dict(id=9), dict(visibility="public"), dict(namespace=dict(id=17))):
            def wrong_source(stage, method, url, actor, reply):
                if stage == reclaim.POST[-1] and url == "/api/v4/projects/7":
                    reply["body"].update(wrong)
            with self.assertRaises(ValueError):
                reclaim.check(run(True, wrong_source).rows, True)
        def wrong_fork(stage, method, url, actor, reply):
            if stage == reclaim.POST[-1] and url == "/api/v4/projects/8":
                reply["body"]["forked_from_project"]["id"] = 9
        self.assertEqual(reclaim.check(run(adjust=wrong_fork).rows, False), ["reclaim.fork"])

    def test_no_access_role_or_wrong_redirect_can_mask_the_control(self):
        for changes in (dict(status=301), dict(status=200), dict(body={"message": "not found"})):
            def leak(stage, method, url, actor, reply):
                if stage == reclaim.POST[-1] and actor == "maintainer" and "qa-source" in url:
                    reply.update(changes)
            with self.assertRaises(ValueError):
                reclaim.check(run(True, leak).rows, True)
        def moved(stage, method, url, actor, reply):
            if stage == reclaim.POST[-1] and reply["status"] == 301:
                reply["location"] = BASE+"/api/v4/projects/9?license=true"
        self.assertEqual(len(reclaim.check(run(adjust=moved).rows, False)), 2)

    def test_repeated_or_malformed_creation_cannot_push(self):
        j = setup()
        j.prefix = "restart.verify"
        for pid in (j.pid, j.copy, True, 0):
            j.client.request.return_value = dict(status=201, body=project(pid, data.OLD, 17))
            with patch.object(reclaim, "push") as push, self.assertRaises(ValueError):
                reclaim.create(j)
            push.assert_not_called()
            j = setup()
            j.prefix = "restart.verify"
        j = run()
        j.prefix = "restart.verify"
        with self.assertRaises(ValueError):
            reclaim.create(j)

    def test_missing_repeated_or_misbound_read_invalidates_both_modes(self):
        for fault in (False, True):
            rows = run(fault).rows
            for changed in (rows[1:], rows[:-1], rows+[rows[-1]], rows[1:]+rows[:1]):
                with self.assertRaises(ValueError):
                    reclaim.check(changed, fault)
            for change in (dict(domain="W02"), dict(role="reporter"), dict(route=data.ROUTES["read"]),
                           dict(repository=data.FORK), dict(git_exit=False)):
                with self.assertRaises(ValueError):
                    reclaim.check(rows[:-1]+[rows[-1] | change], fault)

    def test_unrelated_git_endpoint_or_changed_remote_blocks_before_fetch(self):
        with TemporaryDirectory() as tmp:
            j = setup()
            j.client.root = Path(tmp)
            j.prefix = "before"
            with (patch.object(reclaim.client, "endpoint", return_value=10300),
                  patch.object(reclaim.local.git_ops, "_git") as git):
                with self.assertRaises(ValueError):
                    reclaim.fetch(j, data.OLD)
                git.assert_not_called()
            def init(root, env, action, *args):
                if action == "init":
                    (root/".git").mkdir()
                return b"other"

            with (patch.object(reclaim.client, "endpoint", return_value=10100),
                  patch.object(reclaim.local.git_ops, "_local", side_effect=init),
                  patch.object(reclaim.local.git_ops, "_git") as git):
                with self.assertRaises(ValueError):
                    reclaim.fetch(j, data.OLD)
                git.assert_not_called()

    def test_failure_does_not_consume_a_cached_result_or_expose_credentials(self):
        with TemporaryDirectory() as tmp:
            j = setup()
            j.client.root = Path(tmp)
            j.client.tokens = {"owner": "credential-marker"}
            j.prefix = "before"
            origin = BASE+"/"+data.OLD+".git"

            def local(root, env, action, *args):
                self.assertNotIn("GIT_CONFIG_VALUE_0", env)
                if action == "init":
                    (root/".git").mkdir()
                if action == "remote" and args[0] == "get-url":
                    return (origin+"\n").encode()
                self.assertIn(action, ("init", "remote", "for-each-ref"))
                return b""

            with (patch.object(reclaim.client, "endpoint", return_value=10100),
                  patch.object(reclaim.local.git_ops, "_local", side_effect=local),
                  patch.object(reclaim.local.git_ops, "_git", return_value=Mock(returncode=128)) as git):
                reclaim.retained(j)
                _, env, *args = git.call_args.args
                self.assertEqual(args[-2:], ["origin", "refs/heads/main:refs/handoff/before"])
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "http")
                self.assertNotIn("credential-marker", str(args)+str(j.rows))
                self.assertEqual(j.rows[0]["differences"], ["fetch", "bytes", "commit"])
                self.assertIsNone(j.rows[0]["head"])
                self.assertIsNone(j.rows[0]["sha256"])
                j.prefix = "moved"
                with patch.object(reclaim.local.git_ops, "_local", side_effect=[(origin+"\n").encode(), b"cached"]):
                    with self.assertRaises(ValueError):
                        reclaim.retained(j)
                self.assertEqual(git.call_count, 1)

    def test_changed_evidence_cannot_be_marked_clean(self):
        j = run()
        for change in (dict(git_exit=1), dict(head=OLD_HEAD), dict(sha256="0"*64)):
            with self.assertRaises(ValueError):
                reclaim.check(j.rows[:-1]+[j.rows[-1] | change], False)

    def test_default_no_additional_network(self):
        j = Mock()
        with patch.object(reclaim, "retained") as retained:
            rename_local.verify_stage(j, dict(git_access=False), "before", 0)
        retained.assert_not_called()


if __name__ == "__main__":
    unittest.main()
