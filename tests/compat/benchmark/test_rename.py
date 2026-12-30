"""Cross-domain negative controls. No network or daemon required."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import rename

import ledger
import pipelines_local
import rename_clients as transport
import rename_data as d
import rename_local as lab


def graph():
    return dict(
        project=dict(id=8, path_with_namespace=d.FINAL),
        issue=dict(id=9, project_id=8, iid=2),
        search=dict(project_id=8, id=9, iid=2),
        fork=dict(id=10, forked_from_project=dict(id=8, path_with_namespace=d.FINAL)),
        pipeline=dict(id=17, project_id=8, sha="a" * 40),
        job=dict(id=3, pipeline=dict(id=17, sha="a" * 40)),
        file=dict(commit_id="a" * 40, content_sha256=ledger.digest(d.PROOF)),
        clone=dict(head="a" * 40, content_sha256=ledger.digest(d.PROOF)),
        wiki=dict(content="R00needle\n![image](uploads/10/image.png)"),
        image=dict(path="uploads/10/image.png", sha256=ledger.digest(d.IMAGE)),
    )


class TestRename(unittest.TestCase):
    def test_redirect(self):
        base = "http://127.0.0.1:10100"
        path = "/api/v4/projects/8?license=true"
        good = dict(location=base + path, raw=(d.PREFIX + base + path).encode(), type=None)
        self.assertTrue(all(d.redirect(base, 8, good).values()))
        bad = d.redirect(base, 8, dict(location=path, raw=b"", type="application/json"))
        self.assertEqual(
            {k for k, v in bad.items() if not v},
            {"absolute-location", "bare-message", "no-content-type"},
        )

    def test_history(self):
        rows = [
            dict(id=11, project_id=8, push_data=dict(ref="main", commit_from="a", commit_to="b")),
            dict(id=10, project_id=8, push_data=dict(ref="main", commit_from=None, commit_to="a")),
        ]
        self.assertTrue(d.history(rows, 8, "a", "b"))
        for bad in (rows[:1], rows * 2, rows[::-1]):
            self.assertFalse(d.history(bad, 8, "a", "b"))
        self.assertFalse(d.history(rows, 8, "c", "b"))

    def test_discarded_ack_does_not_authorize_repeated_mutation(self):
        client = Mock()
        client.request.return_value = dict(status=200, body=dict(path_with_namespace="other"))
        check = rename.Journey(client, {})
        check.pid = 8
        check.tracked[d.TARGET] = 9
        self.assertIsNone(check.transfer())
        self.assertEqual(len(check.rows), 1)
        self.assertNotIn("other", str(check.rows))
        client.request.assert_called_once_with(
            "PUT", "/api/v4/projects/8/transfer", "owner", dict(namespace=9), None
        )

    def handoff(self):
        client = Mock()
        journey = rename.Journey(client, {})
        journey.pid = 8
        journey.copy = 10
        journey.tracked[d.TARGET] = 9
        data = dict(id=8, namespace=dict(id=9), visibility="private", path_with_namespace=d.MOVED)
        client.request.return_value = dict(status=200, body=data)
        output = dict(control="none", disconnect_transfer=True, steps=journey.rows)
        return journey, output

    def test_close_unparsed_response_and_read_once_by_id(self):
        journey, output = self.handoff()
        self.assertTrue(lab.handoff(journey, output))
        self.assertEqual(lab.summarize(output), {"observed": 1, "unobserved": 1})
        self.assertTrue(output["recovered"])
        self.assertNotIn("expected_status", journey.rows[0])
        with self.assertRaises(ValueError):
            journey.transfer()
        journey.client.disconnect_transfer.assert_called_once_with(8, 9)
        journey.client.request.assert_called_once_with("GET", "/api/v4/projects/8", "owner", None, None)

    def test_recovery_requires_status_identity_namespace_path_and_visibility(self):
        for change in (dict(id=10), dict(namespace={"id": 11}), dict(visibility="public"),
                       dict(path_with_namespace=d.OLD), dict(id=True), None):
            journey, output = self.handoff()
            result = journey.client.request.return_value
            if change is None:
                result["status"] = 302
            else:
                result["body"].update(change)
            self.assertFalse(lab.handoff(journey, output))
            self.assertEqual(output["stage"], "unconfirmed_transfer")
            self.assertEqual(lab.summarize(output), {"difference": 1, "unobserved": 1})
            self.assertFalse(output["recovered"])

    def test_handoff_control_needs_real_fork_identity(self):
        journey, output = self.handoff()
        output["control"] = "wrong-transfer-readback"
        journey.client.request.return_value["body"].update(id=10, path_with_namespace=d.FORK)
        self.assertFalse(lab.handoff(journey, output))
        self.assertTrue(output["recovery_control_matched"])
        journey.client.request.assert_called_once_with("GET", "/api/v4/projects/10", "owner", None, None)
        journey, output = self.handoff()
        output["control"] = "wrong-transfer-readback"
        with self.assertRaises(ValueError):
            lab.handoff(journey, output)

    def test_duplicate_or_unrelated_unknown_result_blocks(self):
        for change in (dict(selector="wrong"), dict(route=d.ROUTES["read"]), dict(expected_status=200),
                       dict(differences=["status"]), None):
            journey, output = self.handoff()
            lab.handoff(journey, output)
            if change:
                journey.rows[0].update(change)
            else:
                journey.rows.append(dict(journey.rows[0], status=200))
            with self.assertRaises(ValueError):
                lab.summarize(output)

    def test_disconnect_failure_does_not_reissue_the_put(self):
        journey, output = self.handoff()
        journey.client.disconnect_transfer.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            lab.handoff(journey, output)
        with self.assertRaises(ValueError):
            lab.handoff(journey, output)
        journey.client.disconnect_transfer.assert_called_once()
        journey.client.request.assert_not_called()
        self.assertFalse(journey.rows)

    def test_transfer_socket_never_reads_http_status(self):
        client = transport.Client(Mock(base="http://127.0.0.1:12001"), {"owner": "fixture"}, None)
        with (patch.object(transport.client, "endpoint", return_value=12001),
              patch.object(transport.http.client, "HTTPConnection") as connect):
            conn = connect.return_value
            conn.sock.recv.return_value = b"H"
            client.disconnect_transfer(8, 9)
            connect.assert_called_once_with("127.0.0.1", 12001, timeout=15)
            args = conn.request.call_args.args
            self.assertEqual(args[:2], ("PUT", "/api/v4/projects/8/transfer"))
            self.assertEqual(ledger.decode(args[2]), {"namespace": 9})
            conn.sock.recv.assert_called_once_with(1, transport.socket.MSG_PEEK)
            conn.getresponse.assert_not_called()
            conn.close.assert_called_once()

    def test_disconnect_requires_numeric_ids_owned_port_and_response_start(self):
        origin = Mock(base="http://127.0.0.1:12001")
        origin.lease = SimpleNamespace(base=origin.base)
        origin.verify.return_value = None
        client = transport.Client(origin, {"owner": "fixture"}, None)
        with patch.object(transport.http.client, "HTTPConnection") as connect:
            for args in ((True, 2), (1, False), (0, 1), (2, "1"), (2, 3)):
                with self.assertRaises(ValueError):
                    client.disconnect_transfer(*args)
            connect.assert_not_called()
            conn = connect.return_value
            with patch.object(transport.client, "endpoint", return_value=12001):
                conn.sock.recv.return_value = b""
                with self.assertRaises(ValueError):
                    client.disconnect_transfer(8, 9)
                conn.close.assert_called_once()
                conn.getresponse.assert_not_called()

    def test_graph(self):
        self.assertEqual(d.edges(graph()), [])

    def test_valid_but_disconnected_objects(self):
        for kind, bad, edge in (
            (
                "fork",
                dict(forked_from_project=dict(id=11, path_with_namespace=d.FINAL)),
                "W03.fork",
            ),
            ("search", dict(iid=1), "W06.search"),
            ("issue", dict(project_id=9), "W04.issue"),
            ("job", dict(pipeline=dict(id=19, sha="a" * 40)), "W07.job"),
            ("pipeline", dict(project_id=10), "W07.pipeline"),
            ("file", dict(content_sha256="b" * 64), "W03.clone"),
            ("wiki", dict(content="R00needle\n![image](uploads/20/image.png)"), "W06.wiki"),
        ):
            data = deepcopy(graph())
            data[kind].update(bad)
            self.assertIn(edge, d.edges(data))

    def test_empty_graph(self):
        self.assertIn("R00.incomplete", d.edges({}))

    def test_scoped_destination(self):
        base = "http://127.0.0.1:10100"
        path = "/api/v4/projects/8?license=true"
        self.assertTrue(d.resolves(base, base + path, 8))
        self.assertTrue(d.resolves(base, path, 8))
        for value in (
            None,
            base + "/api/v4/projects/8",
            base.replace("10100", "10101") + path,
            "//example.invalid" + path,
            path.replace("8", "11"),
        ):
            self.assertFalse(d.resolves(base, value, 8))

    def test_lfs_pointer_and_digest(self):
        self.assertIn(ledger.digest(d.BLOB).encode(), d.POINTER)
        self.assertIn(str(len(d.BLOB)).encode(), d.POINTER)
        self.assertNotEqual(d.POINTER, d.BLOB)

    def test_wiki(self):
        self.assertTrue(d.upload_path("uploads/1a2b/image.png"))
        for bad in (
            None,
            "uploads/../image.png",
            "/uploads/01/image.png",
            "uploads/1a2b/other.png",
        ):
            self.assertFalse(d.upload_path(bad))

    def test_events(self):
        previous = [dict(id=11, project_id=8), dict(id=10, project_id=8)]
        self.assertTrue(d.ordered(previous, 8))
        for bad in (previous * 2, previous[::-1], [], [dict(id=11, project_id=1)]):
            self.assertFalse(d.ordered(bad, 8))

    def test_numeric_identity(self):
        self.assertFalse(d.matches(dict(id=True), dict(id=1)))

    def test_exact_hashes(self):
        self.assertFalse(d.content(dict(content_sha256=ledger.digest(d.PROOF), content="invalid")))


class TestForkLfs(unittest.TestCase):
    base = "http://127.0.0.1:10100"
    tip = "a" * 40

    def snapshots(self, fault="none", damage=None, wrong_identity=False):
        client = Mock(base=self.base)
        check = rename.Journey(client, {"owner": 1}, with_lfs=True, fault=fault)
        check.head = self.tip
        check.pid, check.copy = 8, 10

        def clone(path, *, lfs_head, wrong_lfs):
            self.assertEqual(lfs_head, self.tip)
            self.assertEqual(
                wrong_lfs,
                fault == "wrong-fork-lfs" and path == d.FORK and check.prefix == "restart.verify",
            )
            lfs = dict(
                repository=d.FINAL if wrong_lfs else path,
                fetch=0,
                fsck=0,
                sha256=ledger.digest(d.BLOB),
                size=len(d.BLOB),
            )
            if damage and check.prefix == "restart.verify" and path == d.FORK:
                lfs.update(damage)
            return dict(head=self.tip, content_sha256=ledger.digest(d.PROOF), pointer=True, lfs=lfs)

        client.clone.side_effect = clone
        for check.prefix, path in zip(
            ("before", "moved", "initial.verify", "restart.verify"),
            (*d.PATHS, d.FINAL),
            strict=True,
        ):
            data = {
                key: dict(
                    id=pid,
                    path_with_namespace=repo,
                    http_url_to_repo=self.base + "/" + repo + ".git",
                )
                for key, pid, repo in (("project", check.pid, path), ("fork", check.copy, d.FORK))
            }
            if wrong_identity and check.prefix == "restart.verify":
                data["fork"]["id"] = check.pid
            check.snapshots(data, path)
        self.assertEqual(client.clone.call_count, 8)
        return check.rows

    def test_owner_reads_both_repositories_after_each_change(self):
        rows = self.snapshots()
        self.assertEqual(pipelines_local.drift(rows), [])
        self.assertEqual(pipelines_local.summarize(rows), {"observed": 16})
        probes = [row for row in rows if row["selector"].endswith(".lfs.client")]
        self.assertEqual(len(probes), 8)
        for row in probes:
            self.assertEqual((row["role"], row["domain"], row["route"]), ("owner", "W03", None))
            self.assertEqual(row["sha256"], ledger.digest(d.BLOB))
        self.assertFalse(lab.lfs_control(rows))
        self.assertFalse(lab.lfs_control(rows, require_clean=True))

    def test_identical_payload_from_other_repository_breaks_only_the_handoff(self):
        rows = self.snapshots("wrong-fork-lfs")
        self.assertTrue(lab.lfs_control(rows))
        with self.assertRaises(ValueError):
            lab.lfs_control(rows, require_clean=True)
        self.assertEqual(pipelines_local.drift(rows), ["fork.lfs.client"])
        self.assertEqual(
            [(r["selector"], r["differences"]) for r in rows if r["differences"]],
            [("restart.verify.fork.lfs.client", ["repository"])],
        )
        self.assertEqual(rows[-1]["sha256"], ledger.digest(d.BLOB))
        self.assertEqual(rows[-1]["repository"], d.FINAL)
        with self.assertRaises(ValueError):
            lab.lfs_control(rows[:-1])

    def test_control_rejects_missing_clone_or_unbound_actor(self):
        rows = self.snapshots("wrong-fork-lfs")
        for field, value in (
            ("role", "reporter"),
            ("domain", "W02"),
            ("route", "GET /projects/:id"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                lab.lfs_control(rows[:-1] + [dict(rows[-1], **{field: value})])
        with self.assertRaises(ValueError):
            lab.lfs_control(rows[1:])

    def test_disabled_client_preserves_the_original_clone_schedule(self):
        client = Mock()
        client.clone.return_value = dict(
            head=self.tip, content_sha256=ledger.digest(d.PROOF), pointer=True
        )
        check = rename.Journey(client, {})
        check.head = self.tip
        check.snapshots({}, d.MOVED)
        self.assertEqual([row["selector"] for row in check.rows], ["seed.clone", "seed.fork.clone"])
        self.assertEqual(
            [call.args for call in client.clone.call_args_list], [(d.MOVED,), (d.FORK,)]
        )
        with self.assertRaises(ValueError):
            rename.Journey(client, {}, fault="wrong-fork-lfs")

    def test_wrong_commit_or_pointer_prevents_the_lfs_request(self):
        origin = transport.local.Local(self.base, Mock())
        origin.child.poll.return_value = None
        with TemporaryDirectory() as raw:
            client = transport.Client(origin, {"owner": "credential-marker"}, Path(raw))
            for commit, pointer, path, blob in (
                ("b" * 40, d.POINTER, d.FORK, d.BLOB),
                (self.tip, b"wrong pointer", d.FORK, d.BLOB),
                (self.tip, d.POINTER, d.OLD, d.REPLACEMENT_BLOB),
                (self.tip, d.pointer(d.REPLACEMENT_BLOB), d.FINAL, d.BLOB),
            ):
                reads = [
                    SimpleNamespace(returncode=0, stdout=data)
                    for data in (b"", commit.encode(), d.PROOF, pointer)
                ]
                with (
                    patch.object(transport.local.git_ops, "_git", side_effect=reads),
                    patch.object(client, "fetch_lfs") as fetch,
                ):
                    result = client.clone(path, lfs_head=self.tip, lfs_blob=blob)
                    self.assertNotIn("lfs", result)
                    fetch.assert_not_called()

    def test_partial_or_corrupt_fetch_never_satisfies_the_control(self):
        for bad in (
            dict(fetch=1),
            dict(fsck=1),
            dict(fetch=False),
            dict(sha256="0" * 64),
            dict(size=0),
        ):
            with self.subTest(bad=bad):
                rows = self.snapshots("wrong-fork-lfs", bad)
                self.assertFalse(lab.lfs_control(rows))
                self.assertGreater(len(rows[-1]["differences"]), 1)

    def test_control_requires_the_expected_fork_id_from_rest(self):
        rows = self.snapshots("wrong-fork-lfs", wrong_identity=True)
        self.assertIn("project", rows[-1]["differences"])
        self.assertFalse(lab.lfs_control(rows))

    def test_cli_fetch_uses_verified_endpoint_and_a_fresh_store(self):
        origin = transport.local.Local(self.base, Mock())
        origin.child.poll.return_value = None
        with TemporaryDirectory() as raw:
            repo = Path(raw)
            client = transport.Client(origin, {"owner": "credential-marker"}, repo)
            remote = self.base + "/" + d.FORK + ".git"
            target = self.base + "/" + d.FINAL + ".git/info/lfs"
            oid = ledger.digest(d.BLOB)
            obj = repo / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid

            def invoke(cwd, env, *args):
                self.assertEqual(cwd, repo)
                self.assertNotIn("credential-marker", str(args))
                if args[-3:] == ("fetch", "origin", "HEAD"):
                    self.assertIn("lfs.url=" + target, args)
                    self.assertIn("credential-marker", env.values())
                    obj.parent.mkdir(parents=True)
                    obj.write_bytes(d.BLOB)
                return SimpleNamespace(returncode=0)

            git = transport.local.git_ops
            with (
                patch.object(
                    git,
                    "_local",
                    side_effect=[remote.encode(), ("Endpoint=" + target + " (auth=none)").encode()],
                ),
                patch.object(git, "_git", side_effect=invoke) as run,
            ):
                evidence = client.fetch_lfs(repo, {}, d.FORK, True)
            self.assertEqual(
                evidence, dict(repository=d.FINAL, fetch=0, fsck=0, sha256=oid, size=len(d.BLOB))
            )
            self.assertEqual(run.call_count, 2)
            with (
                patch.object(
                    git, "_local", side_effect=[remote.encode(), ("Endpoint=" + target).encode()]
                ),
                patch.object(git, "_git") as run,
                self.assertRaises(ValueError),
            ):
                client.fetch_lfs(repo, {}, d.FORK, True)
            run.assert_not_called()

    def test_wrong_lfs_endpoint_is_rejected_before_credentials(self):
        origin = transport.local.Local(self.base, Mock())
        origin.child.poll.return_value = None
        client = transport.Client(origin, {}, Path("."))
        remote = self.base + "/" + d.FORK + ".git"
        git = transport.local.git_ops
        with (
            patch.object(
                git, "_local", side_effect=[remote.encode(), b"Endpoint=https://example.invalid/"]
            ),
            patch.object(git, "_git") as run,
            self.assertRaises(ValueError),
        ):
            client.fetch_lfs(Path("."), {}, d.FORK, False)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
