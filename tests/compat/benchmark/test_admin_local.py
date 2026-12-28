"""Offline negative controls for W11. All actors are synthetic."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import admin_local as admin


class InstanceStatistics(unittest.TestCase):
    def setUp(self):
        self.row = dict.fromkeys(admin.COUNT_FIELDS, "0")
        self.row.update(users="3", active_users="2", projects="1")

    def test_exact_counts(self):
        self.assertEqual(len(self.row), 11)
        actual = admin.statistics(self.row, users=3, projects=1, blocked=1)
        self.assertEqual(actual, self.row)

    def test_missing_extra_or_numerical_fields(self):
        missing = dict(self.row)
        missing.pop("forks")
        for sample in (missing, dict(self.row, extra="1"), dict(self.row, users=3)):
            with self.assertRaises(admin.Difference):
                admin.statistics(sample, users=3, projects=1, blocked=1)

    def test_stale_after_unblock(self):
        with self.assertRaises(admin.Difference):
            admin.statistics(self.row, users=3, projects=1)


class Settings(unittest.TestCase):
    def setUp(self):
        self.initial = {admin.LIMIT: 100000, "can_create_group": True, admin.THEME: 1}
        self.updated = {admin.LIMIT: 0, "can_create_group": False, admin.THEME: 1}
        self.fields = [admin.LIMIT, "can_create_group"]

    def test_repeat_writes_are_audited_once(self):
        pages = [self.initial, *([self.updated]*4), 400, self.updated]
        for events in ([], [self.fields, self.fields], [[admin.LIMIT]]):
            with patch.object(admin, "call", side_effect=pages), patch.object(
                    admin, "changes", return_value=events), self.assertRaisesRegex(admin.Difference, "settings_audit"):
                admin.policy(None, None)

    def test_rejected_write_cannot_change_independent_field(self):
        pages = [self.initial, *([self.updated]*4), 400, dict(self.updated, can_create_group=True)]
        with patch.object(admin, "call", side_effect=pages), self.assertRaisesRegex(
                admin.Difference, "invalid_write_committed"):
            admin.policy(None, None)

    def test_boolean_is_not_a_numerical_limit(self):
        rows = [{"id": 3}, {"id": 3, "is_admin": False, "projects_limit": False, "can_create_group": False}]
        with patch.object(admin, "call", side_effect=rows), self.assertRaisesRegex(admin.Difference, "account_defaults"):
            admin.account(None, None, None, 0, False)

    def test_theme_write_requires_storage(self):
        rows = [self.updated, 200, {**self.updated, admin.THEME: 2}]
        with patch.object(admin, "call", side_effect=rows), patch.object(
                admin, "changes", return_value=[self.fields]), patch.object(admin, "pg", return_value=b"1"), \
                self.assertRaisesRegex(admin.Difference, "theme_storage"):
            admin.issue_checks(None, None, {})

    def test_invalid_theme_is_inconclusive_after_rejected_positive(self):
        rows = [self.updated, 422, self.updated, 422, self.updated, 422, self.updated]
        with patch.object(admin, "call", side_effect=rows), patch.object(
                admin, "changes", return_value=[self.fields]), patch.object(admin, "pg", return_value=b"1"):
            result = admin.issue_checks(None, None, {})
        self.assertEqual(result["invalid_theme_control"], "blocked_by_valid_write")

    def test_unrelated_failure_is_not_an_existing_issue(self):
        with patch.object(admin, "call", side_effect=[self.updated, 503, self.updated]), self.assertRaisesRegex(
                admin.Difference, "creation_route_error"):
            admin.creation_policy(None, None)


class Evidence(unittest.TestCase):
    def test_only_catalogued_routes_with_unique_selectors(self):
        steps = []
        route = "POST /projects/:id/issues/:noteable_id/notes"
        origin = admin.Local("fixture", None, "restart", steps, {route})
        for _ in range(2):
            origin.observed("POST", "/projects/18/issues/3/notes", 201, {})
        origin.observed("GET", admin.WORKERS, 403, None)
        self.assertEqual([row["route"] for row in steps], [route, route, None])
        self.assertEqual(len({row["selector"] for row in steps}), 3)
        with self.assertRaises(ValueError):
            origin.observed("GET", "/other", 200, None)

    def test_missing_pin_is_rejected(self):
        with patch.object(admin.subprocess, "check_output", return_value="0"*40), self.assertRaises(ValueError):
            admin.references(Path("unused"))

    def test_private_postgres_path_and_disabled_tcp_required(self):
        with tempfile.TemporaryDirectory() as name:
            for path, listener in ((b"/foreign", b""), ((name+"/pg").encode(), b"127.0.0.1")):
                with patch.object(admin, "pg", side_effect=[b"170012", path, listener]), self.assertRaises(ValueError):
                    admin.verify_database(Path(name), {})

    def test_no_external_destination(self):
        origin = admin.Local("https://example.invalid", None, "initial", [], set())
        with patch.object(admin.http.client, "HTTPConnection") as network, self.assertRaises(ValueError):
            admin.call(origin, "", admin.SETTINGS)
        network.assert_not_called()

    def test_residuals_and_distinct_exit_codes(self):
        result = admin.plan()
        self.assertFalse(result["paired"])
        self.assertCountEqual(result["blocked_legs"], admin.ledger.LEGS)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["residual_coverage"], "open")
        self.assertEqual(admin.exit_code(result), 2)
        result["stage"] = "finished"
        self.assertEqual(admin.exit_code(result), 0)
        result["differences"] = [794, 838]
        self.assertEqual(admin.exit_code(result), 1)

    def test_repeat_catches_transient_success(self):
        result = {stage: dict(controls=dict(project_creation_field="integer",
                  theme_put=[dict(status=200, persisted=2) for _ in range(2)])) for stage in ("initial", "restart")}
        result["initial"].update(creation=dict(present_before=True, status=200, developer=True),
                                 group_default="developer")
        self.assertEqual(admin.differences(result), [])
        result["restart"]["controls"]["theme_put"][1]["persisted"] = 1
        self.assertEqual(admin.differences(result), [838])
        result["initial"]["group_default"] = "maintainer"
        self.assertEqual(admin.differences(result), [794, 838])


if __name__ == "__main__":
    unittest.main()
