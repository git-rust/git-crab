"""Offline diagnostic classifications. Never launch a server in the PR tests."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import direct_b
from snapshot import CheckpointError


class DirectBoot(unittest.TestCase):
    def setUp(self):
        no_ledger = dict(sqlx=dict(present=False, rows=0, success=0))
        self.control = dict(target="native", state="ready_empty_list", target_verified=True, before=no_ledger,
                            after=dict(sqlx=dict(present=True, rows=3, success=3)))
        self.attempts = [dict(target=name, target_verified=True, state="exited", exit=1,
                              before=deepcopy(no_ledger), after=deepcopy(no_ledger),
                              failure={"category": "fixture"}, listener=False,
                              catalog_changed=False, repository_changed=False, counts_changed=False)
                         for name in direct_b.COPIES]

    def verdict(self, unchanged=True):
        return direct_b.verdict(self.control, self.attempts, unchanged)

    def test_native_success_never_rescues_a_refusal(self):
        self.assertEqual(self.verdict(), ("refusal_unchanged", "not_observed", 1))
        for attempt in self.attempts:
            attempt["state"] = "ready_empty_list"
        self.assertEqual(self.verdict(), ("ready_ddl_only", "not_applicable", 0))

    def test_empty_ledger_regression_requires_both_reproductions(self):
        for index, attempt in enumerate(self.attempts):
            attempt["after"]["sqlx"]["present"] = True
            attempt["catalog_changed"] = True
            self.assertEqual(self.verdict(), ("refusal_with_changes",
                                              "inconclusive" if index == 0 else "reproduced", 1))

    def test_source_and_control_proofs_are_required(self):
        self.assertEqual(self.verdict(False)[2], 2)
        self.control["after"]["sqlx"]["success"] = 0
        self.assertEqual(self.verdict()[0], "invalid_native_control")

    def test_wrong_target_never_counts_as_an_observation(self):
        self.attempts[0]["target_verified"] = False
        self.assertEqual(self.verdict(), ("unverified_target", "inconclusive", 2))
        self.attempts[0]["target"] = "native"
        self.assertEqual(self.verdict()[2], 2)

    def test_block_inconsistent_or_partial_attempts(self):
        self.attempts[0]["failure"] = {"category": "unclassified"}
        self.assertEqual(self.verdict()[0], "inconsistent_failure")
        self.attempts[0]["state"] = "timeout"
        self.assertEqual(self.verdict()[0], "startup_inconclusive")
        self.attempts.pop()
        self.assertEqual(self.verdict()[2], 2)

    def test_storage_changes_detected_separately_from_ledger(self):
        for field in ("catalog_changed", "repository_changed", "counts_changed"):
            with self.subTest(field=field):
                self.attempts[0][field] = True
                self.assertEqual(self.verdict(), ("refusal_with_changes", "not_observed", 1))
                self.attempts[0][field] = False

    def test_first_diagnostic_is_redacted_and_classified(self):
        error = direct_b.failure(b'column "hidden_name" of relation "hidden_table" does not exist SQLSTATE 42703\n'
                                 b'Error: incompatible schema: projects.id is bigint, GitCrab requires UUID')
        self.assertEqual(error["category"], "missing_column")
        self.assertEqual(error["sqlstate"], "42703")
        self.assertNotIn("hidden", json.dumps(error))
        self.assertEqual(direct_b.failure(b'duplicate key value violates unique constraint "private"')["category"],
                         "constraint_violation")
        self.assertEqual(direct_b.failure(b"opaque error")["category"], "unclassified")
        guard = direct_b.failure(b"Error: incompatible schema: projects.id is bigint, GitCrab requires UUID")
        self.assertEqual((guard["relation"], guard["column"], guard["sqlstate"]), ("projects", "id", None))

    def test_readiness_checks_database_storage_and_actual_empty_project_read(self):
        healthy = 200, dict(database=True, storage=True)
        for response, listed, expected in ((healthy, (200, []), True), (healthy, (200, [{}]), False),
                                           (healthy, (403, []), False),
                                           ((200, dict(database=1, storage=True)), (200, []), False),
                                           ((200, dict(database=True, storage=False)), (200, []), False)):
            with self.subTest(response=response, listed=listed), patch.object(
                    direct_b, "read_json", side_effect=[response, listed]):
                self.assertIs(direct_b.ready(1234), expected)

    def test_missing_repository_and_bad_binary_do_not_start_receivers(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
                direct_b.subprocess, "Popen", side_effect=AssertionError):
            home = Path(directory)
            binary = home/"test"
            binary.write_bytes(b"fixture")
            with self.assertRaisesRegex(CheckpointError, "binary mismatch"):
                direct_b.run(SimpleNamespace(binary=binary, binary_sha256="changed"))
            with self.assertRaisesRegex(CheckpointError, "receiver"):
                direct_b.boot(binary, dict(PGDATABASE="ce_copy_one"), home, home/"missing")


if __name__ == "__main__":
    unittest.main()
