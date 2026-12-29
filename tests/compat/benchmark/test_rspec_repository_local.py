"""T01 repository translations against synthetic REST responses and real local Git."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import rspec_repository_local as repo


def reply(status, body=None, media="application/json"):
    return status, {"content-type": media}, repo.ledger.encode(body) if body is not None else b""


def file_responses():
    return [
        reply(201, dict(id=134, name=repo.FILES, path=repo.FILES, path_with_namespace=repo.path(repo.FILES),
                        default_branch=None)),
        reply(201, dict(file_path=repo.FILE_PATH, branch="main")),
        reply(200, repo.FILE_RESPONSE),
        reply(204),
        reply(200, []),
        reply(202, {"message": "202 Accepted"}),
    ]


class Repository(unittest.TestCase):
    def exercise(self, responses):
        log = []
        with patch.object(repo.client, "resource_exchange", side_effect=responses) as call:
            repo.files(None, "fixture", log)
        return log, [item.args[2:] for item in call.call_args_list]

    def test_namespace_and_repeated_unicode_path_encoded_once(self):
        log, calls = self.exercise(file_responses())
        target = "/api/v4/projects/" + quote(repo.path(repo.FILES), safe="")
        resource = target + "/repository/files/f%C3%B8o%2Fb%C3%A3%C2%AE%2Ff%C3%B8o%2Fb%C3%A3%C2%AE"
        self.assertEqual(len(log), 6)
        self.assertTrue(all(item["ok"] for item in log))
        self.assertEqual(calls[2], ("GET", resource + "?ref=main", None))
        self.assertEqual(calls[3], ("DELETE", resource + "?branch=main&commit_message=Remove+README.md", None))
        self.assertEqual(calls[5], ("DELETE", target, None))

    def test_wrong_project_blocks_all_writes(self):
        for field in ({"id": True}, {"name": "other"}, {"path": "other"}, {"path_with_namespace": "other/x"},
                      {"default_branch": "next"}):
            first = dict(name=repo.FILES, path=repo.FILES, path_with_namespace=repo.path(repo.FILES), id=1)
            log, calls = self.exercise([reply(201, first | field)])
            self.assertFalse(log[-1]["ok"])
            self.assertEqual(len(calls), 1)

    def test_wrong_file_on_success_blocks_both_deletes(self):
        for key in repo.FILE_RESPONSE:
            responses = file_responses()
            responses[2] = reply(200, repo.FILE_RESPONSE | {key: "untrusted-payload"})
            log, calls = self.exercise(responses[:3])
            self.assertFalse(log[-1]["ok"])
            self.assertNotIn("untrusted-payload", str(log))
            self.assertEqual(len(calls), 3)

    def test_successful_write_wrong_path(self):
        log, _ = self.exercise(file_responses()[:1] + [reply(201, dict(file_path="bã®", branch="main"))])
        self.assertFalse(log[-1]["ok"])

    def test_invalid_content_type_and_ambiguous_json(self):
        for value in (reply(200, repo.FILE_RESPONSE, "text/plain"),
                      (200, {"content-type": "application/json"}, b'{"a":1,"a":2}')):
            log, _ = self.exercise(file_responses()[:2] + [value])
            self.assertFalse(log[-1]["ok"])

    def test_delete_204_must_be_empty(self):
        log, _ = self.exercise(file_responses()[:3] + [reply(204, {})])
        self.assertFalse(log[-1]["ok"])

    def test_nonempty_tree_blocks_project_removal(self):
        log, calls = self.exercise(file_responses()[:4] + [reply(200, [{"name": "stale"}])])
        self.assertEqual(len(calls), 5)
        self.assertFalse(log[-1]["ok"])

    def test_project_deletion_needs_expected_message_and_status(self):
        for item in (reply(202, {}), reply(200, {"message": "202 Accepted"})):
            log, _ = self.exercise(file_responses()[:5] + [item])
            self.assertFalse(log[-1]["ok"])

    def test_wrong_branch_tip_does_not_match_even_if_message_matches(self):
        record = {"name": "create-branch", "commit": {"id": "a"*40, "title": repo.MESSAGE}}
        self.assertTrue(repo.branch_matches(record, "create-branch", "a"*40))
        self.assertFalse(repo.branch_matches(record, "create-branch", "b"*40))
        self.assertFalse(repo.branch_matches(record, "delete-branch", "a"*40))
        self.assertFalse(repo.branch_matches({"name": "create-branch", "commit": None}, "create-branch", "a"*40))

    def test_missing_extra_duplicate_or_wrong_ref(self):
        sha = "a"*40
        main = f"{sha}\trefs/heads/main\n"
        created = f"{sha}\trefs/heads/create-branch\n"
        deleted = f"{sha}\trefs/heads/delete-branch\n"
        self.assertTrue(repo.heads_match(created + main, sha, "create-branch"))
        for raw in (main, main + created + created, main + created + deleted, main + deleted,
                    main + created.replace(sha, "b"*40)):
            self.assertFalse(repo.heads_match(raw, sha, "create-branch"))

    def test_checkout_rejects_another_commit_with_same_message_and_file(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            env = repo.local.git_ops._environment(root)
            sha = repo.initial_commit(root, env)
            self.assertTrue(repo.checkout_matches(root, env, "main", sha))
            self.assertFalse(repo.checkout_matches(root, env, "create-branch", sha))
            repo.local.git_ops._local(root, env, "commit", "--allow-empty", "-m", repo.MESSAGE)
            self.assertFalse(repo.checkout_matches(root, env, "main", sha))

    def test_no_full_match_from_prefix_or_reordered_evidence(self):
        log, _ = self.exercise(file_responses())
        self.assertTrue(repo.matches(log, repo.FILE_STEPS))
        self.assertFalse(repo.matches(log[:3], repo.FILE_STEPS))
        self.assertFalse(repo.matches(log[::-1], repo.FILE_STEPS))

    def test_change_only_applies_after_a_matching_read(self):
        for body, injected in ((repo.FILE_RESPONSE, True), ({"content": "wrong"}, False)):
            log = []
            with patch.object(repo.client, "resource_exchange", side_effect=file_responses()[:2] + [reply(200, body)]):
                repo.files(None, "fixture", log, change="file")
            self.assertIs(log[-1]["changed"], injected)
            self.assertFalse(log[-1]["ok"])

    def test_changed_tip_preserves_status_and_blocks_branch_deletion(self):
        from types import SimpleNamespace
        sha = "a"*40
        origin = SimpleNamespace(base="http://127.0.0.1:1024")
        refs = "".join(f"{sha}\trefs/heads/{name}\n" for name in ("main", "delete-branch"))

        def branch(name):
            return dict(name=name, commit=dict(id=sha, title=repo.MESSAGE))

        replies = [reply(200, branch("main")), reply(404, {}), reply(201, branch("create-branch")),
                   reply(200, branch("delete-branch"))]
        log = []
        with tempfile.TemporaryDirectory() as work, patch.object(repo, "project", return_value={"id": 2}), \
                patch.object(repo.local, "remote", return_value=refs), \
                patch.object(repo.local.git_ops, "_local"), patch.object(repo, "initial_commit", return_value=sha), \
                patch.object(repo.client, "resource_exchange", side_effect=replies) as call:
            self.assertIsNone(repo.branches(Path(work), origin, "fixture", log, change="tip"))
        self.assertEqual(call.call_count, 4)
        self.assertEqual(log[-1], dict(step="retrieve", ok=False, expected=200, status=200, changed=True))

    def test_source_pins_reject_drift(self):
        with patch.object(repo.rspec, "command", return_value=b"untrusted-payload"):
            with self.assertRaises(ValueError):
                repo.source_pins(Path("."), {})

    def test_plan_pins_both_sources(self):
        self.assertEqual(len(repo.SPECS), 2)
        self.assertSetEqual(set(repo.SPECS) - repo.rspec.pinned(), set())
        for key, (blob, line, _) in repo.SPECS.items():
            repo.ledger.hexadecimal(blob, 40)
            self.assertGreater(line, 0)
            self.assertIn("repository/", key)


if __name__ == "__main__":
    unittest.main()
