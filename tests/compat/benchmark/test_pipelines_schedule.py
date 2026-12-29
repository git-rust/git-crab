"""W07 calendar, identity and disabled-history controls on a synthetic HTTP transcript."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest

import ledger
import pipelines_local as lab
import pipelines_schedule as schedules
from test_pipelines import response

NOW = datetime(2026, 1, 5, tzinfo=timezone.utc)
IDS = dict(owner=15, maintainer=27, reporter=48)
NAMES = dict(owner="fixture-one", maintainer="fixture-two", reporter="reader")
PICKUPS = {
    ("57 23 31 12 *", "UTC"): "2027-01-01T00:03:00Z",
    ("57 23 31 12 *", "Asia/Kathmandu"): "2026-12-31T18:13:00Z",
    ("57 23 29 2 *", "America/New_York"): "2028-03-01T05:03:00Z",
    ("57 23 1 7 *", "America/New_York"): "2026-07-02T04:03:00Z",
}


class Calendar(unittest.TestCase):
    def test_calendar_boundaries(self):
        for config in (schedules.YEAR, schedules.OFFSET, schedules.LEAP, schedules.SUMMER):
            with self.subTest(calendar=config):
                expected = PICKUPS[config["cron"], config["cron_timezone"]]
                self.assertEqual(schedules.pickup(NOW, config), datetime.fromisoformat(expected))

    def test_next_occurrence_excludes_the_current_instant(self):
        start = datetime.fromisoformat("2026-12-31T23:57:00+00:00")
        self.assertEqual(schedules.pickup(start, schedules.YEAR), datetime.fromisoformat("2028-01-01T00:03:00Z"))

    def test_century_is_not_automatically_a_leap_year(self):
        start = datetime.fromisoformat("2096-03-02T12:00:00+09:00")
        self.assertEqual(schedules.pickup(start, schedules.LEAP), datetime.fromisoformat("2104-03-01T05:03:00Z"))

    def test_rejects_unknown_calendar_or_naive_clock(self):
        with self.assertRaises(ValueError):
            schedules.pickup(NOW, dict(schedules.YEAR, cron="* * * * *"))
        with self.assertRaises(ValueError):
            schedules.pickup(NOW.replace(tzinfo=None), schedules.YEAR)


class Transfer(unittest.TestCase):
    def setUp(self):
        self.owner = "owner"
        self.data = dict(id=78523, last_pipeline=None, created_at=NOW.isoformat(), updated_at=NOW.isoformat())
        self.runbook = schedules.Schedule(self.send, IDS, 42, NAMES, clock=lambda: NOW)
        self.calls = []
        self.alter = {}

    def send(self, role, method, path, body):
        name = self.runbook.row["selector"]
        self.calls.append(name)
        self.assertTrue(path.startswith("/api/v4/projects/42/pipeline_schedules"))
        if method == "POST" and path.endswith("/take_ownership"):
            if role == "reporter":
                return response(dict(message="denied"), 403)
            self.owner = role
        elif method == "PUT" and role != self.owner:
            return response(dict(message="denied"), 403)
        if body:
            self.data.update(body)
        self.data["owner"] = dict(id=IDS[self.owner], username=NAMES[self.owner], state="active")
        data = deepcopy(self.data)
        data["next_run_at"] = PICKUPS[data["cron"], data["cron_timezone"]]
        if path.endswith("/pipelines") or path.endswith("?scope=active"):
            data = []
        elif path.endswith("?scope=inactive"):
            data = [data]
        if name in self.alter:
            self.alter[name](data)
        return response(data, 201 if method == "POST" else 200)

    def series(self):
        self.runbook.seed()
        self.runbook.verify("initial.verify")
        self.runbook.verify("restart.verify")
        self.runbook.resume()
        return self.runbook.rows

    def test_transfer_readback_restart_and_return(self):
        rows = self.series()
        self.assertEqual(lab.summarize(rows), {"observed": 30})
        self.assertEqual(len(set(self.calls)), 30)
        self.assertEqual(lab.drift(rows), [])
        self.assertEqual(self.owner, "owner")
        self.assertIn("restart.previous-owner", self.calls)
        for value in (b"fixture-one", b"fixture-two", b"78523", b"2026-", b"2027-", b"2028-"):
            self.assertNotIn(value, ledger.encode(rows))

    def test_wrong_owner_after_transfer_blocks_following_edits(self):
        self.alter["take.maintainer"] = lambda row: row["owner"].update(id=IDS["owner"])
        rows = self.series()
        self.assertEqual(self.calls[-1], "take.maintainer")
        self.assertEqual(rows[3]["differences"], ["owner"])
        self.assertEqual(lab.summarize(rows)["blocked"], 26)

    def test_stale_timezone_response_cannot_survive(self):
        self.alter["edit.offset"] = lambda row: row.update(next_run_at="2027-01-01T00:03:00Z")
        rows = self.series()
        self.assertEqual(self.calls[-1], "edit.offset")
        self.assertIn("worker_time", rows[6]["differences"])

    def test_shift_after_restart_stops_followup_mutations(self):
        self.alter["restart.verify.maintainer.detail"] = lambda row: row.update(next_run_at="2026-12-31T18:23:00Z")
        rows = self.series()
        self.assertIn("maintainer.detail", lab.drift(rows))
        self.assertNotIn("restart.leap", self.calls)

    def test_negative_write_requires_an_unchanged_readback(self):
        self.alter["edit.unchanged"] = lambda row: row.update(description="denied")
        self.series()
        self.assertEqual(self.calls[-1], "edit.unchanged")

    def test_creation_time_must_survive_transfer(self):
        self.alter["take.maintainer"] = lambda row: row.update(created_at=(NOW+timedelta(days=1)).isoformat())
        self.assertIn("creation_time", self.series()[3]["differences"])

    def test_retyped_active_flag_is_not_inactive(self):
        self.alter["create.utc"] = lambda row: row.update(active=0)
        self.assertIn("schedule", self.series()[0]["differences"])
        self.assertEqual(self.calls, ["create.utc"])

    def test_missing_last_pipeline_is_not_a_null_link(self):
        self.alter["create.utc"] = lambda row: row.pop("last_pipeline")
        self.assertIn("last_pipeline", self.series()[0]["differences"])

    def test_disabled_schedule_cannot_have_pipeline_history(self):
        self.alter["restart.verify.reporter.history"] = lambda rows: rows.append(dict(id=9))
        rows = self.series()
        self.assertIn("reporter.history", lab.drift(rows))
        self.assertNotIn("restart.leap", self.calls)

    def test_database_checks_detect_a_forged_api_view(self):
        self.series()
        actual = dict(self.data, owner=NAMES[self.owner], next_run_at=PICKUPS["57 23 1 7 *", "America/New_York"])
        witness = dict(schedules=[actual], jobs=0, pipelines=0, plays=0)
        self.assertTrue(self.runbook.storage_matches(witness))
        for field in ("jobs", "pipelines", "plays"):
            self.assertFalse(self.runbook.storage_matches(dict(witness, **{field: 1})))
            self.assertFalse(self.runbook.storage_matches(dict(witness, **{field: False})))
        for change in (dict(owner=NAMES["maintainer"]), dict(active=True), dict(id=True),
                       dict(next_run_at="2026-07-02T05:03:00Z"), dict(updated_at=None)):
            self.assertFalse(self.runbook.storage_matches(dict(witness, schedules=[dict(actual, **change)])))


if __name__ == "__main__":
    unittest.main()
