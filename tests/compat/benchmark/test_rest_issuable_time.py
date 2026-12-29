from unittest import TestCase
import ledger
import rest_issuable_time as times
import rest_tag_bindings as binding


def capture():
    data = dict(
        format_version=1,
        ce_sha=ledger.CE,
        driver_dirty=False,
        driver_sha="2" * 40,
        source_sha_declared="3" * 40,
        binary_sha256="4" * 64,
        postgres="17.12",
        commit="5" * 40,
        stage="finished",
        outcome="local_match",
        paired=False,
        blocked_legs=list(ledger.LEGS),
        behavioral_passes=0,
        unchanged=True,
        request_plan_sha256=times.digest(),
        routes=list(times.ROUTES),
        mode=times.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in times.requests(phase == "reloaded"):
            check = req["expected"] in (200, 201)
            rows.append(
                times.project(
                    req,
                    req["expected"],
                    True,
                    [],
                    True,
                    True if check else None,
                    True if check and req["action"] == times.STATS else None,
                )
            )
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, time_scope=True, **options)


IDS = dict(project=42, issues=1, merge_requests=1, issue_id=17, merge_request_id=18)


def select(kind, action, step, role="owner"):
    return next(
        r
        for r in times.requests(False)
        if (r["kind"], r["action"], r["step"], r["role"]) == (kind, action, step, role)
    )


def valid(r, row):
    return times.valid(r, ledger.encode(row))


class TimeTests(TestCase):
    def test_schedule(self):
        plan = list(times.requests(False))
        restart = list(times.requests(True))
        self.assertEqual((len(plan), len(restart), len(times.ROUTES)), (79, 11, 10))
        self.assertEqual(plan[-len(restart) :], restart)
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for r in restart:
            self.assertEqual(times.target(r, IDS)[0], "GET")
            self.assertIsNone(r["payload"])
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (45, 90))
        self.assertEqual({c["domain"] for c in cases}, {"W04", "W05"})

    def test_permissions_are_not_shared(self):
        for action in times.ACTIONS[1:]:
            self.assertEqual(select("issues", action, "deny", "guest")["expected"], 403)
            self.assertEqual(select("merge_requests", action, "deny", "reporter")["expected"], 403)
            roles = {
                r["role"]
                for r in times.requests(False)
                if r["kind"] == "issues" and r["action"] == action and r["expected"] < 400
            }
            self.assertEqual(roles, {"owner", "reporter"})
            for kind in times.KINDS:
                self.assertEqual(select(kind, action, "deny", "anonymous")["expected"], 401)
                self.assertEqual(select(kind, action, "deny", "outsider")["expected"], 404)

    def test_private_lookup(self):
        for kind in times.KINDS:
            req = select(kind, times.STATS, "deny", "anonymous")
            self.assertEqual(req["expected"], 404)
            self.assertEqual(valid(req, dict(message="404 Project Not Found")), (True, None))
            self.assertEqual(valid(req, dict(message="404 Not found")), (False, None))
            other = select(kind, times.STATS, "absent")
            self.assertEqual(times.target(other, IDS)[1], f"/api/v4/projects/42/{kind}/2/time_stats")
            self.assertEqual(valid(other, dict(message="404 Not found")), (True, None))

    def test_unit_boundaries(self):
        issues = select("issues", times.STATS, "encoded", "reporter")
        self.assertEqual(
            times.target(issues, IDS), ("GET", "/api/v4/projects/t02-times%2Fsample/issues/1/time_stats")
        )
        row = dict(
            time_estimate=178800,
            total_time_spent=7200,
            human_time_estimate="1w 1d 1h 40m",
            human_total_time_spent="2h",
        )
        self.assertEqual(valid(issues, row), (True, True))
        self.assertEqual(valid(issues, row | dict(human_time_estimate="49h 40m")), (False, True))
        self.assertEqual(valid(issues, row | dict(total_time_spent=3600)), (False, True))
        self.assertEqual(valid(issues, row | dict(human_time_estimate=None)), (False, False))

    def test_reset_and_zero(self):
        zero = dict(
            time_estimate=0, total_time_spent=0, human_time_estimate=None, human_total_time_spent=None
        )
        for kind in times.KINDS:
            r = select(kind, times.RESET, "retry")
            self.assertEqual(valid(r, zero), (True, True))
            for bad in (
                dict(total_time_spent=False),
                dict(time_estimate=0.0),
                dict(extra=1),
                dict(human_total_time_spent=""),
            ):
                self.assertEqual(valid(r, zero | bad), (False, False))
            self.assertEqual(valid(select(kind, times.ESTIMATE, "zero"), times.stats(0, 3600)), (True, True))

    def test_overdraw_leaves_totals_intact(self):
        for kind in times.KINDS:
            r = select(kind, times.SPEND, "overdraw")
            self.assertEqual(r["expected"], 400)
            self.assertEqual(valid(r, dict(message=times.UNDERFLOW)), (True, None))
            self.assertEqual(valid(r, dict(message={"base": times.UNDERFLOW["base"]})), (False, None))
            self.assertEqual(
                valid(select(kind, times.STATS, "unmodified", "reporter"), times.stats(7200, 7200)),
                (True, True),
            )
            r = select(kind, times.SPEND, "adjust")
            self.assertEqual((r["expected"], r["payload"]), (201, dict(duration="-1h")))
            self.assertEqual(valid(r, times.stats(7200, 3600)), (True, True))

    def test_invalid_or_missing_duration(self):
        for kind in times.KINDS:
            for action in (times.SPEND, times.ESTIMATE):
                req = select(kind, action, "missing-field")
                self.assertEqual(valid(req, dict(error="duration is missing")), (True, None))
                self.assertEqual(valid(req, dict(message="duration is missing")), (False, None))
            for key in ("format", "negative"):
                req = select(kind, times.ESTIMATE, key)
                self.assertEqual(valid(req, dict(message=times.INVALID)), (True, None))
                self.assertEqual(times.valid(req, b"{}{}"), (False, None))

    def test_same_iid_different_parent(self):
        req = select("merge_requests", times.STATS, "persisted")
        row = dict(
            project_id=42, id=18, iid=1, state="opened", time_stats=times.stats(12000, 5400), title="Example"
        )
        self.assertTrue(times.parent_valid(req, ledger.encode(row), IDS))
        for mutation in (
            dict(project_id=12),
            dict(id=17),
            dict(iid=True),
            dict(state="closed"),
            dict(time_stats=times.stats(178800, 7200)),
        ):
            self.assertFalse(times.parent_valid(req, ledger.encode(row | mutation), IDS))

    def test_denial_cannot_be_a_parent_read(self):
        req = select("issues", times.STATS, "absent")
        with self.assertRaises(ValueError):
            times.project(req, 404, True, [], True, None, True)
        req = select("issues", times.STATS, "persisted")
        for parent in (1, None):
            with self.assertRaises(ValueError):
                times.project(req, 200, True, [], True, True, parent)

    def test_one_alternate_endpoint_gap(self):
        data = capture()
        stats = select("merge_requests", times.STATS, "encoded", "reporter")
        index = list(times.requests(True)).index(stats)
        data["reloaded"][index] = times.project(stats, 200, True, [], True, True, False)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(
            binding.route_gaps(links),
            {
                stats["id"]: {
                    "reloaded": {"t02.time.merge_requests.time_stats.reporter": ["reloaded.encoded"]}
                }
            },
        )

    def test_cross_mode_and_truncated_replay(self):
        with self.assertRaises(ValueError):
            replay(capture(), audience_scope=True)
        for key in ("initial", "reloaded"):
            data = capture()
            data[key].pop()
            with self.assertRaises(ValueError):
                replay(data)
