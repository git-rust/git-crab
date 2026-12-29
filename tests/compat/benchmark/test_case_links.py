"""No local binding may create a vote or invent an unobserved matrix cell."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import case_links as links
import ledger

ROUTE = "GET /projects/:id"
SOURCE, BINARY = "a"*40, "b"*64


def case(name="read", role="reporter", state="private"):
    return dict(case_id=name, domain="W03", client="rest-v4", role=role, data_state=state,
                config="project", driver="git", legs=list(ledger.LEGS),
                steps=[dict(id="before", kind="read"), dict(id="after", kind="readback")])


def calls():
    return [(n, dict(selector="read", step=step, id=ROUTE, state="called", current=True,
                     name="content.json")) for n, step in enumerate(("before", "after"), 1)]


def contract():
    return dict(kind="rest", id=ROUTE, domain="W03", fixture=None, roles=[], data_states=[],
                clients=[], scenario_ids=[], disposition="required", ce_source="lib/api/projects.rb#L1")


class BindingTests(unittest.TestCase):
    def test_exact_step_lines(self):
        self.assertEqual(list(links.complete([case()], reversed(calls()))), [(ROUTE, case(), [1, 2])])

    def test_partial_or_stale_never_becomes_a_proposal(self):
        for change in (dict(state="skipped"), dict(current=False), dict(state="blocked")):
            rows = calls()
            rows[-1][1].update(change)
            self.assertEqual(list(links.complete([case()], rows)), [])

    def test_missing_duplicate_or_substituted_steps(self):
        changed = calls()
        changed[-1][1]["step"] = "elsewhere"
        for rows in (calls()[:1], calls() + calls()[:1], changed):
            with self.assertRaises(ValueError):
                list(links.complete([case()], rows))

    def test_multiple_endpoints_cannot_share_a_single_case(self):
        rows = calls()
        rows[-1][1]["id"] = "POST /projects"
        with self.assertRaises(ValueError):
            list(links.complete([case()], rows))

    def test_reject_shortened_legs(self):
        spec = case()
        spec["legs"].pop()
        with self.assertRaises(ValueError):
            list(links.complete([spec], calls()))

    def test_preserve_manual_decisions(self):
        row = dict(contract(), clients=["reviewed"])
        self.assertEqual(links.propose(row, [(case(), {})]), (None, "already_reviewed"))
        self.assertEqual(links.propose(dict(contract(), domain="W02"), [(case(), {})]),
                         (None, "owner_review"))

    def test_role_matrix_cannot_cross_absent_state(self):
        pairs = [(case(), {}), (case("private-write", "owner", "new"), {})]
        self.assertEqual(links.propose(contract(), pairs), (None, "missing_combination"))
        pairs += [(case("private-owner", "owner"), {}), (case("read-new", "reporter", "new"), {})]
        draft, reason = links.propose(contract(), pairs)
        self.assertIsNone(reason)
        self.assertEqual(draft["roles"], ["owner", "reporter"])
        self.assertNotIn("implementation", draft)
        self.assertNotIn("disposition", draft)

    def test_multiple_fixture_types_need_review(self):
        pair = [(case(), {}), (dict(case("other"), config="public"), {})]
        self.assertEqual(links.propose(contract(), pair), (None, "multiple_fixtures"))

    def test_run_metadata_must_match(self):
        summary = dict(current_source_sha=SOURCE, current_binary_sha256=BINARY)
        for args in (("4"*40, BINARY), (SOURCE, "4"*64)):
            with self.assertRaises(ValueError):
                links.collect(summary, b"", Path("."), *args)

    def test_render_preserves_source_and_withholds_credit(self):
        row = contract()
        args = SimpleNamespace(scope=None, scope_receipt="1"*64, source_sha=SOURCE,
                               binary_sha256=BINARY, selector_receipt="2"*64)
        lock = dict(counts=dict(rest=1), plan_sha256="3"*64)
        with patch.object(links.inventory, "previous", return_value=[row]):
            files = links.render(args, lock, {ROUTE: [(case(), {"lines": [1, 2]})]}, {("rest", ROUTE)})
            for group in ({}, {"unregistered": [(case(), {})]}):
                with self.assertRaises(ValueError):
                    links.render(args, lock, group, {("rest", ROUTE)})
        self.assertEqual(row, contract())
        self.assertEqual(ledger.decode(files["sources.jsonl"])["source"], row["ce_source"])
        summary = ledger.decode(files["summary.json"])
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertIs(summary["approved"], False)
        self.assertEqual(summary["blocked_legs"], list(ledger.LEGS))

    def test_duplicate_case_in_another_report_is_rejected(self):
        item = dict(module="content", name="content.json", current=True, source_sha_declared=SOURCE,
                    binary_sha256=BINARY, driver_sha=SOURCE, sha256="d"*64)
        report = dict(current_source_sha=SOURCE, current_binary_sha256=BINARY, reports=[item, item])
        raw = b"".join(ledger.encode(r) for _, r in calls())
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / item["name"]).write_bytes(ledger.encode({"profile": [case()]}))
            with self.assertRaisesRegex(ValueError, "more than one"):
                links.collect(report, raw, Path(tmp), SOURCE, BINARY)


class DirectTests(unittest.TestCase):
    def setUp(self):
        self.route = "POST /projects/:id/(ref/:ref/)trigger/pipeline"
        self.jobs = "GET /projects/:id/pipelines/:pipeline_id/jobs"
        self.plan = [
            ["fire.A", "anonymous", self.route, 201],
            ["before.jobs", "reporter", self.jobs, 200],
            ["restart.verify", "owner", ROUTE, 200],
        ]
        self.steps = [dict(selector=s, role=r, route=k, expected_status=status)
                      for s, r, k, status in self.plan]
        self.rows = [(n, dict(selector=s, id=k, step="http", state="called", current=True))
                     for n, (s, _, k, _) in enumerate(self.plan, 10)]
        test_plan = ("W07", "before-runner", "private-ci", ledger.digest(ledger.encode(self.plan)))
        patcher = patch.dict(links.DIRECT, pipelines=test_plan)
        patcher.start()
        self.addCleanup(patcher.stop)

    def convert(self):
        return links.direct("pipelines", {"steps": self.steps}, self.rows)

    def test_namespace_credential_and_supplemental_route(self):
        profile, calls = self.convert()
        self.assertEqual(len(list(ledger.plan_steps(profile))), 2 * len(ledger.LEGS))
        self.assertEqual([x["case_id"] for x in profile], ["w07.fire.A", "w07.restart.verify"])
        self.assertEqual(profile[0]["role"], "trigger-token")
        self.assertEqual([x["steps"][0]["kind"] for x in profile], ["write", "readback"])
        self.assertEqual([lines for _, _, lines in links.complete(profile, calls)], [[10], [12]])
        self.assertEqual(self.rows[0][1]["selector"], "fire.A")

    def test_changed_request_or_missing_supplemental_step(self):
        first = self.steps[0]
        for key in ("selector", "role", "route", "expected_status"):
            self.steps[0] = dict(first, **{key: "changed"})
            with self.assertRaisesRegex(ValueError, "changed direct plan"):
                self.convert()
        self.steps[0] = first
        self.steps.pop(1)
        with self.assertRaisesRegex(ValueError, "changed direct plan"):
            self.convert()

    def test_substituted_route_or_missing_observation(self):
        self.rows[0][1]["id"] = self.jobs
        with self.assertRaisesRegex(ValueError, "changed direct binding"):
            self.convert()
        self.rows.pop()
        with self.assertRaisesRegex(ValueError, "incomplete direct index"):
            self.convert()

    def test_local_result_does_not_change_the_plan(self):
        self.steps[0].update(status=500, differences=["status"])
        self.rows[0][1]["state"] = "blocked"
        profile, calls = self.convert()
        self.assertEqual([route for route, _, _ in links.complete(profile, calls)], [ROUTE])

        plan = [["edit.readback", "owner", ROUTE, 200],
                ["null.put", "owner", "PUT /projects/:id", None],
                ["null.readback", "owner", ROUTE, 200],
                ["off.readback", "owner", ROUTE, 200]]
        pin = (*links.DIRECT["projects"][:3], ledger.digest(ledger.encode(plan)))
        rows = [(n, dict(selector=s, id=k, step="http", state="called", current=True))
                for n, (s, _, k, _) in enumerate(plan, 1)]
        for review in ({}, {"review": "unconfirmed-null-semantics"}, {"review": "approved"}):
            steps = [dict(selector=s, role=r, route=k, expected_status=c,
                          **(review if s.startswith("null.") else {})) for s, r, k, c in plan]
            with self.subTest(review=review), patch.dict(links.DIRECT, projects=pin):
                profile, indexed = links.direct("projects", {"steps": steps}, rows)
                self.assertEqual([c["case_id"] for c in profile], ["w02.edit.readback", "w02.off.readback"])
                self.assertEqual([c["steps"][0]["kind"] for c in profile], ["readback", "readback"])
                self.assertEqual([lines for _, _, lines in links.complete(profile, indexed)], [[1], [4]])
                self.assertEqual([r["state"] for _, r in rows], ["called"] * 4)
                with self.assertRaisesRegex(ValueError, "incomplete direct index"):
                    links.direct("projects", {"steps": steps}, rows[:1] + rows[3:])


class RunnerTests(unittest.TestCase):
    def test_protocol_actors_are_not_guest_reads(self):
        for route in ("POST /jobs/request", "POST /runners/verify"):
            self.assertEqual(links.runner_actor("anonymous", route), "runner-token")
        for route in ("GET /jobs/:id/artifacts", "POST /jobs/:id/artifacts",
                      "PATCH /jobs/:id/trace", "PUT /jobs/:id"):
            self.assertEqual(links.runner_actor("anonymous", route), "job-token")
        for role in ("owner", "reporter", "outsider"):
            self.assertEqual(links.runner_actor(role, "GET /projects/:id/jobs/:job_id/artifacts"), role)

    def test_unknown_credential_cannot_be_inferred(self):
        with self.assertRaisesRegex(ValueError, "unknown runner actor"):
            links.runner_actor("anonymous", "GET /unreviewed")
        with self.assertRaisesRegex(ValueError, "conflicting runner actor"):
            links.runner_actor("owner", "POST /jobs/request")

    def test_pipeline_is_owned_by_w07_and_claims_are_writes(self):
        plan = [["queued", "owner", "GET /projects/:id/pipelines/:pipeline_id", 200],
                ["busy", "anonymous", "POST /jobs/request", 204],
                ["running", "owner", "GET /projects/:id/jobs/:job_id", 200],
                ["recovered", "owner", "GET /projects/:id/jobs/:job_id", 200],
                ["recovered-prefix", "owner", "GET /projects/:id/jobs/:job_id/trace", 200]]
        data = dict(steps=[dict(selector=s, role=r, route=k, expected_status=c) for s, r, k, c in plan])
        calls = [(n, dict(selector=s, id=k, step="http")) for n, (s, _, k, _) in enumerate(plan, 1)]
        pin = (*links.DIRECT["runner"][:3], ledger.digest(ledger.encode(plan)))
        with patch.dict(links.DIRECT, runner=pin):
            profile, rows = links.direct("runner", data, calls)
        self.assertEqual([line for line, _ in rows], [2, 3, 4, 5])
        self.assertEqual([c["steps"][0]["kind"] for c in profile], ["write", "read", "readback", "readback"])
        self.assertEqual(profile[0]["role"], "runner-token")
        self.assertEqual(profile[0]["steps"], [dict(id="http", kind="write")])


class SnapshotTests(unittest.TestCase):
    def settings(self):
        plan = [[f"initial.get.application.settings.{n}", "GET /application/settings"]
                for n in (1, 7, 13, 48)] + [["initial.post.users.id.block.44", "POST /users/:id/block"]]
        data = dict(driver_sha=links.ADMIN_REV,
                    steps=[dict(selector=s, route=k, status=200) for s, k in plan])
        calls = [(n, dict(selector=s, id=k, step="http")) for n, (s, k) in enumerate(plan, 1)]
        return data, calls, ledger.digest(ledger.encode(plan))

    def test_reviewed_series_admin_snapshot(self):
        data, calls, digest = self.settings()
        data["driver_sha"] = links.ADMIN_SERIES_REV
        with patch.object(links, "ADMIN_PLAN", digest):
            profile, _ = links.admin_profile(data, calls)
        self.assertEqual(profile[1]["role"], "member")

    def test_extended_membership_does_not_infer_authority_from_fixture_names(self):
        plan = [["before", "maintainer", ROUTE, 404],
                ["null.put", "owner", "PUT /projects/:id", None],
                ["null.readback", "owner", ROUTE, 200],
                ["restart.after", "outsider", ROUTE, 200]]
        fingerprint = ledger.digest(ledger.encode(plan))
        data = dict(steps=[dict(selector=s, role=r, route=k, expected_status=status)
                           for s, r, k, status in plan])
        calls = [(n, dict(selector=s, id=k, step="http", current=True,
                          state="blocked" if s == "restart.after" else "called"))
                 for n, (s, _, k, _) in enumerate(plan, 1)]
        with patch.dict(links.W02_PLANS, {fingerprint: ("lifecycle", "mixed")}):
            profile, rows = links.direct("projects", data, calls)
            self.assertEqual([x["role"] for x in profile], ["fixture-maintainer", "fixture-outsider"])
            self.assertEqual({x["config"] for x in profile}, {"lifecycle"})
            self.assertEqual(len(list(links.complete(profile, rows))), 1)
            with self.assertRaisesRegex(ValueError, "changed direct plan"):
                links.direct("planning", data, calls)
            data["steps"][0]["role"] = "owner"
            with self.assertRaisesRegex(ValueError, "changed direct plan"):
                links.direct("projects", data, calls)

    def test_operator_role_comes_from_script_not_http_status(self):
        data, calls, digest = self.settings()
        with patch.object(links, "ADMIN_PLAN", digest):
            profile, _ = links.admin_profile(data, calls)
        self.assertEqual([x["role"] for x in profile],
                         ["operator-before-grant", "member", "instance-admin",
                          "operator-after-revocation", "instance-admin"])
        self.assertEqual([x["domain"] for x in profile], ["W11"]*4 + ["W01"])

    def test_settings_shape_revision_and_index_are_independent(self):
        for change in ("plan", "revision", "index"):
            data, calls, digest = self.settings()
            if change == "index":
                calls[1][1]["step"] = "restart"
            elif change == "revision":
                data["driver_sha"] = SOURCE
            else:
                data["steps"].reverse()
            with patch.object(links, "ADMIN_PLAN", digest), self.assertRaises(ValueError):
                links.admin_profile(data, calls)

    def wiki(self):
        data = dict(implementation_sha256=links.adapters.WIKI_SHA)
        rows = [dict(selector=selector, step=phase, id=route, state="called", current=True)
                for route, fields in links.adapters.WIKI.items() for selector in fields
                for phase in ("initial", "revised", "restart")]
        return data, list(enumerate(rows, 1))

    def test_wiki_roles_persist_across_all_three_phases(self):
        profile, indexed = links.wiki_profile(*self.wiki())
        self.assertEqual(len(list(links.complete(profile, indexed))), 9)
        self.assertEqual({case["role"] for case in profile}, {"reporter", "outsider", "anonymous"})
        self.assertEqual(sum(case["steps"][0]["kind"] == "write" for case in profile), 3)

    def test_previous_wiki_driver_keeps_its_bindings(self):
        data, rows = self.wiki()
        data["implementation_sha256"] = links.adapters.PREVIOUS_WIKI_SHA
        profile, indexed = links.wiki_profile(data, rows)
        self.assertEqual(len(list(links.complete(profile, indexed))), 9)

    def test_wiki_unobserved_denial_never_counts_as_called(self):
        data, rows = self.wiki()
        rows[0][1].update(state="blocked")
        profile, indexed = links.wiki_profile(data, rows)
        observed = list(links.complete(profile, indexed))
        self.assertEqual(len(observed), 8)
        self.assertNotIn(profile[0]["case_id"], {case["case_id"] for _, case, _ in observed})

    def test_wiki_skipped_substitution_and_driver_change(self):
        for change in ("unknown", "omitted", "substituted", "duplicate"):
            data, calls = self.wiki()
            if change == "unknown":
                data["implementation_sha256"] = BINARY
            elif change == "omitted":
                calls.pop()
            elif change == "substituted":
                calls[0][1]["id"] = ROUTE
            else:
                calls.append(calls[-1])
            with self.assertRaises(ValueError):
                links.wiki_profile(data, calls)


class ContributorTests(unittest.TestCase):
    def trace(self):
        domain, route = links.journey_scope.ROUTES["remove"]
        entry = dict(client="core", selector="restart.remove.43", role="owner",
                     domain=domain, id=route, response="success")
        return dict(current=True, driver_sha=SOURCE, observations=[entry],
                    comparison=dict(journey_only=[route]))

    def test_exact_core_observation_and_required_legs(self):
        data = self.trace()
        key = data["observations"][0]["id"]
        grouped, active = {}, set()
        links.supplement(data, BINARY, grouped, active)
        self.assertEqual(active, {("rest", key)})
        [(spec, proof)] = grouped[key]
        self.assertEqual(spec["steps"], [dict(id="http", kind="write")])
        self.assertEqual(spec["legs"], list(ledger.LEGS))
        self.assertEqual(proof["report_sha256"], BINARY)
        self.assertEqual(proof["observation"], 1)

    def test_current_overlap_does_not_vote_twice(self):
        data = self.trace()
        data["comparison"]["journey_only"] = []
        grouped, active = {}, set()
        links.supplement(data, BINARY, grouped, active)
        self.assertEqual((grouped, active), ({}, set()))

    def test_undisclosed_overlap_and_stale_build(self):
        data = self.trace()
        key = data["observations"][0]["id"]
        for grouped, active in (({key: []}, set()), ({}, {("rest", key)})):
            with self.assertRaisesRegex(ValueError, "overlapping"):
                links.supplement(data, BINARY, grouped, active)
        with self.assertRaisesRegex(ValueError, "historical"):
            links.supplement(dict(data, current=False), BINARY, {}, set())

    def test_browser_role_or_selector_substitution(self):
        for change in (dict(client="browser"), dict(role="reporter"), dict(response="access_denied"),
                       dict(domain="W04"), dict(selector="restart.related_mrs.43")):
            data = self.trace()
            data["observations"][0].update(change)
            with self.assertRaises(ValueError):
                links.supplement(data, BINARY, {}, set())


if __name__ == "__main__":
    unittest.main()
