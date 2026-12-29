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
    kind = "workflow" if profile == "branch" else "created" if skip or profile in ("mr", "both") else "job_rules"
    attempt = dict(finished=True, result=kind, pipeline_id=9 if kind == "created" else None)
    runs = [dict(id=9 if source != "push" else 8, iid=8, project_id=row["pid"], source=source, sha=row["sha"],
                 status="pending", valid=True,
                 linked=True, jobs=1, ref="topic" if source == "push" else "refs/merge-requests/3/head")
            for source in expected]
    return row, dict(events=1, attempts=[attempt], idle=True, runs=runs), deepcopy(runs)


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
        self.assertEqual(len(report["cases"]), 8)
        self.assertEqual(events.verdict(report), "local_match")
        sources = {(row["profile"], row["skip"]): row["initial"]["sources"]
                   for row in report["cases"].values()}
        self.assertEqual(sources, {("default", False): ["push"], ("default", True): ["merge_request_event"],
                                   ("branch", False): ["push"], ("branch", True): [],
                                   ("mr", False): ["merge_request_event"], ("mr", True): ["merge_request_event"],
                                   ("both", False): ["push", "merge_request_event"],
                                   ("both", True): ["merge_request_event"]})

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
