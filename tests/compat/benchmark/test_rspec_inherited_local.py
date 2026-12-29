"""Offline controls for the one-sided T01 inherited membership fixture."""
import base64
import unittest
from unittest.mock import patch

import rspec_inherited_local as runner


class InheritedLocal(unittest.TestCase):
    def setUp(self):
        self.mapping = runner.upstream.MAPPING
        self.names = {line: name for name, (line, *_) in self.mapping.items()}
        self.ids = {"parent": 3, "subgroup": 4}
        self.heads = {"parent": {"main": "a" * 40}, "subgroup": {"main": "b" * 40}}
        self.tokens = {role: role for role in runner.NAMES}
        self.report = dict(cases={}, main_unchanged=True, stable_refs=True)

    def simulate(self, denial=403):
        replies = []
        for name, (_, actor, kind) in self.mapping.items():
            group = runner.target(actor)
            project = dict(id=self.ids[group], visibility="public", default_branch="main",
                           path_with_namespace=runner.GROUPS[group] + "/sample")
            branch = dict(name="main", commit=dict(id=self.heads[group]["main"]))
            replies.extend([dict(status=200, body=project), dict(status=200, body=branch)] * 2)
            if actor == "parent":
                replies.append(dict(status=201, body={}))
                self.heads[group][runner.payload(name)[1]["branch"]] = "e" * 40
            else:
                message = runner.DENIAL if kind == "commit" else runner.FORBIDDEN
                replies.append(dict(status=denial, body=dict(message=message if denial == 403 else "Not found")))
        with patch.object(runner.client, "exchange", side_effect=replies) as mock:
            runner.perform(None, self.tokens, self.ids, self.heads, self.report)
        return mock.call_args_list

    def files(self):
        records = []
        for name, (_, actor, _) in self.mapping.items():
            if actor == "parent":
                _, data, path, text = runner.payload(name)
                encoded = base64.b64encode(text.encode()).decode()
                records.append(dict(status=200, body=dict(commit_id="e" * 40, file_path=path,
                                                          ref=data["branch"], encoding="base64", content=encoded)))
        return records

    def read(self, stage, records=None):
        with patch.object(runner.client, "exchange", side_effect=self.files() if records is None else records):
            runner.readback(None, self.tokens, self.ids, self.heads, self.report, stage)

    def test_requests_and_visibility_controls_use_same_actor(self):
        calls = self.simulate()
        self.assertEqual(len(calls), 20)
        branches = set()
        for index, line in enumerate((45, 61, 112, 123)):
            parent = index < 2
            actor = "parent" if parent else "subgroup"
            prefix = "/api/v4/projects/"
            numeric = prefix + ("4" if parent else "3")
            path = prefix + ("fixture%2Fnested%2Fsample" if parent else "fixture%2Fsample")
            branch = "/repository/branches/main"
            file = index % 2 == 0
            suffix = "files/QA%20Test%20-%20File%20name" if file else "commits"
            steps = calls[index * 5:index * 5 + 5]
            self.assertEqual([step.args[1] for step in steps], [actor] * 5)
            self.assertEqual([step.args[2] for step in steps],
                             [numeric, numeric + branch, path, path + branch, path + "/repository/" + suffix])
            self.assertEqual([len(step.args) for step in steps], [3, 3, 3, 3, 4])
            payload = steps[-1].args[-1]
            branches.add(payload["branch"])
            self.assertEqual(payload["start_branch"], "main")
            self.assertEqual(self.report["cases"][self.names[line]]["operation"], "file" if file else "commit")
            if file:
                self.assertEqual(payload["content"], "QA Test - File content")
            else:
                self.assertEqual(payload["actions"], [dict(action="create", file_path="test.txt", content="new file")])
        self.assertEqual(len(branches), 4)

    def test_full_fixture_only_reports_local_match(self):
        self.simulate()
        self.read("initial")
        self.read("restart")
        self.assertEqual(runner.verdict(self.report), "local_match")

    def test_readable_but_404_on_write_is_a_difference(self):
        self.simulate(404)
        self.read("initial")
        self.read("restart")
        self.assertEqual(runner.verdict(self.report), "difference")
        for line in (112, 123):
            row = self.report["cases"][self.names[line]]
            self.assertEqual(row["reason"], "not_found")
            self.assertIs(row["expectation"], False)
            self.assertIs(row["restart"], True)

    def test_403_requires_original_message_and_only_safe_reason_is_kept(self):
        short = dict(message=runner.FORBIDDEN)
        self.assertIs(runner.matches("subgroup", "file", 403, short), True)
        self.assertIs(runner.matches("subgroup", "commit", 403, short), False)
        self.assertIs(runner.matches("subgroup", "file", "403", short), False)
        self.assertIs(runner.matches("subgroup", "file", 403, {"message": []}), False)
        self.assertEqual(runner.reason(dict(status=403, body=dict(message="private response"))), "other")

    def test_reads_must_prove_public_project_and_git_head(self):
        for fault in ("visibility", "id", "path_with_namespace", "default_branch", "head"):
            with self.subTest(fault=fault):
                info = dict(id=3, visibility="public", path_with_namespace="fixture/sample", default_branch="main")
                branch = dict(name="main", commit=dict(id="a" * 40))
                if fault == "head":
                    branch["commit"]["id"] = "b" * 40
                else:
                    info[fault] = None
                replies = [dict(status=200, body=info), dict(status=200, body=branch)] * 2
                with patch.object(runner.client, "exchange", side_effect=replies):
                    checks = runner.reads(None, "subgroup", "parent", 3, "a" * 40)
                self.assertIs(checks["path"]["main" if fault == "head" else "public"], False)

    def test_rejects_changes_to_allowed_files_on_restart(self):
        self.simulate()
        self.read("initial")
        for field in ("commit_id", "file_path", "ref", "encoding", "content"):
            with self.subTest(field=field):
                records = self.files()
                records[1]["body"][field] = "changed"
                self.read("restart", records)
                self.assertEqual(runner.verdict(self.report), "difference")

    def test_denial_must_leave_no_branch(self):
        self.simulate()
        self.read("initial")
        self.heads["parent"][runner.payload(self.names[112])[1]["branch"]] = "f" * 40
        self.read("restart")
        self.assertEqual(runner.verdict(self.report), "difference")

    def test_difference_cannot_hide_missing_later_observations(self):
        self.simulate(404)
        self.read("initial")
        self.read("restart")
        last = self.report["cases"][self.names[123]]
        for obj, key in ((last, "reads"), (last, "restart"), (last["reads"]["path"], "main"),
                         (self.report, "stable_refs")):
            with self.subTest(key=key), patch.dict(obj), self.assertRaises((ValueError, KeyError)):
                del obj[key]
                runner.verdict(self.report)

    def test_invalid_observations_are_not_comparable(self):
        self.simulate()
        self.read("initial")
        self.read("restart")
        row = self.report["cases"][self.names[45]]
        for obj, key, value in ((row, "expected", 403), (row, "status", 201.0),
                                (row, "reason", "not_found"), (row, "initial", 1),
                                (row["reads"]["id"], "project_status", 200.0),
                                (row["reads"]["path"], "main", None),
                                (self.report, "stable_refs", "true")):
            with self.subTest(key=key), patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                runner.verdict(self.report)

    def test_earlier_failed_read_does_not_skip_the_second_path(self):
        self.simulate()
        self.read("initial")
        self.read("restart")
        checks = self.report["cases"][self.names[45]]["reads"]
        checks["id"]["main"] = False
        del checks["path"]["branch_status"]
        with self.assertRaises((KeyError, ValueError)):
            runner.verdict(self.report)

    def test_denial_flag_cannot_override_the_recorded_message(self):
        self.simulate()
        self.read("initial")
        self.read("restart")
        row = self.report["cases"][self.names[123]]
        for value in ("not_found", "forbidden", "unknown", None):
            with self.subTest(value=value), patch.dict(row, reason=value), self.assertRaises(ValueError):
                runner.verdict(self.report)

    def test_absence_or_change_cannot_pass(self):
        self.simulate()
        self.read("initial")
        with self.assertRaises(KeyError):
            runner.verdict(self.report)
        self.read("restart")
        case = self.report["cases"][self.names[123]]
        for obj, field in ((case["reads"]["id"], "main"), (case["reads"]["path"], "public"),
                           (case, "restart"), (case, "membership"), (self.report, "main_unchanged"),
                           (self.report, "stable_refs")):
            with self.subTest(field=field), patch.dict(obj, {field: False}):
                self.assertEqual(runner.verdict(self.report), "difference")
        del self.report["cases"][self.names[45]]
        with self.assertRaisesRegex(ValueError, "incomplete T01"):
            runner.verdict(self.report)
