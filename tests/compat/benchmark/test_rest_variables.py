"""CI variable scopes, access, pagination and restart evidence."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import ledger
import rest_branches
import rest_tag_bindings as binding
import rest_variables as variables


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
        request_plan_sha256=variables.digest(),
        routes=list(variables.ROUTES),
        mode=variables.MODE,
    )
    for phase in ("initial", "reloaded"):
        data[phase] = [
            variables.project(
                req, req["expected"], True, [], True, True if req["expected"] in (200, 201) else None
            )
            for req in variables.requests(phase == "reloaded")
        ]
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, variable_scope=True, **options)


def request(kind, step, action="show"):
    return next(
        req
        for req in variables.requests(False)
        if (req["kind"], req["step"], req["action"]) == (kind, step, action)
    )


class Variables(TestCase):
    def test_exact_contract_for_all_three_owners(self):
        cases, links = replay(capture())
        self.assertEqual(len(cases), 60)
        self.assertEqual(len(links), 156)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 936)
        self.assertEqual({row["route"] for row in links}, variables.ROUTES.keys())
        for route, slug in variables.ROUTES.items():
            owned = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            instance = "/admin/" in route
            roles = {"owner", "anonymous", "outsider", "admin" if instance else "reporter"}
            self.assertEqual({c["role"] for c in owned}, roles)
            self.assertEqual({c["domain"] for c in owned}, {"W11" if instance else "W07"})

    def test_hidden_value_must_be_null_and_masked(self):
        for kind in ("group", "project"):
            req = request(kind, "protected")
            row = req["row"]
            self.assertEqual(variables.valid(req, ledger.encode(row)), (True, True))
            for bad in (dict(value="unexpected"), dict(masked=False), dict(hidden=False), dict(value="")):
                self.assertEqual(variables.valid(req, ledger.encode(row | bad)), (False, False))

    def test_instance_file_has_no_environment_scope(self):
        req = request("instance", "protected")
        row = req["row"]
        self.assertNotIn("environment_scope", row)
        self.assertFalse(row["hidden"])
        self.assertTrue(row["masked"])
        self.assertEqual(variables.valid(req, ledger.encode(row)), (True, True))
        self.assertEqual(
            variables.valid(req, ledger.encode(dict(row, environment_scope="*"))), (False, False)
        )

    def test_no_integer_flags_missing_or_unexpected_fields(self):
        req = request("project", "wildcard")
        row = req["row"]
        short = row.copy()
        del short["description"]
        for changed in (
            short,
            dict(row, id=4),
            dict(row, raw=1),
            dict(row, masked=0),
            dict(row, description=[]),
            dict(row, environment_scope=None),
            dict(row, variable_type="array"),
        ):
            self.assertEqual(variables.valid(req, ledger.encode(changed)), (False, False))

    def test_distinct_scoped_and_parent_values(self):
        req = request("project", "filtered")
        expected = req["row"]
        for row in (request("project", "wildcard")["row"], request("group", "filtered")["row"]):
            self.assertNotEqual(row["value"], expected["value"])
            self.assertEqual(
                variables.valid(req, ledger.encode(dict(expected, value=row["value"]))), (False, True)
            )

    def test_encoded_selector_and_admin_without_id(self):
        ids = dict(project=23, group=3)
        self.assertEqual(
            variables.target(request("project", "filtered"), ids),
            (
                "GET",
                "/api/v4/projects/t02-variables%2Fsample/variables/SHARED_KEY?filter%5Benvironment_scope%5D=review%2Fgreen",
            ),
        )
        self.assertEqual(
            variables.target(request("instance", "protected"), ids),
            ("GET", "/api/v4/admin/ci/variables/PROTECTED_FILE"),
        )
        self.assertEqual(
            variables.target(request("group", "remove", "delete"), ids),
            ("DELETE", "/api/v4/groups/3/variables/REMOVED_KEY?filter%5Benvironment_scope%5D=%2A"),
        )

    def test_pages_cannot_repeat_or_skip_items(self):
        for kind in variables.BASE:
            first = request(kind, "page.1", "list")
            rows = first["visible"]
            for i, row in enumerate(rows, 1):
                req = request(kind, "page." + str(i), "list")
                self.assertEqual(variables.valid(req, ledger.encode([row])), (True, True))
                self.assertFalse(variables.valid(req, ledger.encode([rows[i - 2]]))[0])
                self.assertFalse(variables.valid(req, ledger.encode([row, row]))[0])
            empty = request(kind, "page." + str(len(rows) + 1), "list")
            self.assertEqual(variables.valid(empty, b"[]"), (True, True))
            self.assertFalse(variables.valid(empty, ledger.encode([rows[-1]]))[0])

    def test_instance_link_rejects_spurious_resource_id(self):
        req = dict(request("instance", "page.1", "list"), query={})
        path = "/api/v4/admin/ci/variables"
        origin = "http://127.0.0.1:99"
        fields = rest_branches.page_fields(1, 2)
        headers = {k.removeprefix("/headers/"): v for k, v in fields.items() if k.startswith("/headers/")}
        headers["link"] = ", ".join(
            f'<{origin}{path}?page={v["page"]}&per_page=1>; rel="{rel}"' for rel, v in headers["link"].items()
        )
        self.assertEqual(variables.resource_pagination(req, headers, origin, path, {}), [])
        headers["link"] = headers["link"].replace("?page", "?id=3&page")
        self.assertEqual(variables.resource_pagination(req, headers, origin, path, {}), ["link"])

    def test_duplicate_and_missing_value_envelopes(self):
        duplicate = request("group", "duplicate", "create")
        missing = request("project", "missing.value", "create")
        taken = ledger.encode(dict(message={"key": ["(SHARED_KEY) has already been taken"]}))
        self.assertTrue(variables.valid(duplicate, taken)[0])
        self.assertFalse(variables.valid(missing, taken)[0])
        self.assertTrue(variables.valid(missing, b'{"error":"value is missing"}')[0])
        for raw in (b'{"message":"already been taken"}', b'{"message":{"key":[1]}}', b"null", b""):
            self.assertFalse(variables.valid(duplicate, raw)[0])

    def test_conflict_requires_filter_hint(self):
        req = request("project", "ambiguous", "edit")
        self.assertTrue(variables.valid(req, b'{"message":"use filter[environment_scope]"}')[0])
        self.assertFalse(variables.valid(req, b'{"message":"ambiguous"}')[0])

    def test_failed_delete_and_denied_access(self):
        remove = request("instance", "remove", "delete")
        self.assertEqual(variables.valid(remove, b""), (True, None))
        self.assertEqual(variables.valid(remove, b"null"), (False, None))
        denied = next(variables.denied(remove))
        self.assertEqual(denied["expected"], 403)
        self.assertFalse(variables.valid(denied, ledger.encode({"message": "forbidden", "value": "bad"}))[0])

    def test_changed_role_reflected_in_the_route_gap(self):
        data = capture()
        row = next(
            row
            for row in data["reloaded"]
            if row["id"] == "GET /admin/ci/variables/:key" and row["role"] == "owner"
        )
        row.update(status=200, body_ok=False, differences=["status", "body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(
            binding.route_gaps(links),
            {row["id"]: {"reloaded": {"t02.variables.instance.show.owner": ["reloaded.denied"]}}},
        )

    def test_wrong_expected_schedule_or_mode_is_refused(self):
        with self.assertRaises(ValueError):
            replay(capture(), integration_scope=True)
        for override in (
            dict(paired=True),
            dict(behavioral_passes=1),
            dict(driver_dirty=True),
            dict(request_plan_sha256="f" * 64),
        ):
            with self.assertRaises(ValueError):
                replay(capture() | override)

    def test_missing_reordered_or_disclosing_projection_is_refused(self):
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
            data = capture()
            data[phase].reverse()
            with self.assertRaises(ValueError):
                replay(data)
            data = capture()
            data[phase][0]["value"] = "unexpected"
            with self.assertRaises(ValueError):
                replay(data)

    def test_restart_is_read_only_even_if_writes_failed(self):
        handles = {}
        tokens = dict.fromkeys(("admin", "owner", "reporter", "outsider", "anonymous"), "")
        with patch.object(variables, "exchange", return_value=(500, {}, b"private marker")) as call:
            for n in (112, 44):
                call.reset_mock()
                rows, snapshots = variables.read(
                    SimpleNamespace(base="http://127.0.0.1:99"),
                    tokens,
                    None,
                    None,
                    ids=dict(project=3, group=4),
                    handles=handles,
                )
                self.assertEqual(len(rows), n)
                self.assertNotIn("private marker", str((rows, snapshots)))
                self.assertNotIn("synthetic-", str((rows, snapshots)))
                if n == 44:
                    self.assertTrue(
                        all(c.args[2] == "GET" and c.args[4] is None for c in call.call_args_list)
                    )

    def test_ce_sources_have_to_match(self):
        with patch.object(variables.rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            variables.check_ce(None)
