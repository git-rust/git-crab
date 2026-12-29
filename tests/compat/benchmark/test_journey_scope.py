"""Offline R00 evidence tests. No browser, application or external service is needed."""

import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import contributor as c
import journey_browser as ui
import journey_scope as scope
import ledger

SOURCE = "1" * 40
BINARY = "2" * 64
LOCK = dict(gitcrab_sha="3" * 40, plan_sha256="4" * 64, approved=False)


def contributor():
    data = c.start("none")
    data.update(
        mode="composed_contributor",
        stage="finished",
        outcome="local_match",
        with_lfs=False,
        verified=list(ui.SCHEDULE),
        no_ci=list(c.timeline()),
        driver_sha="5" * 40,
        source_sha_declared=SOURCE,
        binary_sha256=BINARY,
        driver_dirty=False,
        graph_sha256="6" * 64,
    )
    for stage, names in c.timeline().items():
        for name in names:
            selector = f"{stage}.{name}.{len(data['steps']) + 1}"
            role = (
                c.DEV
                if name.startswith("denied_")
                or name in {"open", "target", "decoy", "reply"}
                or selector
                in {"initial.self.2", "initial.private_project.7", "restart.private_project.33"}
                else c.OWNER
            )
            owner, route = scope.ROUTES[name]
            status = {"POST": 201, "DELETE": 204}.get(route.split()[0], 200)
            if name.startswith("denied_") or name == "removed":
                status = 404
            data["steps"].append(
                dict(selector=selector, role=role, owner=owner, route=route, status=status)
            )
    data["requested_routes"] = sorted({row["route"] for row in data["steps"]})
    for stage, actions in (
        ("initial", "initial_push clone push merged_refs merged_clone"),
        (
            "restart",
            "reloaded_refs reloaded_clone push_after_removal after_restart_refs after_restart_clone",
        ),
        ("revoked", "push_after_removal after_revoked_refs after_revoked_clone"),
    ):
        for action in actions.split():
            denied = action == "push_after_removal"
            data["git"].append(
                dict(
                    selector=stage + "." + action,
                    expected_denial=denied,
                    exit=128 if denied else 0,
                    owner_status=200,
                    removed_member=404,
                )
            )
    return data


def browser():
    data = contributor()
    browser = dict(
        scope_gitcrab_sha=LOCK["gitcrab_sha"],
        plan_sha256=LOCK["plan_sha256"],
        scope_approved=False,
        component_votes=0,
        ce_version="19.6.2",
        control=dict(api=200, status=200, detected=["content", "identity", "route"]),
        steps=[],
        observed=32,
        different=[],
    )
    data.update(mode="composed_browser", browser=browser)
    for key in ui.selectors():
        stage, role, page, _ = key.split(".")
        allowed = not (stage.startswith("after_") and role == c.DEV)
        status = 200 if allowed else 404
        row = dict(
            selector=key,
            authorized=allowed,
            status=status,
            api=status,
            state=ui.STATES[page],
            role=role,
            viewport=dict(ui.SCHEDULE[stage])[role],
            route=True,
            errors=0,
            differences=[],
        )
        if allowed:
            row.update(content=True, asset=True, identity=True, scripts=2)
            if page != "file":
                row.update(rest_identity=True, title_link=True)
            if page == "mr":
                row.update(dom_reference=True, ssr_reference=True, dom_links=1, ssr_links=1)
        else:
            row["private_content"] = False
        browser["steps"].append(row)
    return data


class JourneyScope(unittest.TestCase):
    def setUp(self):
        self.routes = {route: owner for owner, route in scope.ROUTES.values()}
        self.routes["GET /projects/:id/repository/files/:file_path"] = "W03"
        self.routes["GET /projects"] = "W02"

    def run_report(self, data, baseline=None):
        return scope.summarize(data, self.routes, LOCK, SOURCE, BINARY, baseline)

    def test_direct_only_separates_revocation_from_absent_membership(self):
        result = self.run_report(contributor())
        self.assertEqual(
            result["core"]["responses"], {"success": 61, "access_denied": 6, "member_absent": 2}
        )
        self.assertEqual(len(result["core"]["keys"]), 18)
        self.assertEqual(result["browser"]["responses"], {})
        self.assertIsNone(result["comparison"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["component_votes"], 0)
        self.assertFalse(result["paired"])

    def test_identical_api_methods_across_clients_are_one_key(self):
        result = self.run_report(browser(), {"GET /projects", "GET /projects/:id"})
        self.assertEqual(result["browser"]["responses"], {"success": 21, "access_denied": 11})
        self.assertEqual(len(result["observations"]), 101)
        self.assertEqual(
            result["clients_both"],
            [
                "GET /projects/:id/issues/:issue_iid",
                "GET /projects/:id/merge_requests/:merge_request_iid",
            ],
        )
        self.assertEqual(len(result["current_keys"]), 19)
        self.assertEqual(result["comparison"]["overlap"], ["GET /projects/:id"])
        self.assertEqual(result["comparison"]["union_count"], 20)
        self.assertEqual(len(result["comparison"]["journey_only"]), 18)
        self.assertEqual(result["comparison"]["baseline_count"], 2)
        self.assertEqual(len(result["success_and_denial"]), 4)

    def test_ui_failure_does_not_inflate_api_or_hide_underlying_difference(self):
        data = browser()
        row = data["browser"]["steps"][0]
        row.update(dom_reference=False, differences=["dom_reference"])
        data["browser"].update(observed=31, different=[row["selector"]])
        data.update(outcome="difference", failure=dict(owner="T04", step=row["selector"]))
        result = self.run_report(data)
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["browser_differences"], [row["selector"]])
        self.assertEqual(result["behavioral_passes"], 0)

    def test_declaration_is_never_an_observation(self):
        for operation in ("declare", "omit", "duplicate", "swap"):
            data = contributor()
            if operation == "declare":
                data["requested_routes"].insert(1, "GET /projects")
            elif operation == "omit":
                data["steps"].pop()
            elif operation == "duplicate":
                data["steps"][-1] = data["steps"][-2]
            else:
                data["steps"][4]["route"] = "GET /projects/:id"
            with self.subTest(operation), self.assertRaises(ValueError):
                self.run_report(data)

    def test_wrong_role_status_or_method_fails_even_for_registered_routes(self):
        for edit in (
            dict(role=c.DEV),
            dict(status=200.0),
            dict(status=500),
            dict(route="PUT /projects"),
            dict(outcome="blocked"),
            dict(mock=True),
        ):
            data = contributor()
            data["steps"][0].update(edit)
            with self.subTest(edit), self.assertRaises(ValueError):
                self.run_report(data)

    def test_unknown_ce_template_fails(self):
        del self.routes["GET /projects/:id/repository/files/:file_path"]
        with self.assertRaises(ValueError):
            self.run_report(browser())

    def test_ui_status_cannot_supply_a_missing_or_blocked_api_result(self):
        for edit in (
            dict(api=None),
            dict(api=404),
            dict(api=200.0),
            dict(authorized=False),
            dict(state="issues/detail"),
            dict(outcome="skipped"),
            dict(fallback=True),
        ):
            data = browser()
            data["browser"]["steps"][0].update(edit)
            with self.subTest(edit), self.assertRaises(ValueError):
                self.run_report(data)

    def test_control_cannot_replace_missing_regular_step(self):
        data = browser()
        data["browser"]["steps"].pop()
        with self.assertRaises(ValueError):
            self.run_report(data)

    def test_mismatched_ui_bindings_and_forged_control_fail(self):
        for edit in (
            dict(plan_sha256="a" * 64),
            dict(component_votes=1),
            dict(control=dict(status=200, api=200, detected=[])),
            dict(different=["bogus"]),
        ):
            data = browser()
            data["browser"].update(edit)
            with self.subTest(edit), self.assertRaises(ValueError):
                self.run_report(data)

    def test_dirty_or_unfinished_driver_and_vote_claims_rejected(self):
        for edit in (
            dict(driver_dirty=True),
            dict(stage="blocked"),
            dict(outcome="blocked"),
            dict(fault="wrong-issue"),
            dict(component_votes=1),
            dict(paired=True),
            dict(behavioral_passes=False),
            dict(blocked_legs=[]),
            dict(ce_sha="0" * 40),
        ):
            with self.subTest(edit), self.assertRaises(ValueError):
                self.run_report(contributor() | edit)

    def test_changed_source_or_binary_moves_all_keys_out_of_current_set(self):
        for edit in (dict(binary_sha256="3" * 64), dict(source_sha_declared="4" * 40)):
            result = self.run_report(browser() | edit, {"GET /projects/:id"})
            self.assertEqual(result["current_keys"], [])
            self.assertEqual(len(result["historical_keys"]), 19)
            self.assertEqual(result["comparison"]["journey_only"], [])
            self.assertEqual(result["comparison"]["union_count"], 1)

    def test_missing_or_changed_receipt_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "input.json"
            raw = ledger.encode(contributor())
            path.write_bytes(raw)
            digest = ledger.digest(raw)
            self.assertEqual(scope.audit.pinned(path.parent, path.name, digest), contributor())
            path.write_bytes(raw + b" ")
            with self.assertRaises(ValueError):
                scope.audit.pinned(path.parent, path.name, digest)

    def test_recomputing_does_not_modify_source(self):
        data = browser()
        original = copy.deepcopy(data)
        self.run_report(data)
        self.assertEqual(data, original)

    def test_only_reviewed_browser_variants_can_share_an_endpoint_map(self):
        old = "fead86634f0238120443c1376d352b56c2197446"
        new = "505451859b3648675f8593c3798dcc458b3b4557"
        old_digest = "d5a6f2c80c8b550c14d1b9de184f246d40561e6280cea61948edc9e23fd67616"
        new_digest = "d6fa59bec81149e10f4beef7b3c5d8f7b0a3df2dfdc2e384ea5199aefca2b90a"
        self.assertEqual(scope.reviewed("journey_browser.py", old_digest, True), old)
        self.assertEqual(scope.reviewed("journey_browser.py", new_digest, True), new)
        for name, digest in (
            ("journey_browser.py", "f" * 64),
            ("journey_browser_probe.py", new_digest),
            (
                "contributor_local.py",
                "41486b1d11100c914d367d2bb6ac74649db3865bac9f43c7ecc25c6965f0698a",
            ),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                scope.reviewed(name, digest, True)

    def test_coordinator_cannot_be_relabelled_as_the_core_journey(self):
        data = contributor()
        data.update(ci=dict(checked=list(c.timeline())), no_ci=[])
        with self.assertRaisesRegex(ValueError, "separate scope"):
            list(scope.core(data))

    def test_retained_git_readback_requires_the_separate_coordinator_schedule(self):
        for name in ("contributor.py", "contributor_local.py"):
            body = ledger.read_file(Path(__file__).parent, name)
            digest = ledger.digest(body)
            for browser in (True, False):
                anchor = scope.RETAINED if name == "contributor.py" else scope.COMMIT_READS
                self.assertEqual(scope.reviewed(name, digest, browser), anchor)
                with self.assertRaises(ValueError):
                    scope.reviewed(name, ledger.digest(body+b" "), browser)
        data = contributor()
        data["artifact_lifecycle"] = {}
        with self.assertRaisesRegex(ValueError, "incomplete or inconsistent"):
            list(scope.core(data))

    def test_commit_reads_stay_separate_even_without_the_ci_marker(self):
        for browser in (True, False):
            historical = "4f5059906e3695f02b2343c2a87802a41fb34f83bcb8830561d1bd6c0e47a1b6"
            self.assertEqual(scope.reviewed("contributor_local.py", historical, browser), scope.RETAINED)
        data = contributor()
        data["commit_reads"] = {}
        with self.assertRaisesRegex(ValueError, "separate scope"):
            list(scope.core(data))

    def test_historical_blob_must_match_retained_git_anchor(self):
        body = ledger.read_file(Path(__file__).parent, "contributor.py")
        with patch.object(scope.subprocess, "check_output", side_effect=[body, b"unexpected"]):
            with self.assertRaisesRegex(ValueError, "Git anchor"):
                scope.verify_driver("4" * 40, True)

    def test_driver_bytes_must_match_the_audited_route_builders(self):
        with patch.object(scope.subprocess, "check_output", return_value=b"changed"):
            with self.assertRaisesRegex(ValueError, "unreviewed driver"):
                scope.verify_driver("4" * 40, True)

    def test_omitting_an_mr_result_cannot_conceal_a_difference(self):
        data = browser()
        del data["browser"]["steps"][0]["dom_reference"]
        with self.assertRaises(ValueError):
            self.run_report(data)

    def test_selector_baseline_no_credit_for_pending_or_declared_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = SimpleNamespace(
                evidence=root / "evidence",
                selectors=root / "index",
                scope=root / "scope",
                source_sha=SOURCE,
                binary_sha256=BINARY,
            )
            args.evidence.mkdir()
            rest = dict(
                ce_sha=ledger.CE,
                source_sha_declared=SOURCE,
                binary_sha256=BINARY,
                driver_dirty=False,
                driver_sha="3" * 40,
                paired=False,
                behavioral_passes=0,
                stage="finished",
                blocked_legs=list(ledger.LEGS),
                requested_routes=["GET /projects/:id", "GET /projects", "POST /projects"],
                steps=[
                    dict(route="GET /projects/:id", selector="read", status=200),
                    dict(
                        route="GET /projects", selector="would_read", status=200, outcome="blocked"
                    ),
                ],
            )
            (args.evidence / "projects.json").write_bytes(ledger.encode(rest))
            with patch.object(scope.index, "catalog", return_value=(self.routes, LOCK)):
                summary = scope.index.run(args.scope, args.evidence, SOURCE, BINARY, args.selectors)
                args.selector_receipt = ledger.digest(ledger.encode(summary))
                self.assertEqual(scope.baseline_keys(args, LOCK), {"GET /projects/:id"})
                args.source_sha = "8" * 40
                with self.assertRaisesRegex(ValueError, "different build"):
                    scope.baseline_keys(args, LOCK)
                args.evidence = None
                with self.assertRaisesRegex(ValueError, "incomplete selector"):
                    scope.baseline_keys(args, LOCK)
