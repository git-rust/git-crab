from unittest import TestCase

import ledger
import rest_deployment_windows as d
import rest_tag_bindings as binding

IDS = dict(project=13, maintainer=21)
STAMP = "2026-01-02T03:04:05.321Z"
SHA = "9" * 40


def select(resource, action, step, role="owner"):
    return next(
        x
        for x in d.requests(False)
        if (x["resource"], x["action"], x["step"], x["role"]) == (resource, action, step, role)
    )


def deployment():
    return dict(
        id=14,
        iid=2,
        created_at=STAMP,
        updated_at=STAMP,
        ref="main",
        sha=SHA,
        status="success",
        deployable=None,
        user=dict(
            id=21,
            name="Maintainer",
            username="labmaint",
            state="active",
            avatar_url=None,
            web_url="http://example.invalid/labmaint",
        ),
        environment=dict(
            id=51, name="staging", slug="staging", external_url=None, created_at=STAMP, updated_at=STAMP
        ),
    )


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
        request_plan_sha256=d.digest(),
        routes=list(d.ROUTES),
        mode=d.MODE,
    )
    for phase in ("initial", "reloaded"):
        data[phase] = [
            d.project(req, req["expected"], True, [], True, True if req["expected"] in (200, 201) else None)
            for req in d.requests(phase == "reloaded")
        ]
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, delivery_scope=True, **options)


class DeliveryTests(TestCase):
    def setUp(self):
        self.handles = {
            "head": SHA,
            (d.DEPLOY, "late"): dict(id=14, iid=2, created_at=STAMP),
            (d.FREEZE, "early"): dict(id=14, created_at=STAMP),
        }

    def test_inventory_and_readback(self):
        initial = list(d.requests(False))
        final = list(d.requests(True))
        self.assertEqual((len(initial), len(final), len(d.ROUTES)), (80, 40, 11))
        self.assertEqual(initial[-40:], final)
        self.assertEqual(len(initial), len({(r["id"], r["step"], r["role"]) for r in initial}))
        self.assertTrue(all(r["id"].startswith("GET ") and r.get("payload") is None for r in final))
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (52, 120))
        self.assertEqual({x["domain"] for x in cases}, {"W05", "W09"})
        self.assertEqual(d.DOMAINS[d.route(d.DEPLOY, "reviews")], "W05")

    def test_private_actor_matrix(self):
        for route in d.ROUTES:
            denied = {
                r["role"]: r["expected"]
                for r in d.requests(False)
                if r["id"] == route and r["step"] == "denied"
            }
            role = "guest" if route.startswith("GET ") else "reporter"
            self.assertEqual(denied, {"anonymous": 401, "outsider": 404, role: 403})

    def test_numeric_id_is_not_project_iid(self):
        req = select(d.DEPLOY, "show", "path-late")
        self.assertEqual(
            d.target(req, IDS, self.handles),
            ("GET", "/api/v4/projects/t02-delivery%2Fsample/deployments/14", None),
        )
        req = select(d.DEPLOY, "reviews", "unlinked", "reporter")
        self.assertEqual(
            d.target(req, IDS, self.handles)[1],
            "/api/v4/projects/13/deployments/14/merge_requests?page=1&per_page=1",
        )

    def test_exact_commit_and_retry(self):
        req = select(d.DEPLOY, "create", "retry-success")
        first = d.target(req, IDS, self.handles)
        self.assertEqual(first[2]["sha"], SHA)
        self.assertEqual(req["payload"]["sha"], "$head")
        original = dict(deployment(), id=17, iid=1)
        self.assertTrue(d.observe(req, original, self.handles))
        self.assertTrue(d.observe(req, original, self.handles))
        self.assertFalse(d.observe(req, deployment(), self.handles))
        self.assertEqual(
            d.target(select(d.DEPLOY, "create", "unknown-sha"), IDS, self.handles)[2]["sha"], "0" * 40
        )

    def test_environment_and_origin_identity(self):
        row = deployment()
        req = select(d.DEPLOY, "show", "late", "reporter")
        self.assertEqual(d.valid(req, ledger.encode(row), IDS, self.handles), (True, True))
        for change in (
            dict(sha="0" * 40),
            dict(user=None),
            dict(iid=True),
            dict(deployable={}),
            dict(environment=dict(row["environment"], id=52)),
            dict(status="running"),
            dict(user=dict(row["user"], id=1)),
            dict(created_at="2026-01-03T03:04:05Z"),
        ):
            with self.subTest(change=change):
                self.assertFalse(d.valid(req, ledger.encode(row | change), IDS, self.handles)[0])
        self.assertEqual(
            d.valid(req, ledger.encode(dict(row, user=dict(id=21))), IDS, self.handles), (False, False)
        )

    def test_filter_applied_before_pagination(self):
        row = deployment()
        first = select(d.DEPLOY, "list", "success-1", "reporter")
        self.assertEqual(
            d.target(first, IDS, self.handles)[1].split("?")[1], "status=success&page=1&per_page=1"
        )
        self.assertEqual(d.valid(first, ledger.encode([row]), IDS, self.handles), (True, True))
        empty = select(d.DEPLOY, "list", "success-2", "reporter")
        self.assertEqual(d.valid(empty, b"[]", IDS, self.handles), (True, True))
        self.assertFalse(d.valid(empty, ledger.encode([row]), IDS, self.handles)[0])
        self.assertFalse(d.valid(first, ledger.encode([row, row]), IDS, self.handles)[0])

    def test_freeze_fields_and_timezone(self):
        req = select(d.FREEZE, "show", "path-early")
        row = dict(d.FINAL, id=14, created_at=STAMP, updated_at=STAMP)
        self.assertEqual(d.valid(req, ledger.encode(row), IDS, self.handles), (True, True))
        for change, shape in (
            (dict(extra=None), False),
            (dict(cron_timezone="UTC"), True),
            (dict(id=True), False),
            (dict(updated_at=None), False),
        ):
            self.assertEqual(d.valid(req, ledger.encode(row | change), IDS, self.handles), (False, shape))

    def test_error_envelopes_and_empty_deletion(self):
        req = select(d.FREEZE, "create", "invalid")
        self.assertEqual(
            d.valid(req, b'{"message":{"freeze_end":["syntax is invalid"]}}', IDS, {}), (True, None)
        )
        self.assertEqual(d.valid(req, b'{"message":"syntax is invalid"}', IDS, {}), (False, None))
        req = select(d.DEPLOY, "remove", "old", "maintainer")
        self.assertEqual(d.valid(req, b"", IDS, {}), (True, None))
        self.assertEqual(d.valid(req, b"null", IDS, {}), (False, None))

    def test_failed_registration_cannot_substitute_an_existing_deployment(self):
        row = deployment()
        req = select(d.DEPLOY, "create", "canary", "maintainer")
        for mutation in (dict(id=16), dict(iid=5), dict(id=True, iid=4)):
            self.assertFalse(d.observe(req, row | mutation, self.handles))
        read = select(d.DEPLOY, "show", "canary", "reporter")
        self.assertTrue(d.target(read, IDS, self.handles)[1].endswith("/2147483647"))
        self.assertFalse(d.valid(read, ledger.encode(row), IDS, self.handles)[0])

    def test_exactly_one_role_gap(self):
        data = capture()
        req = select(d.FREEZE, "show", "early", "reporter")
        index = list(d.requests(True)).index(req)
        data["reloaded"][index] = d.project(req, 200, True, [], False, True)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        key = "t02.delivery.freeze_periods.show.reporter"
        self.assertEqual(binding.route_gaps(links), {req["id"]: {"reloaded": {key: ["reloaded.early"]}}})
        data["unchanged"] = True
        with self.assertRaises(ValueError):
            replay(data)

    def test_cannot_mask_status_or_schema_failure(self):
        data = capture()
        data["initial"][0]["schema_ok"] = False
        with self.assertRaises(ValueError):
            replay(data)
        with self.assertRaises(ValueError):
            d.project(select(d.DEPLOY, "show", "late", "reporter"), 404, True, [], True, True)

    def test_changed_schedule_and_missing_reads_fail(self):
        with self.assertRaises(ValueError):
            replay(capture(), time_scope=True)
        for key, val in (
            ("request_plan_sha256", "f" * 64),
            ("reloaded", []),
            ("routes", list(d.ROUTES)[:-1]),
        ):
            with self.assertRaises(ValueError):
                replay(capture() | {key: val})
