"""Offline negative controls for W07. No daemon or credentials required."""

from copy import deepcopy
import unittest

import inventory
import ledger
import pipelines
import pipelines_contract as c
import pipelines_local as local


def response(payload, status=200):
    return dict(
        status=status, headers={"content-type": "application/json"}, transport=True, body=payload
    )


def fake(rec):
    return pipelines.Journey(lambda *_: deepcopy(rec), {"owner": 3}, 41, "a" * 40)


class TestContracts(unittest.TestCase):
    def test_registered_routes(self):
        base, _ = inventory.catalogs({})
        self.assertLessEqual(set(c.ROUTES.values()), set(base["rest"]))
        self.assertEqual(len(c.ROUTES), len(set(c.ROUTES.values())))

    def test_trigger_only_body(self):
        self.assertEqual(c.target("fire", 41), "/api/v4/projects/41/trigger/pipeline")
        for keys in ((True,), (-2,), ("main",), (2, 3)):
            with self.assertRaises(ValueError):
                c.target("fire", *keys)

    def test_not_truthiness(self):
        self.assertFalse(c.matches({"valid": 1}, {"valid": True}))
        self.assertFalse(c.matches({}, {"runner": None}))

    def test_graph(self):
        rows = [
            dict(
                name=name,
                stage=stage,
                script=[":"],
                allow_failure=False,
                when="on_success",
                needs=needs,
            )
            for name, stage, needs in (
                ("check", "verify", None),
                ("package", "package", [dict(name="check", artifacts=True, optional=False)]),
            )
        ]
        self.assertTrue(c.lint_graph(rows, False))
        for bad in (
            rows[:1],
            rows * 2,
            [rows[0], rows[0]],
            [rows[0], dict(rows[1], needs=[])],
            [rows[0], dict(rows[1], script=":")],
        ):
            self.assertFalse(c.lint_graph(bad, False))
        for row in rows:
            del row["needs"]
        self.assertTrue(c.lint_graph(rows, True))
        self.assertFalse(c.lint_graph(rows, False))

    def test_jobs_need_unclaimed_distinct_ids(self):
        rows = [
            dict(
                id=i,
                name=n,
                stage=s,
                ref="main",
                status=t,
                allow_failure=False,
                runner=None,
                pipeline={"id": 7},
            )
            for i, n, s, t in (
                (13, "package", "package", "created"),
                (12, "check", "verify", "pending"),
            )
        ]
        self.assertTrue(c.jobs(rows, 7, False))
        for change in (
            dict(id=13),
            dict(status="running"),
            dict(runner={}),
            dict(pipeline=dict(id=4)),
        ):
            self.assertFalse(c.jobs([rows[0], dict(rows[1], **change)], 7, False))
        self.assertFalse(c.jobs(rows, 7, True))
        self.assertTrue(c.jobs([dict(v, status="canceled") for v in rows], 7, True))

    def test_trigger_time_is_by_id(self):
        a, b = c.stamp("2026-01-03T00:00:00Z"), c.stamp("2026-01-01T00:00:00Z")
        self.assertEqual(c.latest({10: a, 11: b}), b)
        self.assertIsNone(c.latest({}))
        self.assertIsNone(c.stamp("2026-01-01T00:00:00"))
        self.assertIsNone(c.stamp(True))

    def test_trigger_null_and_precision(self):
        expected = c.stamp("2026-01-03T00:00:00.012346Z")
        self.assertTrue(c.agrees(dict(last_used="2026-01-03T01:00:00.012+01:00"), expected))
        self.assertFalse(c.agrees(dict(last_used="2026-01-03T01:00:00.013+01:00"), expected))
        self.assertTrue(c.agrees(dict(last_used=None), None))
        for row in (
            {},
            dict(last_used="invalid"),
            dict(last_used=False),
            dict(last_used="2026-01-01T00:00:00Z"),
        ):
            self.assertFalse(c.agrees(row, None))

    def test_missing_dependency_is_blocked(self):
        j = fake(response({}))
        j.request("detail", "detail", None)
        self.assertEqual(local.summarize(j.rows), {"blocked": 1})
        with self.assertRaises(ValueError):
            j.request("detail", "detail", 5)

    def test_no_raw_failure_in_records(self):
        for rec in (response({"debug": "PRIVATE"}, 500), response({"error": "PRIVATE"}, 400)):
            j = fake(rec)
            j.request("invalid", "stored", status=400, error="mutually exclusive")
            self.assertEqual(local.summarize(j.rows), {"difference": 1})
            self.assertNotIn(b"PRIVATE", ledger.encode(j.rows))

    def test_restart_drift_and_missing_step(self):
        before = dict(selector="initial.verify.thing", differences=[], status=200)
        after = dict(before, selector="restart.verify.thing")
        self.assertEqual(local.drift([before, after]), [])
        self.assertEqual(local.drift([before, dict(after, status=403)]), ["thing"])
        with self.assertRaises(ValueError):
            local.drift([before])

    def test_wrong_trigger_does_not_authorize_delete(self):
        j = fake(response(dict(id=9, owner=dict(id=1), token="PRIVATE", last_used=None), 201))
        self.assertIsNone(j.new_trigger("T"))
        self.assertNotIn(b"PRIVATE", ledger.encode(j.rows))
        self.assertEqual(local.summarize(j.rows), {"difference": 1})

    def test_unexpected_or_duplicate_pipeline(self):
        for rows in ([{"id": 2}, {"id": 1}], [{"id": 2}], [{"id": True}]):
            j = fake(response(rows))
            j.pipes["push"] = (1, 1, None)
            j.pipeline_set("after.lint", ("push",))
            self.assertEqual(local.summarize(j.rows), {"difference": 1})

    def test_stale_list_cannot_pass_on_valid_detail(self):
        j = fake(response([]))
        stale = "2026-01-03T00:00:00Z"
        answers = iter(
            [
                dict(id=11, last_used=None),
                dict(id=12, last_used=stale),
                [dict(id=11, last_used=stale), dict(id=12, last_used=stale)],
            ]
        )
        j.http = lambda *_: response(next(answers))
        j.triggers = dict(T=11, U=12)
        j.history = dict(T={}, U={3: c.stamp(stale)})
        j.observe("removed.A")
        self.assertEqual(local.summarize(j.rows), {"observed": 2, "difference": 1})
        self.assertEqual(j.rows[-1]["related"], 845)

    def test_no_cascade_after_blocked_trigger(self):
        j = fake(response(dict(error="not available"), 403))
        j.history_seed()
        self.assertEqual([row["selector"] for row in j.rows], ["trigger.T", "trigger.U"])
        self.assertFalse(j.removed)

    def test_bad_pipeline_bindings(self):
        row = dict(
            id=11, iid=2, project_id=41, sha="a" * 40, status="pending", source="api", ref="main"
        )
        self.assertTrue(c.pipeline(row, 41, "a" * 40, "api", "pending", 11))
        for wrong in (
            dict(id=10),
            dict(iid=False),
            dict(project_id=1),
            dict(sha="b" * 40),
            dict(source="trigger"),
        ):
            self.assertFalse(c.pipeline(dict(row, **wrong), 41, "a" * 40, "api", "pending", 11))


if __name__ == "__main__":
    unittest.main()
