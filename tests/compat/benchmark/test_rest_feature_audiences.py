from unittest import TestCase
import ledger
import rest_feature_audiences as flags
import rest_tag_bindings as binding

IDS = dict(project=42, group=9)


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
        request_plan_sha256=flags.digest(),
        routes=list(flags.ROUTES),
        mode=flags.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in flags.requests(phase == "reloaded"):
            check = req["expected"] in (200, 201)
            rows.append(flags.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, audience_scope=True, **options)


HANDLES = dict(control=dict(id=14, iid=1), alpha=dict(id=17, iid=2), strategy=91, scope=92)
DATES = dict(created_at="2026-03-01T10:00:00Z", updated_at="2026-03-01T10:01:00Z")


def select(action, step, role="owner"):
    return next(
        r for r in flags.requests(False) if (r["action"], r["step"], r["role"]) == (action, step, role)
    )


def valid(req, data, handles=None):
    return flags.valid(req, ledger.encode(data), 42, HANDLES if handles is None else handles, save=True)


def flag():
    return dict(
        name="rollout",
        active=False,
        description="rollout",
        version="new_version_flag",
        scopes=[],
        strategies=[
            dict(
                id=91,
                name="gitlabUserList",
                parameters={},
                scopes=[dict(id=92, environment_scope="production")],
                user_list=dict(id=17, iid=2, name="Team Red", user_xids="two,three"),
            )
        ],
        **DATES,
    )


def audience():
    path = "/t02-rollout/sample/-/feature_flags_user_lists/2"
    return dict(
        id=17,
        iid=2,
        name="Team Red",
        user_xids="one,two",
        project_id=42,
        path=path,
        edit_path=path + "/edit",
        **DATES,
    )


class AudienceTests(TestCase):
    def test_schedule(self):
        plan = list(flags.requests(False))
        restart = list(flags.requests(True))
        self.assertEqual((len(plan), len(restart), len(flags.ROUTES)), (87, 32, 17))
        self.assertEqual(plan[-len(restart) :], restart)
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for r in restart:
            method, _, payload = flags.target(r, IDS, HANDLES)
            self.assertEqual((method, payload), ("GET", None))
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (60, 119))
        self.assertEqual({c["domain"] for c in cases}, {"W10"})

    def test_iid_and_global_id(self):
        row = audience()
        add = select("add", "alpha", "maintainer")
        handles = {}
        self.assertEqual(valid(add, row, handles), (True, True))
        self.assertEqual(handles, {"alpha": dict(id=17, iid=2)})
        self.assertEqual(
            flags.target(select("audience", "lookup"), IDS, handles),
            ("GET", "/api/v4/projects/t02-rollout%2Fsample/feature_flags_user_lists/2", None),
        )
        create = select("create", "targeted", "maintainer")
        self.assertEqual(flags.target(create, IDS, handles)[2]["strategies"][0]["user_list_id"], 17)
        self.assertEqual(create["payload"]["strategies"][0]["user_list_id"], "$list")

    def test_invalid_or_reused_ids(self):
        for mutation in (
            dict(id=True),
            dict(id=2),
            dict(id=14),
            dict(iid=1),
            dict(iid=0),
            dict(name="Team Blue"),
            dict(project_id=99),
        ):
            handles = dict(control=HANDLES["control"])
            self.assertEqual(
                valid(select("add", "alpha", "maintainer"), audience() | mutation, handles), (False, False)
            )
            self.assertNotIn("alpha", handles)
            with self.assertRaises(ValueError):
                flags.target(select("audience", "lookup"), IDS, handles)

    def test_strategy_identity(self):
        handles = dict(alpha=HANDLES["alpha"])
        value = flag()
        value["active"] = True
        value["strategies"][0]["user_list"]["user_xids"] = "one,two"
        create = select("create", "targeted", "maintainer")
        self.assertEqual(valid(create, value, handles), (True, True))
        self.assertEqual((handles["strategy"], handles["scope"]), (91, 92))
        for bad in (dict(id=True), dict(scopes=[]), dict(scopes=[{"id": None}])):
            altered = dict(alpha=HANDLES["alpha"])
            self.assertEqual(
                valid(create, dict(value, strategies=[value["strategies"][0] | bad]), altered), (False, False)
            )
            self.assertNotIn("strategy", altered)

    def test_reloaded_target_keeps_nested_members_and_scope(self):
        show = select("show", "retained")
        self.assertEqual(valid(show, flag()), (True, True))
        for field, key, value in (
            ("user_list", "user_xids", "one,two"),
            ("user_list", "id", 2),
            ("scopes", "environment_scope", "*"),
            ("scopes", "id", 99),
        ):
            item = flag()
            obj = item["strategies"][0][field]
            if isinstance(obj, list):
                obj = obj[0]
            obj[key] = value
            self.assertEqual(valid(show, item), (False, True))

    def test_exact_shape_and_timestamp(self):
        show = select("show", "retained")
        for mutation in (
            dict(active=0),
            dict(created_at="2025-02-29T10:00:00Z"),
            dict(extra=True),
            dict(strategies=[]),
        ):
            self.assertEqual(valid(show, flag() | mutation), (False, False))
        self.assertEqual(valid(show, flag() | dict(active=True)), (False, True))

    def test_list_change_does_not_replace_handle(self):
        edit = select("change", "replace")
        item = audience() | dict(user_xids="two,three")
        self.assertEqual(valid(edit, item), (True, True))
        for bad in (
            dict(edit_path=item["path"]),
            dict(id=88),
            dict(iid=3),
            dict(project_id=9),
            dict(user_xids="one,two"),
        ):
            self.assertEqual(valid(edit, item | bad), (False, True))

    def test_filter_before_pagination(self):
        req = select("list", "after.1")
        self.assertEqual(
            flags.target(req, IDS, HANDLES)[1],
            "/api/v4/projects/42/feature_flags?scope=disabled&page=1&per_page=1",
        )
        self.assertEqual(valid(req, [flag()]), (True, True))
        self.assertEqual(valid(req, [flag(), flag()]), (False, False))
        self.assertEqual(valid(select("list", "after.2"), []), (True, True))
        self.assertEqual(valid(select("list", "enabled.after.1"), [flag()]), (False, False))

    def test_permissions_after_settings_change(self):
        for action, step in (
            ("edit", "reenable"),
            ("change", "stale"),
            ("limit", "lower"),
            ("audience", "retained"),
        ):
            r = select(action, step, "maintainer")
            self.assertEqual(r["expected"], 403)
            self.assertEqual(valid(r, dict(message="403 Forbidden")), (True, None))
        self.assertEqual(
            valid(select("settings", "retained", "maintainer"), dict(minimum_role="developer")), (False, True)
        )
        self.assertEqual(
            valid(select("limit", "invalid"), dict(error="minimum_role does not have a valid value")),
            (True, None),
        )
        self.assertEqual(valid(select("limit", "invalid"), dict(error="other")), (False, None))

    def test_deletion_and_exact_validation_errors(self):
        remove = select("remove", "referenced")
        self.assertEqual(
            valid(remove, dict(message=["User list is associated with a strategy"])), (True, None)
        )
        self.assertEqual(valid(remove, dict(message=["other"])), (False, None))
        self.assertEqual(flags.valid(select("remove", "spare"), b"", 42, HANDLES), (True, None))
        self.assertEqual(valid(select("remove", "again"), dict(message="404 Not found")), (True, None))
        self.assertEqual(
            valid(select("create", "duplicate", "maintainer"), dict(message=["Name has already been taken"])),
            (True, None),
        )

    def test_unleash_denials_only(self):
        for key in flags.CLIENTS:
            r = select(key, "no-instance", "anonymous")
            self.assertEqual(r["expected"], 401)
            self.assertEqual(valid(r, dict(message="401 Unauthorized")), (True, None))
            self.assertEqual(valid(r, dict(message="401 Error")), (False, None))
            self.assertTrue(flags.target(r, IDS, HANDLES)[1].startswith("/api/v4/feature_flags/unleash/42"))

    def test_one_role_gap_is_visible_on_restart(self):
        data = capture()
        show = select("show", "retained", "maintainer")
        index = list(flags.requests(True)).index(show)
        data["reloaded"][index] = flags.project(show, 200, True, [], False, True)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(
            binding.route_gaps(links),
            {show["id"]: {"reloaded": {"t02.rollout.show.maintainer": ["reloaded.retained"]}}},
        )

    def test_replay_rejects_mixed_plan_and_missing_rows(self):
        with self.assertRaises(ValueError):
            replay(capture(), rule_scope=True)
        for key in ("initial", "reloaded"):
            data = capture()
            data[key].pop()
            with self.assertRaises(ValueError):
                replay(data)
        data = capture()
        data["initial"][0]["schema_ok"] = 1
        with self.assertRaises(ValueError):
            replay(data)
