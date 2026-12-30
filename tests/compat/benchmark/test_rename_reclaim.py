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


def run(fault=False, adjust=None, read=None, *, lfs=False, wrong_lfs=False, alter_clone=None):
    j = setup()
    j.with_lfs = lfs
    original = project(7, data.FINAL, 18)
    replacement = project(9, data.OLD, 17)
    fork = dict(id=8, visibility="private", path_with_namespace=data.FORK, forked_from_project=original)
    paths = {"7": data.FINAL, "9": data.OLD, "8": data.FORK, "qa-source%2Forigin": data.OLD,
             "qa-target%2Forigin": data.MOVED, "qa-target%2Frenamed": data.FINAL}

    def request(method, url, actor="owner", payload=None, _media=None, **options):
        status, location, raw, media = 200, None, b"", "application/json"
        if options.get("git"):
            body = None
            if method == "POST":
                meta, = options["data"]["objects"]
                href = BASE+url.removesuffix("batch")+meta["oid"]+"/"+str(meta["size"])
                body = dict(objects=[dict(meta, actions=dict(upload=dict(href=href)))])
        elif method == "POST":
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

    def clone(path, *, lfs_head, lfs_blob):
        blob = data.REPLACEMENT_BLOB if path == data.OLD else data.BLOB
        head = NEW_HEAD if path == data.OLD else OLD_HEAD
        result = dict(head=head, content_sha256=DIGEST, pointer=lfs_blob == blob)
        if lfs_head == head and result["pointer"]:
            result["lfs"] = dict(repository=path, fetch=0, fsck=0, size=len(blob), sha256=ledger.digest(blob))
        if alter_clone:
            alter_clone(j.prefix, path, result)
        return result

    j.client.request.side_effect = request
    j.client.clone.side_effect = clone
    with patch.object(reclaim, "fetch", side_effect=fetch), patch.object(reclaim, "push", return_value=NEW_HEAD):
        for stage in ("before", "moved", "initial.verify", "restart.verify"):
            j.prefix = stage
            reclaim.retained(j)
        reclaim.create(j, with_lfs=lfs)
        for stage in reclaim.POST:
            reclaim.observe(j, stage, fault, with_lfs=lfs, wrong_lfs=wrong_lfs)
    return j


class Reclaim(unittest.TestCase):
    def test_reclaimed_lfs_tracks_commit_pointer_and_object_on_both_processes(self):
        j = run(lfs=True)
        self.assertEqual(len(j.rows), 50)
        self.assertEqual(reclaim.check(j.rows, False, with_lfs=True), [])
        self.assertFalse(any(row["differences"] for row in j.rows))
        self.assertEqual([c.args[0] for c in j.client.clone.call_args_list], [data.FINAL, data.FORK, data.OLD]*2)
        old, new = data.BLOB, data.REPLACEMENT_BLOB
        self.assertEqual(len(old), len(new))
        self.assertNotEqual(ledger.digest(old), ledger.digest(new))
        self.assertEqual(sum(a != b for a, b in zip(old, new, strict=True)), 1)
        post, put = [call for call in j.client.request.call_args_list if call.kwargs.get("git")]
        root = "/"+data.OLD+".git/info/lfs/objects/"
        self.assertEqual(post.args, ("POST", root+"batch"))
        self.assertEqual(post.kwargs["data"]["objects"], [dict(oid=ledger.digest(new), size=len(new))])
        self.assertEqual(put.args, ("PUT", root+ledger.digest(new)+"/"+str(len(new))))
        self.assertEqual(put.kwargs["data"], new)

    def test_healthy_download_from_another_project_is_a_failed_handoff(self):
        j = run(lfs=True, wrong_lfs=True)
        self.assertEqual(reclaim.check(j.rows, False, with_lfs=True, wrong_lfs=True), ["reclaim.lfs.replacement"])
        bad, = [row for row in j.rows if row["differences"]]
        self.assertEqual(bad["selector"], reclaim.LFS_CONTROL)
        self.assertEqual(bad["differences"], ["repository", "commit", "bytes"])
        self.assertEqual(bad["lfs"], dict(repository=data.FINAL, fetch=0, fsck=0, size=len(data.BLOB),
                                         sha256=ledger.digest(data.BLOB)))
        self.assertEqual(bad["content_sha256"], DIGEST)
        with self.assertRaises(ValueError):
            reclaim.check(j.rows, False, with_lfs=True)

    def test_stale_object_of_matching_length_is_a_difference_even_if_fetch_and_fsck_pass(self):
        def corrupt(stage, path, result):
            if stage == reclaim.POST[1] and path == data.OLD:
                result["lfs"]["sha256"] = ledger.digest(data.BLOB)
        j = run(lfs=True, alter_clone=corrupt)
        self.assertEqual(reclaim.check(j.rows, False, with_lfs=True), ["reclaim.lfs.replacement"])
        self.assertEqual(j.rows[-1]["differences"], ["bytes"])

    def test_two_missing_pointer_reads_cannot_pass_with_zero_restart_drift(self):
        def missing(stage, path, result):
            if path == data.FORK:
                result.pop("lfs")
                result["pointer"] = False
        j = run(lfs=True, alter_clone=missing)
        self.assertEqual(reclaim.check(j.rows, False, with_lfs=True), [])
        blocked = [r for r in j.rows if r["status"] == "blocked"]
        self.assertEqual([r["selector"] for r in blocked], [s+".reclaim.lfs.fork" for s in reclaim.POST])
        self.assertTrue(all("pointer" in r["differences"] for r in blocked))

    def test_incomplete_or_misbound_lfs_results_fail_verification(self):
        for wrong in (False, True):
            rows = run(lfs=True, wrong_lfs=wrong).rows
            last = rows[-1]
            for change in (dict(head="c"*40), dict(pointer=1), dict(content_sha256=None), dict(role="reporter"),
                           dict(lfs=dict(last["lfs"], repository=data.FORK)), dict(lfs=dict(last["lfs"], extra=True)),
                           dict(lfs=dict(last["lfs"], fetch=False)), dict(lfs=dict(last["lfs"], fsck=1)),
                           dict(lfs=dict(last["lfs"], size=0)), dict(lfs=dict(last["lfs"], sha256="0"*64))):
                with self.subTest(wrong=wrong, change=change), self.assertRaises(ValueError):
                    reclaim.check(rows[:-1]+[last | change], False, with_lfs=True, wrong_lfs=wrong)
            for changed in (rows[:-1], rows+[last], [r for r in rows if r["selector"] != "handoff.lfs.batch"]):
                with self.assertRaises(ValueError):
                    reclaim.check(changed, False, with_lfs=True, wrong_lfs=wrong)
            with self.assertRaises(ValueError):
                reclaim.check(rows, False)

    def test_disabled_or_combined_controls_cannot_supply_reclaim_evidence(self):
        j = run()
        j.client.clone.assert_not_called()
        self.assertFalse(any(call.kwargs.get("git") for call in j.client.request.call_args_list))
        with self.assertRaises(ValueError):
            reclaim.check(j.rows, False, wrong_lfs=True)
        j = run(True, lfs=True)
        self.assertEqual(reclaim.check(j.rows, True, with_lfs=True), ["reclaim.fetch"])
        with self.assertRaises(ValueError):
            reclaim.check(j.rows, True, with_lfs=True, wrong_lfs=True)

    def test_failed_upload_cannot_create_a_claimed_tip(self):
        def drop(stage, method, url, actor, reply):
            if method == "PUT" and "/info/lfs/" in url:
                reply["status"] = 409
        with self.assertRaisesRegex(ValueError, "unconfirmed replacement upload"):
            run(lfs=True, adjust=drop)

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
