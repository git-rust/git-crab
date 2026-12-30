"""Offline guards for MR selection, filtered outcomes, registration, and restart evidence."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rspec_mr_events as events


def fixture(profile="branch", skip=True):
    key, = [name for name, spec in events.CASES.items() if spec[:2] == (profile, skip)]
    expected = events.CASES[key][2]
    row = dict(id=key, profile=profile, skip=skip, pid=22, iid=3, sha="a" * 40,
               branch="topic", expected=expected, outcome="blocked")
    kind = "workflow" if profile == "branch" else "created" if events.family.MR in expected else "job_rules"
    attempt = dict(finished=True, result=kind, pipeline_id=9 if kind == "created" else None)
    runs = [dict(id=9 if source != "push" else 8, iid=8, project_id=row["pid"], source=source, sha=row["sha"],
                 status="failed" if profile == "invalid" else "pending", valid=profile != "invalid",
                 yaml_error=profile == "invalid", job_count=int(profile != "invalid"),
                 linked=True, jobs=int(profile != "invalid"), ref="topic" if source == "push" else "refs/merge-requests/3/head")
            for source in expected]
    sql = dict(events=1, attempts=[attempt], idle=True, runs=runs)
    if profile == "invalid":
        for run in runs:
            run["detail_matches"] = True
    return row, sql, deepcopy(runs)


def complete():
    report = dict(cases={}, options={key: {"available": True} for key in ("default", "enabled", "restart")})
    for key, (profile, skip, _) in events.CASES.items():
        row, sql, api = fixture(profile, skip)
        result = events.selected(row, sql, api)
        report["cases"][key] = dict(row, initial=result, restart=deepcopy(result),
                                   opening={"differences": []}, branch_control={"processed": True})
    return report


class Events(unittest.TestCase):
    def test_upstream_cases(self):
        report = complete()
        self.assertEqual(len(report["cases"]), 10)
        self.assertEqual(events.verdict(report), "local_match")
        sources = {(row["profile"], row["skip"]): row["initial"]["sources"]
                   for row in report["cases"].values()}
        self.assertEqual(sources, {("default", False): ["push"], ("default", True): ["merge_request_event"],
                                   ("branch", False): ["push"], ("branch", True): [],
                                   ("mr", False): ["merge_request_event"], ("mr", True): ["merge_request_event"],
                                   ("both", False): ["push", "merge_request_event"],
                                   ("both", True): ["merge_request_event"],
                                   ("invalid", False): ["push", "merge_request_event"],
                                   ("invalid", True): ["merge_request_event"]})

    def test_failed_branch_requires_matching_configuration_error_and_no_jobs(self):
        row, sql, api = fixture("invalid", False)
        row["base"] = row["sha"]
        db = dict(sql, runs=sql["runs"][:1], attempts=[])
        self.assertEqual(events.before_mr(row, db, api[:1])["count"], 1)
        for field, value in (("valid", True), ("jobs", 1), ("job_count", 1), ("yaml_error", False),
                             ("detail_matches", False), ("status", "pending"), ("linked", False)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                events.before_mr(row, db | {"runs": [db["runs"][0] | {field: value}]}, api[:1])
        for field, value in (("status", "pending"), ("iid", 66), ("sha", "b" * 40), ("project_id", 12)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                events.before_mr(row, db, [api[0] | {field: value}])

    def test_invalid_mr_without_pipeline_is_a_difference_not_a_success(self):
        for skip in (False, True):
            row, sql, api = fixture("invalid", skip)
            attempt = dict(finished=True, result="invalid_yaml", pipeline_id=None)
            sql.update(attempts=[attempt], runs=sql["runs"][:-1])
            check = events.selected(row, sql, api[:-1])
            self.assertEqual(check["differences"], ["decision", "sources"])
            self.assertEqual(check["decision"], "invalid_yaml")
            for change in (dict(result="other"), dict(pipeline_id=9), dict(finished=False)):
                with self.assertRaises(ValueError):
                    events.selected(row, sql | {"attempts": [attempt | change]}, api[:-1])
        row, sql, api = fixture("default", True)
        with self.assertRaises(ValueError):
            events.selected(row, sql | {"attempts": [attempt]}, api)

    def test_invalid_push_is_still_required_at_opening_even_when_skipping(self):
        row, sql, api = fixture("invalid", True)
        self.assertEqual(events.selected(row, sql, api, opening=True)["differences"], ["sources"])
        _, both, api = fixture("invalid", False)
        self.assertEqual(events.selected(row, both, api, opening=True)["differences"], [])
        self.assertEqual(events.selected(row, both, api)["differences"], ["sources"])

    def test_failed_runs_need_exact_error_and_api_identity(self):
        row, sql, api = fixture("invalid", True)
        run, = sql["runs"]
        for field, value in (("valid", True), ("jobs", 1), ("job_count", 1), ("yaml_error", False),
                             ("detail_matches", False), ("status", "pending")):
            self.assertIn("job", events.selected(row, sql | {"runs": [run | {field: value}]}, api)["differences"])
        detail = api[0] | {"yaml_errors": events.INVALID_CONFIG, "config_error": events.INVALID_CONFIG}
        with patch.object(events.local, "api", return_value=detail) as fetch:
            events.check_errors(None, "", row, sql)
            fetch.assert_called_once_with(None, "", "/projects/22/pipelines/9")
            self.assertTrue(run["detail_matches"])
            for field, value in (("config_error", None), ("yaml_errors", "different"), ("id", 10),
                                 ("source", "push"), ("ref", "main"), ("sha", "b" * 40)):
                fetch.return_value = detail | {field: value}
                events.check_errors(None, "", row, sql)
                self.assertFalse(run["detail_matches"])
                self.assertNotIn(events.INVALID_CONFIG, str(sql))

    def test_valid_controls_do_not_accept_surplus_jobs_or_false_error(self):
        row, sql, api = fixture("default", False)
        for change in (dict(job_count=2), dict(yaml_error=True)):
            self.assertEqual(events.selected(row, sql | {"runs": [sql["runs"][0] | change]}, api)["differences"],
                             ["job"])
        with patch.object(events.local, "api") as fetch:
            events.check_errors(None, "", row, sql)
            fetch.assert_not_called()

    def test_before_mr_requires_push_even_when_filtered(self):
        row, _, _ = fixture("mr", False)
        db = dict(events=1, attempts=[], runs=[], idle=True)
        self.assertEqual(events.before_mr(row, db, [])["count"], 0)
        with self.assertRaises(ValueError):
            events.before_mr(row, db | {"events": 0}, [])
        with self.assertRaises(ValueError):
            events.before_mr(row, db, [{"id": 9}])

    def test_initial_push_precedes_skip(self):
        row, sql, api = fixture("default")
        self.assertEqual(events.selected(row, sql, api, opening=True)["differences"], ["sources"])
        _, _, push = fixture("default", False)
        sql["runs"] += push
        self.assertEqual(events.selected(row, sql, api + push, opening=True)["differences"], [])
        self.assertIn("sources", events.selected(row, sql, api + push)["differences"])

    def test_zero_needs_processing_evidence(self):
        row, sql, api = fixture()
        for change in ({"events": 0}, {"events": 2}, {"idle": False}, {"attempts": []},
                       {"attempts": sql["attempts"] * 2}):
            with self.assertRaises(ValueError):
                events.selected(row, sql | change, api)
        for change in ({"finished": False}, {"result": "other"}, {"pipeline_id": 9}):
            with self.assertRaises(ValueError):
                events.selected(row, sql | {"attempts": [sql["attempts"][0] | change]}, api)

    def test_filtered_uses_exact_reason(self):
        row, sql, api = fixture()
        sql["attempts"][0]["result"] = "job_rules"
        self.assertEqual(events.selected(row, sql, api)["differences"], ["decision"])

    def test_replay_digest_covers_wire_order_and_fields_without_extra_payload(self):
        row, sql, api = fixture("both", False)
        seen = events.selected(row, sql, api)
        self.assertEqual(seen["rest_sha256"], events.list_digest(api))
        self.assertEqual(seen["pipeline_iids"], [run["iid"] for run in sql["runs"]])
        self.assertEqual(events.list_digest(api), events.list_digest([r | {"other": "private"} for r in api]))
        self.assertNotEqual(events.list_digest(api), events.list_digest(api[::-1]))
        for field in events.PIPELINE_FIELDS:
            self.assertNotEqual(events.list_digest(api), events.list_digest([api[0] | {field: None}, api[1]]))

    def test_wrong_links_and_extra_runs(self):
        row, sql, api = fixture("default")
        sql["attempts"][0]["pipeline_id"] = 10
        self.assertIn("mr_link", events.selected(row, sql, api)["differences"])
        for field, value, reason in (("linked", False, "ref"), ("jobs", 0, "job"),
                                     ("status", "failed", "job"), ("ref", "topic", "ref")):
            runs = [sql["runs"][0] | {field: value}]
            self.assertIn(reason, events.selected(row, sql | {"runs": runs}, api)["differences"])
        self.assertIn("sources", events.selected(row, sql | {"runs": sql["runs"] * 2}, api)["differences"])

    def test_missing_api_never_passes(self):
        row, sql, api = fixture("default", False)
        for seen in ([], api * 2, [api[0] | {"id": 13}], [api[0] | {"sha": "b" * 40}]):
            self.assertIn("rest", events.selected(row, sql, seen)["differences"])
        with self.assertRaises(ValueError):
            events.selected(row, sql, None)

    def test_setting_absent_blocks_without_claim(self):
        report = complete()
        for option in report["options"].values():
            option["available"] = False
        for row in report["cases"].values():
            if row["skip"]:
                del row["initial"], row["restart"]
        self.assertEqual(events.verdict(report), "difference")
        self.assertTrue(all(row["outcome"] == "blocked" for row in report["cases"].values()))

    def test_incomplete_or_changed_restart(self):
        report = complete()
        row = next(iter(report["cases"].values()))
        row["restart"]["pipeline_ids"] = [101]
        self.assertEqual(events.verdict(report), "difference")
        self.assertFalse(row["unchanged"])
        del row["restart"]
        with self.assertRaises(ValueError):
            events.verdict(report)
        del report["cases"][row["id"]]
        with self.assertRaises(ValueError):
            events.verdict(report)

    def test_origin_guard_precedes_git_push(self):
        unowned = events.local.Local("https://example.invalid", SimpleNamespace(poll=lambda: None))
        with patch.object(events.local.git_ops, "_local", return_value=b"a" * 40), \
                patch.object(events.local, "remote") as remote:
            with self.assertRaises(ValueError):
                events.git_push(unowned, "", events.Path.cwd(), "topic", "message")
            remote.assert_not_called()


if __name__ == "__main__":
    unittest.main()
