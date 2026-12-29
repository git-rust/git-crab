"""Private task integration lifecycle and exact T02 coverage."""

from unittest import TestCase
from unittest.mock import patch

import ledger
import rest_integrations as tasks
import rest_tag_bindings as binding

STAMP = "2026-01-02T03:04:05.000Z"


def record(slug="asana", ident=7, value="local", *, active=True, inherited=False, push=True):
    row = dict.fromkeys(tasks.EVENTS, False)
    row.update(
        id=ident,
        title=tasks.CONFIG[slug][0],
        slug=slug,
        created_at=STAMP,
        updated_at=STAMP,
        active=active,
        inherited=inherited,
        push_events=push,
        properties={tasks.CONFIG[slug][2]: value},
    )
    return row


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
        request_plan_sha256=tasks.digest(),
        routes=list(tasks.ROUTES),
        mode=tasks.MODE,
    )
    for phase in ("initial", "reloaded"):
        data[phase] = [
            tasks.project(req, req["expected"], True, [], True, True if req["expected"] == 200 else None)
            for req in tasks.requests(phase == "reloaded")
        ]
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, integration_scope=True, **options)


class Integrations(TestCase):
    def setUp(self):
        self.req = tasks.item("project", "show", "check", "asana", state="local")
        self.ids = {("project", "asana"): 7}

    def check(self, row, req=None):
        return tasks.valid(req or self.req, ledger.encode(row), self.ids)

    def test_exact_owner_fields(self):
        self.assertEqual(self.check(record()), (True, True))
        for key, value in (
            ("id", 8),
            ("inherited", True),
            ("active", False),
            ("push_events", False),
            ("title", "Other"),
            ("properties", {"restrict_to_branch": "stale"}),
        ):
            with self.subTest(key=key):
                self.assertFalse(self.check(record() | {key: value})[0])

    def test_schema_refuses_nulls_boolean_ids_and_other_types(self):
        for key, value in (
            ("id", True),
            ("updated_at", "yesterday"),
            ("created_at", None),
            ("active", 1),
            ("issues_events", "false"),
            ("unknown", False),
        ):
            self.assertFalse(self.check(record() | {key: value})[1])

    def test_credentials_cannot_be_returned_in_settings(self):
        row = record()
        row["properties"]["api_key"] = "unexpected"
        self.assertEqual(self.check(row), (False, False))
        self.assertFalse(self.check(record() | {"unexpected": "field"})[1])

    def test_legacy_and_project_target_share_one_identity(self):
        req = tasks.item("legacy", "show", "alias", "asana", state="local", encoded=True)
        self.assertEqual(self.check(record(), req), (True, True))
        self.assertFalse(self.check(record(ident=8), req)[0])
        ids = dict(project=23, group=9)
        self.assertEqual(
            tasks.target(req, ids), ("GET", "/api/v4/projects/t02-integrations%2Fsample/services/asana")
        )
        self.assertEqual(tasks.target(self.req, ids), ("GET", "/api/v4/projects/23/integrations/asana"))

    def test_restore_response_and_effective_read_are_distinct(self):
        stale = record(value=None, inherited=True, active=False)
        effective = record(value="group", inherited=True, push=False)
        restore = dict(self.req, state="restore")
        inherited = dict(self.req, state="inherited")
        self.assertTrue(self.check(stale, restore)[0])
        self.assertFalse(self.check(stale, inherited)[0])
        self.assertTrue(self.check(effective, inherited)[0])
        self.assertFalse(self.check(effective, restore)[0])

    def test_disabled_setting_survives_without_private_values(self):
        disabled = dict(self.req, state="disabled")
        self.assertTrue(self.check(record(active=False, value=None), disabled)[0])
        self.assertFalse(self.check(record(active=False), disabled)[0])

    def test_listing_excludes_disabled_and_repeated_entries(self):
        req = tasks.item("legacy", "list", "active", visible={"asana": "local"})
        row = record()
        self.assertFalse(self.check([row], req)[1])
        row.pop("properties")
        self.assertEqual(self.check([row], req), (True, True))
        for rows in ([row, row], [], [dict(row, active=False)], [dict(row, id=42)]):
            self.assertFalse(self.check(rows, req)[0])
        self.assertEqual(self.check([None], req), (False, False))

    def test_failure_keys_and_empty_deletion(self):
        denied = dict(self.req, expected=403)
        self.assertTrue(self.check(dict(message="403 Forbidden"), denied)[0])
        self.assertFalse(self.check(dict(error="403 Forbidden"), denied)[0])
        invalid = dict(self.req, expected=400, field="api_key")
        self.assertTrue(self.check(dict(error="api_key is missing"), invalid)[0])
        self.assertFalse(self.check(dict(error="slug is missing"), invalid)[0])
        self.assertEqual(tasks.valid(dict(self.req, expected=204), b"", self.ids), (True, None))
        self.assertFalse(self.check({}, dict(self.req, expected=204))[0])

    def test_distinct_routes_and_denied_roles(self):
        cases, links = replay(capture())
        self.assertEqual((len(tasks.ROUTES), len(cases)), (18, 72))
        self.assertEqual({c["role"] for c in cases}, {"owner", "reporter", "outsider", "anonymous"})
        self.assertEqual(len(list(ledger.plan_steps(cases))), len(links) * len(ledger.LEGS))
        self.assertTrue(all(r["route"].startswith("GET ") for r in links if r["phase"] == "reloaded"))
        self.assertEqual({r["route"] for r in links}, tasks.ROUTES.keys())

    def test_replay_rejects_missing_or_reordered_evidence(self):
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
            data = capture()
            data[phase].reverse()
            with self.assertRaises(ValueError):
                replay(data)

    def test_mutated_role_cannot_hide_behind_route_success(self):
        data = capture()
        row = next(
            r for r in data["reloaded"] if r["role"] == "reporter" and r["id"] == "GET /projects/:id/services"
        )
        row.update(status=200, body_ok=False, differences=["status", "body"])
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        gaps = binding.route_gaps(links)
        self.assertEqual(list(gaps), [row["id"]])
        self.assertEqual(list(gaps[row["id"]]["reloaded"]), ["t02.task.legacy.list.reporter"])

    def test_plan_and_mode_are_exclusive(self):
        with self.assertRaises(ValueError):
            replay(capture(), schedule_scope=True)
        with self.assertRaises(ValueError):
            replay(dict(capture(), request_plan_sha256="1" * 64))
        with self.assertRaises(ValueError):
            replay(dict(capture(), behavioral_passes=1))

    def test_duplicate_primary_ids_never_authorize_alias_reads(self):
        row = record()
        self.assertFalse(tasks.remember(self.req, row, {("group", "asana"): 7}))
        self.assertFalse(tasks.remember(self.req, dict(row, id=True), {}))

    def test_ce_sources_have_to_match(self):
        with patch.object(tasks.rest, "git_blob", return_value=b"changed"), self.assertRaises(ValueError):
            tasks.check_ce(None)

    def test_only_a_valid_owner_write_can_set_the_id(self):
        req = tasks.item("project", "asana", "set", "asana", state="project")
        raw = ledger.encode(record(value="project"))
        handles = {}
        self.assertFalse(tasks.valid(req, raw, handles)[0])
        self.assertEqual(tasks.valid(req, b"{", handles, save=True), (False, False))
        malformed = ledger.encode(record(value="project") | {"created_at": None})
        self.assertFalse(tasks.valid(req, malformed, handles, save=True)[0])
        self.assertFalse(
            tasks.valid(dict(req, step="denied", role="reporter", expected=403), raw, handles, save=True)[0]
        )
        self.assertFalse(handles)
        self.assertEqual(tasks.valid(req, raw, handles, save=True), (True, True))
        self.assertEqual(handles, self.ids)
        changed = ledger.encode(record(ident=8, value="project"))
        self.assertEqual(tasks.valid(req, changed, handles, save=True), (False, True))
        self.assertEqual(handles, self.ids)

    def test_inheritance_must_not_substitute_the_parent_id(self):
        self.ids[("group", "asana")] = 41
        req = dict(self.req, state="inherited")
        row = record(value="group", inherited=True, push=False)
        self.assertEqual(self.check(row, req), (True, True))
        self.assertEqual(self.check(dict(row, id=41), req), (False, True))
        for alias in ("legacy", "project"):
            listing = tasks.item(alias, "list", "active", visible={"asana": "inherited"})
            basic = {k: v for k, v in row.items() if k != "properties"}
            self.assertEqual(self.check([dict(basic, id=41)], listing), (False, True))
            self.assertEqual(self.check([basic], listing), (True, True))

    def test_restart_never_replays_failed_writes_or_records_raw_data(self):
        handles = {}
        roles = dict.fromkeys(("owner", "reporter", "outsider", "anonymous"), "")
        with patch.object(tasks, "exchange", return_value=(500, {}, b"private marker")) as request:
            rows, snapshots = tasks.read(
                None, roles, None, None, ids=dict(project=3, group=4), handles=handles
            )
            self.assertEqual(len(rows), 127)
            self.assertNotIn("private marker", str((rows, snapshots)))
            self.assertNotIn("fixture-only", str(rows))
            request.reset_mock()
            again, _ = tasks.read(None, roles, None, None, ids=dict(project=3, group=4), handles=handles)
            self.assertEqual(len(again), 48)
            self.assertEqual(request.call_count, len(again))
            self.assertTrue(all(call.args[2] == "GET" for call in request.call_args_list))
