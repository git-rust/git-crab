"""Offline v4 projection checks with synthetic values only."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import contracts
import git_ops
from test_workload import Fixture
import workload


class TestContracts(unittest.TestCase):
    def test_seed_and_replay_coverage(self):
        names = {"git.ssh.register", "git.ssh.revoke"}
        expected = json.loads(Path(__file__).with_name("cases.json").read_text())
        with tempfile.TemporaryDirectory() as root, patch.object(workload, "exercise", return_value=True):
            for phase in ("seed", "replay"):
                fixture = Fixture()
                workload.run(fixture, Path(root), phase)
                git_ops._api(fixture, workload.FULL_PATH, "main-id", "topic-id")
                names.update(fixture.calls)
                project_cases = {k for k in fixture.checks.keys() | fixture.calls.keys() if k.startswith("projects.")}
                self.assertEqual(project_cases, {k for k in expected[phase] if k.startswith("projects.")})
        self.assertEqual(names, contracts.RESPONSES.keys() | contracts.NO_CONTENT | contracts.DENIALS)
        for case in contracts.RESPONSES:
            with self.subTest(case=case):
                self.assertTrue(contracts.validate(case, 200, None))
        self.assertTrue(contracts.validate("unknown", 200, {}))

    def test_explicit_null_and_missing_are_distinct(self):
        token = {
            "id": 8, "user_id": 1, "name": "temporary", "active": True, "revoked": False,
            "created_at": "2025-01-01", "expires_at": None, "last_used_at": None,
            "scopes": ["api"], "extra": {"allowed": True},
        }
        self.assertEqual(contracts.validate("auth.owner.self", 200, token), [])
        del token["last_used_at"]
        token["id"] = True
        token["active"] = 1
        token["scopes"].append(42)
        self.assertCountEqual(contracts.validate("auth.owner.self", 200, token), [
            "$.id expected integer", "$.active expected boolean", "$.last_used_at missing",
            "$.scopes[1] expected string",
        ])

    def test_nested_arrays_and_actors(self):
        note = {
            "id": 1, "project_id": 4, "system": False, "created_at": "2025-01-01",
            "body": "sample", "noteable_id": 17, "noteable_iid": 7, "noteable_type": "Issue",
            "author": {"id": 1, "name": "owner", "username": "owner", "state": "active", "web_url": "/"},
        }
        self.assertEqual(contracts.validate("issues.note.add", 201, note), [])
        invalid = note | {"author": note["author"] | {"username": None}}
        self.assertEqual(contracts.validate("mr.note.list", 200, [note, invalid]),
                         ["$[1].author.username expected string"])
        self.assertEqual(contracts.validate("issues.page.4", 200, []), [])
        self.assertEqual(contracts.validate("issues.page.1", 200, {}), ["$ expected array"])

        reader = {"id": 2, "username": "reader", "name": "Reader", "state": "active",
                  "web_url": "/reader", "access_level": 20, "expires_at": None}
        creator = note["author"] | {"public_email": None, "avatar_url": None, "locked": False}
        self.assertEqual(contracts.validate("projects.grant", 201, reader), ["$.created_by missing"])
        self.assertEqual(contracts.validate("projects.grant", 201, reader | {"created_by": creator}), [])
        invalid = reader | {"created_by": creator | {"id": True}}
        self.assertEqual(contracts.validate("projects.grant", 201, invalid), ["$.created_by.id expected integer"])

    def test_empty_delete_and_error_envelopes(self):
        self.assertEqual(contracts.validate("auth.revoke", 204, None), [])
        self.assertTrue(contracts.validate("git.ssh.revoke", 204, {}))
        self.assertTrue(contracts.validate("projects.denied", 200, {}))
        for value in ({"message": "Denied"}, {"error": "Invalid"}, {"message": {"title": ["Missing"]}}):
            self.assertEqual(contracts.validate("issues.invalid", 400, value), [])
        for value in (None, {}, {"message": 0}, {"error": []}, {"message": {"title": [None]}}):
            self.assertTrue(contracts.validate("auth.invalid", 401, value))
        self.assertTrue(contracts.validate("projects.read", 0, None))

    def test_full_project_ci_policy_requires_boolean_jobs_enabled(self):
        project = {
            "id": 6, "name": "sample", "path": "sample", "path_with_namespace": "lab/sample",
            "visibility": "private", "description": None, "default_branch": None, "web_url": "/",
            "namespace": {"id": 5, "path": "lab", "full_path": "lab", "kind": "group"},
            "builds_access_level": "disabled",
        }
        for case in ("projects.create", "projects.read", "projects.allowed", "projects.repeat"):
            status = 201 if case == "projects.create" else 200
            with self.subTest(case=case):
                self.assertEqual(contracts.validate(case, status, project), ["$.jobs_enabled missing"])
                self.assertEqual(contracts.validate(case, status, project | {"jobs_enabled": False}), [])
                self.assertEqual(contracts.validate(case, status, project | {"jobs_enabled": 0}),
                                 ["$.jobs_enabled expected boolean"])

    def test_diagnostics_never_include_input_keys_or_values(self):
        private = "private-synthetic-value"
        for case, status, value in (
            ("git.api.topic", 200, {"commit": {"id": [private]}, private: 17}),
            ("projects.read", 404, {"message": {private: False}}),
            (private, 200, {private: private}),
        ):
            errors = contracts.validate(case, status, value)
            self.assertTrue(errors)
            self.assertNotIn(private, str(errors))
        self.assertEqual(len(contracts.validate("mr.note.list", 200, [None] * 100)), 16)


if __name__ == "__main__":
    unittest.main()
