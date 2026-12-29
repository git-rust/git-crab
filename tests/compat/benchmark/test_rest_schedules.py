"""Offline controls for the T02 inactive schedule and restart contract."""
import unittest

import ledger
import rest_schedules as schedules
import rest_tag_bindings as binding

IDS = dict(project=2, group=1, owner=3)
HANDLES = {"keep": 7, "discard": 8}


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=schedules.digest(),
                routes=list(schedules.ROUTES), mode=schedules.MODE)
    for phase in ("initial", "reloaded"):
        data[phase] = [schedules.project(req, req["expected"], True, [], True,
                                      True if req["expected"] in (200, 201, 202) else None)
                       for req in schedules.requests(phase == "reloaded")]
    return data


def replay(data, **extra):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, schedule_scope=True, **extra)


class Schedules(unittest.TestCase):
    def setUp(self):
        stamp = "2026-12-01T00:00:00.000Z"
        self.row = dict(schedules.CONFIG, id=7, description="changed", variables=[schedules.FINAL], inputs=[],
                        next_run_at=stamp, created_at=stamp, updated_at=stamp, last_pipeline=None,
                        owner=dict(id=3, username="swap-lab", name="test", state="active",
                                   avatar_url="https://example.org/avatar", web_url="https://example.org/user"))
        self.show = schedules.item("show", "current")

    def check(self, req, data):
        return schedules.valid(req, ledger.encode(data), IDS, HANDLES)

    def test_owner_reads_the_updated_variable_only(self):
        self.assertEqual(self.check(self.show, self.row), (True, True))
        for values in ([], [schedules.VALUE], [schedules.FINAL, schedules.TEMP]):
            self.assertEqual(self.check(self.show, self.row | dict(variables=values)), (False, True))

    def test_reporter_must_not_receive_inputs_or_variables(self):
        reporter = dict(self.show, role="reporter")
        plain = {k: v for k, v in self.row.items() if k not in ("variables", "inputs")}
        self.assertEqual(self.check(reporter, plain), (True, True))
        for extra in (dict(variables=[]), dict(variables=[schedules.FINAL]), dict(inputs=[]), dict(inputs=None)):
            with self.subTest(extra=extra):
                self.assertFalse(self.check(reporter, plain | extra)[0])

    def test_inactive_owner_identity_and_next_run_are_checked(self):
        for change in (dict(id=True), dict(id=8), dict(active=0), dict(active=True), dict(ref="main"),
                       dict(owner=self.row["owner"] | dict(id=2)), dict(cron="* * * * *"),
                       dict(next_run_at="tomorrow"), dict(last_pipeline={})):
            with self.subTest(change=change):
                self.assertFalse(self.check(self.show, self.row | change)[0])

    def test_schema_and_values_are_independent(self):
        self.row["owner"]["avatar_url"] = None
        self.assertEqual(self.check(self.show, self.row), (True, False))
        req = schedules.item("variable", "current", variable=schedules.FINAL)
        self.assertEqual(self.check(req, dict(schedules.FINAL, raw=1)), (True, False))
        self.assertEqual(self.check(req, schedules.VALUE), (False, True))

    def test_error_field_and_empty_delete(self):
        missing = next(r for r in schedules.writes() if r["step"] == "missing-value")
        self.assertEqual(self.check(missing, dict(error="value is missing")), (True, None))
        self.assertEqual(self.check(missing, dict(error="key is missing")), (False, None))
        removed = schedules.item("remove", "removed", 204)
        self.assertEqual(schedules.valid(removed, b"", IDS, HANDLES), (True, None))
        self.assertEqual(self.check(removed, {}), (False, None))

    def test_encoded_project_and_deleted_variable(self):
        req = next(r for r in schedules.requests(True) if r["action"] == "variable" and r["step"] == "removed")
        self.assertEqual(schedules.target(dict(req, encoded=True), IDS, HANDLES),
                         ("GET", "/api/v4/projects/t02-schedules%2Fsample/pipeline_schedules/7/variables/T02_OLD"))

    def test_active_filter_and_inactive_terminal_page(self):
        pages = [r for r in schedules.requests(True) if r["role"] == "owner" and "page" in r and r["action"] == "list"]
        self.assertEqual([r["step"] for r in pages], ["active-1", "inactive-1", "inactive-2"])
        row = {k: v for k, v in self.row.items() if k not in ("last_pipeline", "variables")}
        self.assertEqual([self.check(r, [row])[0] for r in pages], [False, True, False])
        self.assertEqual([self.check(r, [])[0] for r in pages], [True, False, True])
        self.assertTrue(schedules.target(pages[-1], IDS, HANDLES)[1].endswith("?scope=inactive&page=2&per_page=1"))

    def test_only_negative_play_cases_and_no_active_schedule(self):
        for r in schedules.requests(False):
            if r["action"] == "play":
                self.assertGreaterEqual(r["expected"], 400)
                if r["role"] == "owner":
                    self.assertEqual(r["ref"], "discard")
            if r["action"] == "create":
                self.assertIs(r["payload"]["active"], False)

    def test_all_routes_roles_and_restart_are_bound(self):
        data = capture()
        cases, links = replay(data)
        self.assertEqual(len(schedules.ROUTES), 12)
        self.assertEqual(len(cases), 48)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 84 * len(ledger.LEGS))
        self.assertTrue(all(r["id"].startswith("GET ") for r in data["reloaded"]))
        self.assertEqual({r["route"] for r in links}, set(schedules.ROUTES))
        for route, slug in schedules.ROUTES.items():
            roles = {c["role"] for c in cases if c["case_id"].startswith("t02."+slug+".")}
            self.assertEqual(roles, {"owner", "anonymous", "reporter", "outsider"})
        self.assertTrue(all(c["domain"] == "W07" for c in cases))

    def test_one_failed_role_remains_in_the_route_summary(self):
        data = capture()
        row = next(r for r in data["reloaded"] if r["role"] == "reporter" and r["id"] == schedules.ACTIONS["show"])
        row.update(body_ok=False, differences=["body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {row["id"]: {
            "reloaded": {"t02.schedule.show.reporter": ["reloaded.current"]}}})

    def test_reject_mixed_plan_stale_receipt_and_dropped_probe(self):
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, board_scope=True)
        for field, value in (("request_plan_sha256", "1"*64), ("routes", data["routes"][:-1]),
                             ("initial", data["initial"][1:]), ("reloaded", data["reloaded"][:-1])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replay(data | {field: value})

    def test_reject_relabelled_anonymous_write_and_missing_schema(self):
        for field, value in (("role", "owner"), ("step", "other"), ("schema_ok", True)):
            data = capture()
            row = next(r for r in data["initial"] if r["role"] == "anonymous")
            row[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                replay(data)

    def test_reject_reused_schedule_id(self):
        from unittest.mock import patch
        with patch.object(schedules, "exchange", return_value=(201, {}, ledger.encode(self.row))), \
                self.assertRaisesRegex(ValueError, "schedule identity"):
            schedules.read(type("Origin", (), {"base": "http://127.0.0.1:3100"})(), {"owner": "unit"}, None, None,
                           ids=IDS, handles={})
