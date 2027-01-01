"""Offline negative controls for pinned, per-example QA and schema evidence."""
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import replacement_report as paired
import native
import qa_catalog
import qa_report as qa
from run import PIN, REST_SCHEMAS, run as run_schemas


def declarations():
    # Use the pinned inventory for paths and IDs. No row in this test came from a live run.
    # RSpec reports the opening 'do' of each block, including after multiline arguments.
    blocks = {
        "create_issue_spec.rb": {"1:1:1": 25, "1:1:2": 38, "1:1:3": 61, "1:1:4:1": 79},
        "create_merge_request_spec.rb": {"1:1:1": 22, "1:1:2": 45},
        "push_over_http_spec.rb": {"1:1:1": 6, "1:1:2": 22},
    }
    rows = {}
    for key in qa.pinned_ids():
        path, _, index = key.removeprefix("./").partition("[")
        line = blocks.get(Path(path).name, {}).get(index.removesuffix("]"))
        rows[key] = {"id": key, "file": path, "line": line, "description": key,
                     "execution": {"ce": "unknown", "forge": "unknown"}, "lab_dry_run": "selected"}
    return rows


def sample(plan, suite="api", target="ce", status="passed"):
    results = [{"id": key, "full_description": key, "status": status if i == 0 else "passed"}
               for i, key in enumerate(plan[suite])]
    summary = {"example_count": len(results), "failure_count": int(status == "failed"),
               "pending_count": int(status in ("pending", "skipped")), "errors_outside_of_examples_count": 0}
    return {"results": results, "summary": summary, "upstream": PIN, "runner": qa_catalog.SUITE,
            "target": target, "mode": "upstream_qa", "specs": native.SUITES[suite][0],
            "exit": int(status == "failed"), "examples": [r["full_description"] for r in results],
            "rspec_json_sha256": "a" * 64}


class Evidence(unittest.TestCase):
    def setUp(self):
        self.rows = declarations()
        self.plan = qa.selection(self.rows)
        self.api = self.plan["api"]

    def verdicts(self, report, code=0):
        return qa.native_cases(report, "ce", "api", self.rows, self.api, code)

    def test_exact_pinned_selection(self):
        self.assertEqual(len(self.rows), 368)
        self.assertEqual(list(map(len, self.plan.values())), [2, 1, 1, 2, 2, 1])
        self.assertEqual(set(self.verdicts(sample(self.plan)).values()), {"passed"})

    def test_line_selectors_match_the_pinned_example_blocks(self):
        expected = {
            "issue-create": ["1:1:1"], "issue-edit-close": ["1:1:2", "1:1:3"],
            "issue-attachment": ["1:1:4:1"], "mr-create": ["1:1:1"],
            "mr-create-metadata": ["1:1:2"], "repository-browser": ["1:1:1:1", "1:1:1"],
        }
        plan = qa.selection(self.rows, expected)
        for suite, indices in expected.items():
            self.assertEqual([key.partition("[")[2].removesuffix("]") for key in plan[suite]], indices)
        issue = self.rows[plan["issue-create"][0]]
        self.assertFalse(qa_catalog.matches_selector(issue, native.ISSUE_SPEC + ":26"))

    def test_missing_dry_run_or_substituted_metadata(self):
        with tempfile.TemporaryDirectory() as output:
            root = Path(output)
            with self.assertRaises(FileNotFoundError):
                qa.declarations(root, None)
            for name in qa_catalog.DIRECTORIES:
                (root / f"{name}.metadata.json").write_text("[]")
            with self.assertRaises(ValueError):
                qa.declarations(root, None)

    def test_dry_run_matches_declarations_and_the_rspec_summary(self):
        with tempfile.TemporaryDirectory() as output:
            root = Path(output)
            for suite in qa_catalog.DIRECTORIES:
                specs = [{"id": f"./qa/specs/features/{suite}/fixture_spec.rb[1:{index}]",
                          "full_description": name, "declared_tags": []}
                         for index, name in enumerate(("active", "pending", "excluded"), 1)]
                dry = {"examples": [specs[0] | {"status": "passed"},
                                    specs[1] | {"status": "pending", "pending_message": "lab fixture"}],
                       "summary": {"example_count": 2, "failure_count": 0, "pending_count": 1,
                                   "errors_outside_of_examples_count": 0}}
                (root / f"{suite}.metadata.json").write_text(json.dumps(specs))
                (root / f"{suite}.json").write_text(json.dumps(dry))
            rows, _ = qa_catalog.examples(root, {}, {})
            self.assertCountEqual([row["lab_dry_run"] for row in rows.values()],
                                  ["selected", "pending", "excluded"] * len(qa_catalog.DIRECTORIES))
            pending = [row["selection_reason"] for row in rows.values() if row["lab_dry_run"] == "pending"]
            self.assertEqual(pending, ["lab fixture"] * len(qa_catalog.DIRECTORIES))
            path = root / "api.json"
            original = path.read_text()
            for change in (
                lambda d: d["examples"][0].update(full_description="unrelated"),
                lambda d: d["examples"][0].update(status="unknown"),
                lambda d: d["examples"][0].update(status="failed"),
                lambda d: d.pop("summary"),
                lambda d: d["summary"].update(example_count=1),
                lambda d: d["summary"].update(failure_count=1),
                lambda d: d["summary"].update(pending_count=True),
                lambda d: d["summary"].update(errors_outside_of_examples_count=1),
            ):
                changed = json.loads(original)
                change(changed)
                path.write_text(json.dumps(changed))
                with self.subTest(mutation=change), self.assertRaises(ValueError):
                    qa_catalog.examples(root, {}, {})

    def test_rejects_overlapping_suites(self):
        with self.assertRaisesRegex(ValueError, "overlap"):
            qa.selection(self.rows, ["issue-all", "issue-create"])

    def test_pending_skipped_and_failed_keep_other_examples(self):
        for status in ("pending", "skipped", "failed"):
            with self.subTest(status=status):
                report = sample(self.plan, status=status)
                self.assertEqual(self.verdicts(report, 1), {self.api[0]: status, self.api[1]: "passed"})

    def test_summary_without_json_cannot_grant_credit(self):
        for field in ("results", "summary", "rspec_json_sha256", "exit"):
            with self.subTest(missing=field), tempfile.TemporaryDirectory() as output:
                report = sample(self.plan)
                report.pop(field)
                report["rspec"] = ["2 examples, 0 failures"]
                self.assertEqual(set(self.verdicts(report).values()), {"setup_error"})
                fixture = Path(output) / "report.json"
                fixture.write_text(json.dumps(report))
                run, = qa_catalog.record_execution(self.rows, [("ce", fixture)])
                self.assertFalse(run["all_observed_passed"])
                self.assertTrue(all(row["execution"]["ce"] != "passed" for row in self.rows.values()))

    def test_duplicate_empty_or_substituted_result(self):
        for issue in ("duplicate", "absent", "revision", "side", "unknown", "no_start", "setup", "counts"):
            report = sample(self.plan)
            if issue == "duplicate":
                report["results"][1] = report["results"][0]
            if issue == "absent":
                report["results"] = []
            if issue == "revision":
                report["upstream"] = "0" * 40
            if issue == "side":
                report["target"] = "forge"
            if issue == "unknown":
                report["results"][0]["id"] = self.plan["browser"][0]
            if issue == "no_start":
                report["examples"] = []
            if issue == "setup":
                report["summary"]["errors_outside_of_examples_count"] = 1
            if issue == "counts":
                report["summary"]["example_count"] = 7
            with self.subTest(issue=issue):
                self.assertEqual(set(self.verdicts(report).values()), {"setup_error"})

    def test_rspec_skip_is_observed_by_id_instead_of_guessing_from_the_reason(self):
        examples = [{"id": key, "full_description": key, "status": "pending",
                     "pending_message": "skip SECRET", "exception": "SECRET"} for key in self.api]
        data = json.dumps({"examples": examples, "summary": {"example_count": 2}}).encode()
        flags = [{"id": self.api[1], "skipped": False}, {"id": self.api[0], "skipped": True}]
        parsed = native.rspec_json(data, json.dumps(flags).encode())
        self.assertEqual([row["status"] for row in parsed["results"]], ["skipped", "pending"])
        self.assertNotIn("SECRET", json.dumps(parsed))
        for invalid in ([], flags[:1], flags * 2, flags + [{"id": "unknown", "skipped": True}],
                        [flags[0], flags[1] | {"skipped": 1}]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                native.rspec_json(data, json.dumps(invalid).encode())

    def test_browser_failures_are_independent_and_redacted_even_after_cleanup_errors(self):
        keys = self.plan["issue-edit-close"]
        spec = keys[0].split("[")[0]
        examples = [{"id": key, "full_description": key, "status": "failed",
                     "exception": {"class": "RSpec::Core::MultipleExceptionError", "backtrace": []}} for key in keys]
        rows = [{"id": key, "class": kind, "has_frames": True, "multiple": True,
                 "backtrace": [f"{spec}:{line}:in secret", "secret"], "message": "secret"}
                for key, kind, line in zip(keys, ("QA::Runtime::User::InvalidCredentialsError", "secret"), (19, 67))]
        raw = json.dumps({"examples": examples, "summary": {}}).encode()

        def observed(events):
            lines = b"\n".join(json.dumps(event).encode() for event in events)
            data = native.rspec_json(raw, b"[]", "issue-edit-close", lines)
            self.assertNotIn("secret", json.dumps(data))
            self.assertEqual([x["status"] for x in data["results"]], ["failed", "failed"])
            return data["browser_failures"]

        record = observed(reversed(rows))
        self.assertEqual((record[keys[0]]["failure_step"], record[keys[0]]["failure_kind"]),
                         ("sign-in", "authentication"))
        self.assertEqual((record[keys[1]]["failure_step"], record[keys[1]]["failure_kind"]),
                         ("edit", "unknown"))
        for invalid in (rows * 2, rows[:1], [rows[0], rows[1] | {"id": "secret"}], ["secret"]):
            self.assertEqual(observed(invalid)[keys[0]]["failure_source"], "stock")

    def test_pending_observer_cannot_reclassify_a_pass_or_failure(self):
        for status in ("passed", "failed"):
            data = json.dumps({"examples": [{"id": "test", "full_description": "test", "status": status}],
                               "summary": {"example_count": 1}}).encode()
            self.assertEqual(native.rspec_json(data, b"[]")["results"][0]["status"], status)
            with self.assertRaises(ValueError):
                native.rspec_json(data, b'[{"id":"test","skipped":true}]')
        with self.assertRaises(ValueError):
            native.rspec_json(b'{"examples":[{"id":"test","full_description":"test","status":"skipped"}]}', b"[]")

    def test_server_tree_binds_the_checked_out_companion(self):
        git = paired.git
        server = git(paired.ROOT, "rev-parse", "HEAD")
        pin = git(paired.ROOT, "rev-parse", f"{server}:tools/ce")
        tree = git(paired.ROOT, "ls-tree", "-r", server, "--", *paired.SERVER_SOURCE)
        self.assertEqual([row for row in tree.splitlines() if row.endswith("\ttools/ce")],
                         [f"160000 commit {pin}\ttools/ce"])
        self.assertNotIn("interop", paired.SERVER_SOURCE)

        def checkout(path, *args):
            if path == paired.ROOT / "tools/ce":
                return {"rev-parse": actual, "status": changes}[args[0]]
            return git(path, *args)

        with patch.object(paired.ce_tools, "require"), patch.object(paired, "git", side_effect=checkout):
            actual, changes = pin, ""
            self.assertEqual(paired.verified_revision(), server)
            for actual, changes in ((server, ""), (pin, " M api/schemas.rb")):
                with self.assertRaises(SystemExit):
                    paired.verified_revision()

    def test_schema_id_and_candidate_are_required(self):
        candidate = {"revision": "b" * 40, "binary_sha256": "c" * 64, "run_id": "123a1", "ce_revision": PIN}
        rows = [{"schema": name, "errors": [], "http": 200} for name in REST_SCHEMAS]
        ce = {"checks": rows, "gitlab_ce": PIN, "target": "ce", "run_id": candidate["run_id"], "round": "A"}
        local = dict(ce, target="forge", forge=candidate["revision"], binary_sha256=candidate["binary_sha256"],
                     source_dirty=False)

        def outcomes(report, code=0):
            return qa.schema_cases(report, report["target"], candidate, "A", code)

        for report in (ce, local):
            self.assertEqual(list(outcomes(report).values()), ["passed"] * 14)
            for change in ({"run_id": "123a2"}, {"round": "B"}, {"gitlab_ce": "0" * 40}):
                with self.subTest(target=report["target"], change=change):
                    self.assertEqual(set(outcomes(report | change).values()), {"setup_error"})
            for field in ("round", "run_id"):
                self.assertEqual(set(outcomes({k: v for k, v in report.items() if k != field}).values()), {"setup_error"})
            for code in (False, 0.0, 1, 124):
                self.assertEqual(set(outcomes(report, code).values()), {"setup_error"})
        for invalid in (local | {"target": "ce"}, local | {"binary_sha256": "x" * 64},
                        local | {"source_dirty": True}, ce | {"target": "forge"}):
            self.assertEqual(set(outcomes(invalid).values()), {"setup_error"})
        for label, base, run_id, round_name in (("ce", None, None, None), ("forge", None, "123", None),
                                                 ("forge", "synthetic", "123", "A"), ("ce", "synthetic", "?", "A")):
            with self.assertRaises(SystemExit):
                run_schemas(SimpleNamespace(label=label, base=base, run_id=run_id, round=round_name))
        rows[0]["errors"] = ["bad value"]
        self.assertEqual(list(outcomes(local, 1).values()).count("passed"), 13)
        self.assertEqual(outcomes(local, 1)[rows[0]["schema"]], "failed")
        rows[-1] = rows[0]
        self.assertEqual(set(outcomes(local, 1).values()), {"setup_error"})

    def paired_browser(self, browser, observed):
        candidate = {"revision": "b" * 40, "binary_sha256": "c" * 64, "browser": browser,
                     "run_id": "123a1", "ce_revision": PIN}
        report = {"qa_plan": {"suites": self.plan, "declarations": self.rows},
                  "results": [], "candidate": candidate, "round": "B"}
        commands = {"ce": [], "forge": []}

        def synthetic(command, log, env, secrets):
            label = command[command.index("--label") + 1]
            directory = Path(command[command.index("--output") + 1])
            directory.mkdir(parents=True)
            log.write_text("synthetic log")
            identity = {"run_id": command[command.index("--run-id") + 1],
                        "round": command[command.index("--round") + 1]}
            if "--suite" in command:
                suite = command[command.index("--suite") + 1]
                commands[label].append((suite, env.get("QA_BROWSER")))
                data = sample(self.plan, suite, label)
                if label == "forge" and suite == "browser":
                    if observed is None:
                        return 0
                    data.update(observed)
                else:
                    data.update(identity, browser=browser)
            else:
                checks = [{"schema": key, "http": 200, "errors": []} for key in REST_SCHEMAS]
                data = {"target": label, "gitlab_ce": PIN, "checks": checks, **identity}
                if label == "forge":
                    data.update(forge=candidate["revision"], binary_sha256=candidate["binary_sha256"], source_dirty=False)
            (directory / "report.json").write_text(json.dumps(data))
            return 0

        qa_cases, schemas = {}, {}
        with tempfile.TemporaryDirectory() as output, patch.object(paired, "execute", synthetic), \
                patch.object(paired, "qa_target", return_value=nullcontext(("synthetic", {}, ()))), \
                patch("builtins.print"):
            args = SimpleNamespace(ce_base="synthetic", ce_qa_group="qa", ce_qa_group_visibility="private",
                                   upstream=Path(output), output=Path(output), performance=False)
            for label in qa.TARGETS:
                qa_cases[label], schemas[label] = paired.target_checks(args, label, {}, report, [])
        joined = qa.join(self.rows, self.plan, qa_cases, schemas)
        self.assertEqual(commands["ce"], commands["forge"])
        self.assertEqual(sum(r["covered"] for r in joined["schemas"].values()), 14)
        return joined["qa"], report["results"], commands["ce"]

    def test_paired_commands_require_matching_browser_run_and_round(self):
        run = {"run_id": "123a1", "round": "B"}
        for browser in ("chrome", "firefox"):
            expected = run | {"browser": browser}
            for observed in (None, run, run | {"browser": "chrome"}, run | {"browser": "firefox"},
                             run | {"browser": "other"}, expected | {"run_id": "123a2"}, expected | {"round": "A"},
                             {"browser": browser, "round": "B"}, {"browser": browser, "run_id": "123a1"}):
                with self.subTest(browser=browser, observed=observed):
                    cases, results, commands = self.paired_browser(browser, observed)
                    accepted = observed == expected
                    self.assertEqual(sum(r["covered"] for r in cases.values()), 9 if accepted else 8)
                    self.assertEqual(cases[self.plan["browser"][0]]["forge"], "passed" if accepted else "setup_error")
                    self.assertEqual(sum(r["status"] == "failed" for r in results), int(not accepted))
                    self.assertEqual(commands, [(suite, browser) for suite in self.plan])
        for run_id, round_name in (("123", None), (None, "A"), ("?", "A")):
            with self.assertRaises(SystemExit):
                native.main(SimpleNamespace(run_id=run_id, round=round_name, label="ce", base="synthetic"))

    def test_unknown_or_unselected_evidence_cannot_extend_the_plan(self):
        for key in ("unknown", next(k for k in self.rows if k not in sum(self.plan.values(), []))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                qa.join(self.rows, self.plan, {"ce": {key: "passed"}, "forge": {key: "passed"}}, {})
        joined = qa.join(self.rows, self.plan, {"ce": dict.fromkeys(self.api, "passed")}, {})
        self.assertFalse(any(row["covered"] for row in joined["qa"].values()))
        self.assertFalse(any(row["covered"] for row in joined["schemas"].values()))

    def test_unrecognized_catalog_example_invalidates_run(self):
        report = sample(self.plan)
        report["rspec"] = ["2 examples, 0 failures"]
        report["results"][0]["id"] = "unknown"
        with tempfile.TemporaryDirectory() as output:
            fixture = Path(output) / "report.json"
            fixture.write_text(json.dumps(report))
            qa_catalog.record_execution(self.rows, [("ce", fixture)])
        self.assertTrue(all(row["execution"]["ce"] != "passed" for row in self.rows.values()))

    def test_catalog_credits_only_the_selected_example_in_a_shared_spec(self):
        plan = qa.selection(self.rows, ("mr-create", "mr-create-metadata"))
        report = sample(plan, "mr-create-metadata")
        report["rspec"] = ["1 example, 0 failures"]
        observed, = plan["mr-create-metadata"]
        selected, = native.SUITES["mr-create"][0]
        actual, = native.SUITES["mr-create-metadata"][0]
        with tempfile.TemporaryDirectory() as output:
            fixture = Path(output) / "report.json"
            for selector, accepted in ((selected, False), ("./" + actual, True)):
                with self.subTest(selector=selector):
                    report["specs"] = [selector]
                    fixture.write_text(json.dumps(report))
                    evidence, = qa_catalog.record_execution(self.rows, [("ce", fixture)])
                    self.assertEqual(evidence["all_observed_passed"], accepted)
                    self.assertEqual(evidence["observed_ids"], [observed] if accepted else [])
                    self.assertEqual(self.rows[observed]["execution"]["ce"], "passed" if accepted else "unknown")

    def catalog(self, *runs):
        with tempfile.TemporaryDirectory() as output:
            root = Path(output)
            for name, suite in (("api", "api"), ("browser_ui", "browser")):
                report = sample(self.plan, suite)
                dry = {"examples": report["results"], "summary": report["summary"]}
                metadata = [row | {"declared_tags": []} for row in report["results"]]
                (root / f"{name}.json").write_text(json.dumps(dry))
                (root / f"{name}.metadata.json").write_text(json.dumps(metadata))
            args = SimpleNamespace(declarations=root, upstream=None, stock_settings=None,
                                   native_report=[], output=root / "catalog.json")
            for index, (side, suite, fields) in enumerate(runs):
                path = root / f"report-{index}.json"
                report = sample(self.plan, suite, side) | fields
                report["rspec"] = [f'{len(report["examples"])} examples, 0 failures']
                path.write_text(json.dumps(report))
                args.native_report.append((side, path))
            qa_catalog.main(args)
            return json.loads(args.output.read_text())

    def test_catalog_and_candidate_require_consistent_rspec_evidence(self):
        sample_run = sample(self.plan)
        self.assertEqual(set(self.verdicts(sample_run, False).values()), {"setup_error"})
        counts = sample_run["summary"]
        for fields in (
            {"summary": None}, {"summary": []}, {"summary": {}},
            {"summary": counts | {"example_count": 3}},
            {"summary": counts | {"failure_count": 1}},
            {"summary": counts | {"pending_count": False}},
            {"summary": counts | {"errors_outside_of_examples_count": 1}},
            {"exit": False}, {"exit": 0.0},
            {"rspec_json_sha256": None}, {"rspec_json_sha256": "f" * 63},
            {"rspec_json_sha256": int("1" * 64)},
        ):
            with self.subTest(fields=fields):
                data = self.catalog(("ce", "api", fields), ("forge", "api", {}))
                run, other = data["native_runs"]
                self.assertEqual(run["observed_ids"], self.api)
                self.assertFalse(run["all_observed_passed"])
                self.assertTrue(other["all_observed_passed"])
                self.assertEqual(data["counts"]["execution_passed"], {"ce": 0, "forge": 2})
                self.assertEqual(set(self.verdicts(sample_run | fields).values()), {"setup_error"})

    def test_invalid_qa_browser_is_rejected_before_checkout_or_execution(self):
        for value in ("", "FIREFOX", "edge", "chrome ", "unknown-value"):
            with self.subTest(value=value), patch.dict("os.environ", QA_BROWSER=value):
                with self.assertRaisesRegex(SystemExit, r"^QA_BROWSER must be chrome or firefox$"):
                    native.main(SimpleNamespace())
                with patch.object(paired.argparse.ArgumentParser, "parse_args", return_value=SimpleNamespace()), \
                        patch.object(paired, "git") as git, patch("sys.stderr"):
                    with self.assertRaises(SystemExit) as error:
                        paired.main()
                    self.assertEqual(error.exception.code, 2)
                    git.assert_not_called()

    def test_catalog_labels_ui_reports_independently_of_api_reports(self):
        for fields, client in (({}, "browser unspecified"), ({"browserName": "firefox"}, "browser unspecified"),
                               ({"browser": "chrome"}, "requested browser Chrome"),
                               ({"browser": "firefox"}, "requested browser Firefox")):
            with self.subTest(fields=fields):
                data = self.catalog(("ce", "api", {}), ("ce", "browser", fields), ("forge", "browser", fields))
                self.assertEqual(data["target_clients"]["browser_ui"], f"stock GitLab QA ({client})")
                self.assertEqual(data["counts"]["execution_passed"], {"ce": 3, "forge": 1})
                self.assertNotIn("requested_browser", data["native_runs"][0])
                for run in data["native_runs"][1:]:
                    self.assertEqual(run["requested_browser"], fields.get("browser"))
                    self.assertNotIn("browserName", run)

    def test_catalog_rejects_mixed_or_invalid_browser_reports(self):
        for fields in ({}, {"browser": "chrome"}, {"browser": None}, {"browser": "other"}, {"browser": ["firefox"]}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "browser"):
                self.catalog(("ce", "browser", {"browser": "firefox"}), ("forge", "browser", fields))

    def test_unrecognized_fixture_or_wrong_candidate_does_not_pass(self):
        candidate = {"revision": "b" * 40, "binary_sha256": "c" * 64}
        data = {"ce_upstream": PIN, "forge_binary_sha256": candidate["binary_sha256"],
                "fixture_revision": candidate["revision"], "differences": {}}
        self.assertFalse(paired.fixture_matches(data, candidate))
        values = {"projects": {"public": {"git": "test"}, "private": {"git": "private"}},
                  "groups": {"test": 1}, "private_group_outsider_http": 404, "private_ci_graph_outsider": None}
        data.update(ce={"values": values}, forge={"values": values})
        self.assertTrue(paired.fixture_matches(data, candidate))
        data["fixture_revision"] = "0" * 40
        self.assertFalse(paired.fixture_matches(data, candidate))

    def test_one_sided_and_unselected_cases_are_in_sorted_expansion(self):
        successful = dict.fromkeys(self.api, "passed")
        pairs = {"ce": successful, "forge": {self.api[0]: "passed", self.api[1]: "pending"}}
        result = qa.join(self.rows, self.plan, pairs, {"ce": {}, "forge": {}})
        self.assertEqual(result["qa"][self.api[1]], {"ce": "passed", "forge": "pending", "covered": False})
        self.assertEqual(result["qa"][self.plan["browser"][0]]["forge"], "setup_error")
        self.assertEqual(result["remaining_qa"], sorted(set(self.rows) - {self.api[0]}))
        self.assertFalse(any(row["covered"] for row in result["schemas"].values()))


if __name__ == "__main__":
    unittest.main()
