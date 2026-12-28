"""Cross-domain negative controls. No network or daemon required."""

from copy import deepcopy
import unittest
from unittest.mock import Mock

import rename

import ledger
import rename_data as d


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


if __name__ == "__main__":
    unittest.main()
