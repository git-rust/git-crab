from unittest import TestCase
import ledger
import rest_registry_rules as rules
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
        request_plan_sha256=rules.digest(),
        routes=list(rules.ROUTES),
        mode=rules.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in rules.requests(phase == "reloaded"):
            check = req["expected"] in (200, 201)
            rows.append(rules.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, rule_scope=True, **options)


def example(kind, slot="release", number=7, updated=False):
    row = rules.rule(kind, slot, updated=updated)
    if kind == "package":
        row[rules.DELETE] = None
    return dict(row, id=number, project_id=IDS["project"])


def select(kind, method, step):
    return next(
        r
        for r in rules.requests(False)
        if r["id"] == rules.route(kind, method) and r["step"] == step and r["role"] == "owner"
    )


def verify(request, data, handles=None):
    return rules.valid(
        request, ledger.encode(data), IDS["project"], handles if handles is not None else {}, save=True
    )


class RegistryRuleTests(TestCase):
    def test_schedule(self):
        plan = list(rules.requests(False))
        restart = list(rules.requests(True))
        self.assertEqual(len(plan), 84)
        self.assertEqual(len(restart), 15)
        self.assertEqual(len(rules.ROUTES), 12)
        self.assertEqual(plan[-15:], restart)
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for route in rules.ROUTES:
            self.assertEqual(
                {r["role"] for r in plan if r["id"] == route}, {"owner", "reporter", "outsider", "anonymous"}
            )

    def test_only_final_reads_repeat(self):
        for r in rules.requests(True):
            method, path = rules.target(r, IDS, {})
            self.assertEqual(method, "GET")
            self.assertIn("/42/" if r["step"] == "numeric" else "/t02-protection%2Fsample/", path)
            self.assertNotIn("payload", r)

    def test_different_families_may_reuse_ids(self):
        handles = {}
        for kind in rules.BASE:
            self.assertEqual(verify(select(kind, "POST", "create"), example(kind), handles), (True, True))
        self.assertEqual(len(handles), 3)
        second = select("package", "POST", "second")
        self.assertEqual(verify(second, example("package", "candidate"), handles), (False, False))

    def test_handle_must_belong_to_request(self):
        create = select("tag", "POST", "create")
        for mutation in (
            dict(id=True),
            dict(id=0),
            dict(id=rules.MISSING),
            dict(project_id=43),
            dict(tag_name_pattern="other-*"),
        ):
            handles = {}
            self.assertEqual(verify(create, example("tag") | mutation, handles), (False, False))
            self.assertFalse(handles)
            with self.assertRaises(ValueError):
                rules.target(select("tag", "PATCH", "change"), IDS, handles)

    def test_missing_project_field_is_observed_even_when_next_step_can_run(self):
        handles = {}
        row = example("tag")
        del row["project_id"]
        self.assertEqual(verify(select("tag", "POST", "create"), row, handles), (False, False))
        method, path = rules.target(select("tag", "PATCH", "change"), IDS, handles)
        self.assertEqual(method, "PATCH")
        self.assertTrue(path.endswith("/tag/rules/7"))

    def test_unordered_lists_check_every_id_and_property(self):
        listing = select("tag", "GET", "both")
        handles = {("tag", "release"): 7, ("tag", "candidate"): 8}
        one, two = example("tag"), example("tag", "candidate", 8)
        self.assertEqual(verify(listing, [two, one], handles), (True, True))
        for bad in ([one], [two, two], [one, two | dict(id=False)], [two, one | dict(id=9)]):
            self.assertEqual(verify(listing, bad, handles), (False, False))
        self.assertEqual(verify(listing, [one, two | dict(project_id=41)], handles), (False, True))

    def test_partial_update_preserves_other_fields(self):
        for kind in ("tag", "package"):
            handles = {(kind, "release"): 7}
            edit = select(kind, "PATCH", "retry")
            self.assertEqual(edit["payload"], {rules.PUSH: "owner"})
            changed = example(kind, updated=True)
            self.assertEqual(verify(edit, changed, handles), (True, True))
            self.assertEqual(verify(edit, example(kind), handles), (False, True))
            self.assertEqual(verify(edit, changed | {rules.DELETE: "admin"}, handles)[0], False)

    def test_package_delete_switch_is_off(self):
        create = select("package", "POST", "create")
        self.assertEqual(create["payload"][rules.DELETE], "owner")
        row = example("package")
        self.assertEqual(verify(create, row), (True, True))
        self.assertEqual(verify(create, row | {rules.DELETE: "owner"}), (False, False))

    def test_errors_are_json_and_retain_field(self):
        req = select("package", "POST", "missing-pattern")
        self.assertEqual(verify(req, {"error": "package_name_pattern is missing"}), (True, None))
        for data in (
            {"message": "package_name_pattern is missing"},
            {"error": "package_type is missing"},
            {},
        ):
            self.assertEqual(verify(req, data), (False, None))
        conflict = select("tag", "POST", "conflict")
        self.assertEqual(verify(conflict, {"message": {"error": "taken"}}), (True, None))
        self.assertEqual(verify(conflict, {"message": "taken"}), (False, None))

    def test_no_content_and_retry(self):
        remove = select("package", "DELETE", "remove")
        self.assertEqual(rules.valid(remove, b"", 42, {}), (True, None))
        self.assertEqual(verify(remove, {}), (False, None))
        self.assertEqual(select("package", "DELETE", "retry")["expected"], 404)

    def test_missing_repository_handler_stays_a_difference(self):
        data = capture()
        index = next(
            i
            for i, r in enumerate(rules.requests(False))
            if r["kind"] == "repository" and r["step"] == "create"
        )
        req = list(rules.requests(False))[index]
        data["initial"][index] = rules.project(req, 404, False, [], False, None)
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        cases, links = replay(data)
        self.assertEqual(len(cases), 48)
        self.assertEqual(len(links), 99)
        self.assertEqual(
            binding.route_gaps(links),
            {req["id"]: {"initial": {"t02.protection.repository.post.owner": ["initial.create"]}}},
        )

    def test_replay_rejects_spliced_observations(self):
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, validation_scope=True)
        data["initial"][0]["role"] = "reporter"
        with self.assertRaises(ValueError):
            replay(data)
        data = capture()
        data["reloaded"].pop()
        with self.assertRaises(ValueError):
            replay(data)
