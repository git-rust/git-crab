from unittest import TestCase
import ledger
import rest_integrations as tasks
import rest_integration_validation as wi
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
        request_plan_sha256=wi.digest(),
        routes=list(wi.ROUTES),
        mode=wi.MODE,
    )
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in wi.requests(phase == "reloaded"):
            check = req["expected"] == 200
            rows.append(wi.project(req, req["expected"], True, [], True, True if check else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, validation_scope=True, **options)


def email(kind="project", number=33):
    return dict.fromkeys(tasks.EVENTS, False) | dict(
        id=number,
        slug=wi.EMAIL,
        title="Emails on push",
        active=True,
        inherited=False,
        created_at="2026-01-02T03:04:05Z",
        updated_at="2026-01-02T03:04:05Z",
        properties=wi.properties(kind),
    )


class ValidationTests(TestCase):
    def test_scoped_schedule(self):
        plan = list(wi.requests(False))
        restart = list(wi.requests(True))
        self.assertEqual(len(wi.ROUTES), 126)
        self.assertTrue(set(wi.ROUTES).isdisjoint(tasks.ROUTES))
        self.assertEqual({r["id"] for r in plan}, set(wi.ROUTES))
        self.assertEqual(plan[-len(restart) :], restart)
        self.assertEqual(len(restart), len(wi.ROUTES))
        self.assertTrue(all(wi.target(r, IDS)[0] == "GET" for r in restart))
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))

    def test_authorization_and_single_missing_field(self):
        for kind in tasks.BASE:
            for slug, required in wi.FIELDS.items():
                denied = list(wi.invalid(kind, slug))
                self.assertEqual(
                    [(r["role"], r["expected"]) for r in denied[:4]],
                    [("reporter", 403), ("outsider", 404), ("anonymous", 401), ("owner", 400)],
                )
                self.assertTrue(all(r["payload"] == denied[3]["payload"] for r in denied[:3]))
                self.assertEqual(len(denied[4:]), len(required))
                for req, name in zip(denied[4:], required, strict=True):
                    self.assertEqual(req["payload"].keys(), set(required) - {name})
                    self.assertEqual(req["error"], name + " is missing")

    def test_alias_and_namespace(self):
        paths = []
        for kind in tasks.BASE:
            req = wi.item(kind, "harbor", "missing.url", 400, encoded=True)
            method, path = wi.target(req, IDS)
            self.assertEqual(method, "PUT")
            paths.append(path)
        self.assertEqual(
            paths,
            [
                "/api/v4/projects/t02-validation%2Fsample/integrations/harbor",
                "/api/v4/projects/t02-validation%2Fsample/services/harbor",
                "/api/v4/groups/t02-validation/integrations/harbor",
            ],
        )

    def test_exact_field_diagnostic(self):
        req = list(wi.invalid("project", "harbor"))[-1]
        self.assertEqual(wi.valid(req, b'{"error":"password is missing"}', {}), (True, None))
        for raw in (
            b'{"error":"password is invalid"}',
            b'{"message":"password is missing"}',
            b'{"error":"password is missing", "extra":1}',
            b"{}",
            b"invalid",
        ):
            self.assertEqual(wi.valid(req, raw, {}), (False, None))

    def test_project_specific_read_rejection(self):
        req = wi.absent("group", "jenkins", "final")
        self.assertEqual(req["expected"], 400)
        self.assertEqual(wi.valid(req, b'{"message":"400 Integration not available"}', {}), (True, None))
        self.assertEqual(wi.valid(req, b'{"error":"jenkins_url is missing"}', {}), (False, None))
        self.assertEqual(wi.absent("project", "jenkins", "final")["expected"], 404)

    def test_hidden_parent_and_missing_child_are_distinct(self):
        for kind, name in (("project", "Project"), ("legacy", "Project"), ("group", "Group")):
            hidden = list(wi.invalid(kind, "jira"))[1]
            child = wi.absent(kind, "jira", "final")
            for resource in ("Project", "Group", "Integration"):
                body = ledger.encode({"message": f"404 {resource} Not Found"})
                self.assertEqual(wi.valid(hidden, body, {}), (name == resource, None))
                self.assertEqual(wi.valid(child, body, {}), (resource == "Integration", None))

    def test_denial_body_cannot_substitute_status(self):
        req = next(wi.invalid("project", "matrix"))
        self.assertEqual(wi.valid(req, b'{"message":"403 Forbidden"}', {}), (True, None))
        for raw in (b'{"message":"404 Not Found"}', b'{"error":"403 Forbidden"}', b'{"message":403}'):
            self.assertEqual(wi.valid(req, raw, {}), (False, None))

    def test_control_must_share_project_id_across_aliases(self):
        handles = {}
        for kind, number, want in (
            ("project", 33, True),
            ("legacy", 34, False),
            ("legacy", 33, True),
            ("group", 33, False),
            ("group", 34, True),
        ):
            req = wi.item(kind, wi.EMAIL, "set", 200, state=kind)
            self.assertEqual(
                wi.valid(req, ledger.encode(email(kind, number)), handles, save=True), (want, True)
            )

    def test_failed_update_cannot_mutate_recipients(self):
        req = wi.item("project", wi.EMAIL, "preserved", 200, state="project", read=True)
        handles = {("project", wi.EMAIL): 33}
        self.assertEqual(wi.valid(req, ledger.encode(email()), handles), (True, True))
        self.assertEqual(wi.valid(req, ledger.encode(email("legacy")), handles), (False, True))
        for changes in (
            dict(id=True),
            dict(push_events=0),
            dict(created_at="invalid"),
            dict(unexpected="key"),
            dict(properties=wi.properties("project") | dict(disable_diffs=1)),
        ):
            self.assertEqual(wi.valid(req, ledger.encode(email() | changes), handles), (False, False))

    def test_replay_preserves_write_and_read_kinds(self):
        cases, links = replay(capture())
        self.assertEqual(len(cases), 504)
        self.assertEqual(len(links), 1125)
        self.assertEqual(len({case["case_id"] for case in cases}), 504)
        case = next(c for c in cases if c["case_id"] == "t02.validation.legacy.pipelines-email.owner")
        self.assertEqual(case["domain"], "W07")
        self.assertEqual([x["kind"] for x in case["steps"]], ["write", "write", "read", "read", "readback"])

    def test_replay_rejects_relabelled_observations(self):
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, integration_scope=True)
        data["initial"][0]["role"] = "owner"
        with self.assertRaises(ValueError):
            replay(data)
        data = capture()
        data["reloaded"].pop()
        with self.assertRaises(ValueError):
            replay(data)

    def test_correct_status_does_not_mask_body_difference(self):
        data = capture()
        req = next(wi.requests(False))
        data["initial"][0] = wi.project(req, req["expected"], True, [], False, None)
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        cases, links = replay(data)
        self.assertEqual([r["differences"] for r in links if r["differences"]], [["body"]])
