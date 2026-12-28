"""W03 offline controls on deterministic local repositories, without network services."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import clients_git as t05
import git_content as content
import git_content_local as local
import ledger

git = t05.git_ops
JSON = {"content-type": "application/json"}


def timeline(seed, advanced):
    rows = []
    for stage, phases in (("seed", ["empty", "push", "clone", "denied", "refs"]),
                          ("restarted", ["clone", "denied", "refs"]),
                          ("advanced", ["push", "clone", "denied", "refs"])):
        rows.append(dict(stage=stage, git="local_match", graph=deepcopy(advanced if stage == "advanced" else seed),
                         calls=[dict(phase=p, exit=128 if p == "denied" else 0) for p in phases],
                         api=[dict(case_id="w03." + k, status=200, differences=[]) for k in content.CASES]))
    return rows


class Content(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        env = git._environment(root)
        src = root / "source"
        git._fixture(src, env)
        content.commit(src, env, False)
        cls.seed = content.graph(src, env)
        content.commit(src, env, True)
        cls.advanced = content.graph(src, env, advanced=True)
        cls.cases = {name: expected for name, _, expected in content.plan(cls.advanced)}

    def test_graph_fast_forward_and_historical_objects(self):
        before, after = self.seed, self.advanced
        self.assertEqual(before["seed"], after["seed"])
        self.assertNotEqual(before["tip"], after["tip"])
        self.assertEqual(before["blobs"][before["tip"]], after["blobs"][after["seed"]])
        old = before["blobs"][before["tip"]]
        new = after["blobs"][after["tip"]]
        self.assertEqual(old[content.LINK]["mode"], "120000")
        self.assertEqual(old[content.TOOL]["mode"], "100755")
        self.assertEqual(new[content.TOOL]["mode"], "100644")
        self.assertEqual(old[content.TOOL]["oid"], new[content.TOOL]["oid"])
        self.assertNotEqual(old[content.BINARY]["sha256"], new[content.BINARY]["sha256"])

    def test_graph_rejects_stale_clone_even_with_existing_tag(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            env = git._environment(root)
            src = root / "source"
            git._fixture(src, env)
            content.commit(src, env, False)
            for name in ("main", "topic", content.BRANCH):
                git._local(src, env, "update-ref", "refs/remotes/origin/" + name, name)
            git._local(src, env, "switch", "main")
            self.assertEqual(content.graph(src, env, clone=True), self.seed)
            with self.assertRaisesRegex(t05.Difference, "stale_branch"):
                content.graph(src, env, clone=True, advanced=True)

    def test_profile_and_selectors(self):
        self.assertEqual(list(self.cases), list(content.CASES))
        self.assertEqual(len(content.CASES), 13)
        self.assertEqual(len(set(ledger.plan_steps(content.profile()))), 39 * len(ledger.LEGS))
        links = list(content.reviews())
        self.assertEqual(len(links), 8)
        self.assertCountEqual([c for row in links for c in row["scenario_ids"]], ["w03." + k for k in content.CASES])
        paths = {name: path for name, path, _ in content.plan(self.advanced)}
        self.assertEqual(paths["branch"], "branches/feature%2Fcontent")
        self.assertIn(self.seed["tip"], paths["pinned"])

    def test_lightweight_get_requires_empty_message_not_create_null(self):
        expected = self.cases["light"]
        self.assertEqual(expected["message"], "")
        self.assertIsNone(expected["created_at"])
        self.assertEqual(expected["target"], self.seed["main"])
        self.assertEqual(content.errors(expected | {"message": None}, expected), ["/message:type"])
        self.assertEqual(content.errors({k: v for k, v in expected.items() if k != "message"}, expected),
                         ["/message:missing"])

    def test_annotated_target_must_be_tag_object(self):
        tag = self.cases["annotated"]
        self.assertNotEqual(tag["target"], tag["commit"]["id"])
        self.assertEqual(content.errors(tag | dict(target=tag["commit"]["id"]), tag), ["/target:value"])
        self.assertEqual(content.errors(tag | dict(created_at="2023-12-31T19:00:00-05:00"), tag), [])
        self.assertEqual(content.errors(tag | dict(created_at="unknown"), tag), ["/created_at:timestamp"])

    def test_tree_order_and_headers(self):
        page = self.cases["tree.two"]
        headers = JSON | {"x-page": "2", "link": "unused", "x-per-page": "2", "x-total": "4",
                          "x-total-pages": "2", "x-next-page": "", "x-prev-page": "1"}
        self.assertEqual(content.assess("tree.two", page, 200, headers, page), [])
        self.assertIn("pagination", content.assess("tree.two", page, 200, JSON, page))
        stale = headers | {"x-next-page": "3"}
        self.assertIn("pagination", content.assess("tree.two", page, 200, stale, page))
        self.assertIn("/0/id:value", content.assess("tree.two", page, 200, headers, page[::-1]))

    def test_binary_bytes_and_metadata(self):
        wire = self.cases["raw"]
        self.assertEqual(wire, self.cases["blob"])
        self.assertEqual(content.assess("raw", wire, 200, {}, wire[:-1]), [":value"])
        expected = self.cases["binary"]
        self.assertEqual(content.errors(expected | dict(execute_filemode=0), expected), ["/execute_filemode:type"])
        self.assertEqual(content.errors(expected | dict(blob_id="never-export"), expected), ["/blob_id:value"])
        self.assertEqual(content.errors(expected | dict(content=expected["content"] + "\n"), expected), [])
        self.assertEqual(content.errors(expected | dict(content=""), expected), ["/content:value"])

    def test_compare_detects_mode_and_patch(self):
        contract = self.cases["compare.branch"]
        body = deepcopy(contract)
        body["web_url"] = "unused...unused"
        body["diffs"].reverse()
        paths = {diff["new_path"]: diff for diff in body["diffs"]}
        paths[git.GUIDE]["diff"] = "+After restart\n"
        self.assertEqual(content.assess("compare.branch", contract, 200, JSON, body), [])
        paths[content.TOOL]["a_mode"] = "100644"
        paths[git.GUIDE]["diff"] = "unrelated"
        self.assertCountEqual(content.assess("compare.branch", contract, 200, JSON, body),
                              ["guide_patch", "/diffs/2/a_mode:value"])

    def test_compare_preserves_commit_identity(self):
        contract = self.cases["compare.tags"]
        body = deepcopy(contract)
        body["commits"][0]["parent_ids"] = [self.advanced["tip"]]
        self.assertEqual(content.errors(body, contract), ["/commits/0/parent_ids/0:value"])

    def test_restart_mandatory_and_complete(self):
        rows = timeline(self.seed, self.advanced)
        self.assertEqual(local.complete(rows), "local_match")
        for changed in (rows[:1], rows[::-1], rows + rows[:1]):
            with self.assertRaises(ValueError):
                local.complete(changed)
        rows[1]["api"].pop()
        with self.assertRaisesRegex(ValueError, "coverage"):
            local.complete(rows)

    def test_successful_push_by_reporter_fails(self):
        rows = timeline(self.seed, self.advanced)
        rows[1]["calls"][-2]["exit"] = 0
        with self.assertRaisesRegex(t05.Difference, "operation_status"):
            local.complete(rows)

    def test_api_status_cannot_be_ignored(self):
        rows = timeline(self.seed, self.advanced)
        rows[1]["api"][0]["status"] = 404
        self.assertEqual(local.complete(rows), "difference")
        rows[1]["graph"]["tag"] = self.advanced["tip"]
        with self.assertRaisesRegex(t05.Difference, "restart_changed"):
            local.complete(rows)

    def test_fast_forward_cannot_move_prior_tag(self):
        rows = timeline(self.seed, self.advanced)
        rows[2]["graph"]["refs"]["refs/tags/v2.0"] = self.advanced["tip"]
        with self.assertRaisesRegex(t05.Difference, "lost_history"):
            local.complete(rows)


if __name__ == "__main__":
    unittest.main()
