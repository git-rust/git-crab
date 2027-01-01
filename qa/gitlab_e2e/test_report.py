"""Offline reconciliation against the complete, pinned list of example IDs."""
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

if __package__:
    from .report import report, validate_record
else:
    from report import report, validate_record


PIN = Path(__file__).resolve().parents[2] / "tests/fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json"
IDS = json.loads(PIN.read_bytes())["qa"]
CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
CI_RUN = dict(reference=CE, run_id="123", run_attempt="2", github_sha="a" * 40)
LOCAL_RUN = dict(reference=CE, local_id="b" * 32)


def result(key, status="passed", **override):
    return dict(id=key, status=status, started=True, duration=0.125, stage="rspec",
                reason="" if status == "passed" else "assertion") | override


class Report(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inputs = self.root / "artifacts"
        self.inputs.mkdir()
        self.catalog = [dict(id=key, title="Example <script> | &", path=key.split("[")[0],
                             category="api" if "/api/" in key else "browser", services=["postgresql"],
                             scenario="Test::Instance::All", profile="ordinary", reason="") for key in IDS]

    def shard(self, name, records, **change):
        file = self.inputs / name / "result-1.json"
        file.parent.mkdir()
        file.write_text(json.dumps(dict(target="gitcrab", browser="chrome", seed=20261, shard=1,
                                        attempt=1, run=CI_RUN, records=records) | change))
        return file

    def render(self, code, selected=IDS, targets=("gitcrab",), retry=False, **options):
        self.out = self.root / f"report-{len(list(self.root.iterdir()))}"
        options.setdefault("shard_by_id", dict.fromkeys(set(selected).intersection(IDS), 1))
        self.assertEqual(report(self.catalog, selected, list(targets), self.inputs, self.out,
                                seed=20261, browser="chrome", retry_failed=retry, **options), code)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {"report.md", "summary.md", "report.json", "report.html", "junit.xml"})
        data = json.loads((self.out / "report.json").read_bytes())
        self.assertEqual(data["exit"], code)
        self.assertEqual([r["id"] for r in data["cases"]], IDS)
        return data

    def test_missing_shard_does_not_count_as_the_first_partition(self):
        path = self.shard("old", [result(IDS[0])])
        receipt = json.loads(path.read_bytes())
        del receipt["shard"]
        path.write_text(json.dumps(receipt))
        data = self.render(2, IDS[:1])
        first = data["cases"][0]["gitcrab"][0]
        self.assertEqual(first["status"], "not_run")
        self.assertNotIn("shard", first)
        self.assertEqual(data["problems"]["invalid_shard"], 1)

    def test_receipt_requires_a_positive_integer_shard(self):
        a, b = IDS[:2]
        self.shard("valid", [result(b)], shard=2)
        for i, number in enumerate((True, False, 1.0, "1", 0, -1, None, [], {})):
            with self.subTest(shard=number):
                path = self.shard(str(i), [result(a)], shard=number)
                data = self.render(2, IDS[:2], shard_by_id={a: 1, b: 2})
                self.assertEqual(data["problems"]["invalid_shard"], 1)
                self.assertEqual(data["cases"][0]["gitcrab"][0]["status"], "not_run")
                self.assertNotIn("shard", data["cases"][0]["gitcrab"][0])
                self.assertEqual(data["cases"][1]["gitcrab"], [result(b, shard=2)])
                path.unlink()

    def test_shard_plan_must_cover_exactly_the_selected_ids(self):
        a, b = IDS[:2]
        self.shard("valid", [result(a)])
        out = self.root / "bad"
        for plan in ({}, {a: 1, b: 2}, {b: 1}, {a: True}, {a: 1.0}, {a: 0}, {a: -1}):
            with self.subTest(plan=plan):
                self.assertEqual(report(self.catalog, [a], ["gitcrab"], self.inputs, out,
                                        seed=20261, browser="chrome", shard_by_id=plan), 2)
                self.assertFalse(out.exists())

    def test_exchanged_ids_are_rejected_without_discarding_their_neighbors(self):
        a, b, c, d = IDS[:4]
        self.shard("one", [result(b), result(c)])
        self.shard("two", [result(a), result(d)], shard=2)
        data = self.render(2, IDS[:4], shard_by_id={a: 1, b: 2, c: 1, d: 2})
        self.assertEqual(data["problems"]["shard_mismatch"], 2)
        self.assertEqual(data["totals"]["gitcrab"]["first"]["started"], 2)
        for row in data["cases"][:2]:
            self.assertEqual(row["gitcrab"][0]["status"], "not_run")
            self.assertNotIn("shard", row["gitcrab"][0])
        self.assertEqual(data["cases"][2]["gitcrab"], [result(c, shard=1)])
        self.assertEqual(data["cases"][3]["gitcrab"], [result(d, shard=2)])

    def test_retry_must_come_from_the_original_shard(self):
        a, b = IDS[:2]
        self.shard("one", [result(a, "failed")])
        self.shard("two", [result(b, "failed")], shard=2)
        self.shard("retry", [result(a), result(b)], shard=2, attempt=2)
        data = self.render(2, IDS[:2], retry=True, shard_by_id={a: 1, b: 2})
        self.assertEqual(data["problems"]["shard_mismatch"], 1)
        first, retry = data["cases"][0]["gitcrab"]
        self.assertEqual(first, result(a, "failed", shard=1))
        self.assertEqual(retry["status"], "not_run")
        self.assertNotIn("shard", retry)
        self.assertEqual(data["cases"][0]["flaky"], [])
        self.assertEqual(data["cases"][1]["gitcrab"], [result(b, "failed", shard=2), result(b, shard=2)])
        self.assertEqual(data["cases"][1]["flaky"], ["gitcrab"])
        self.assertEqual(data["flaky"], 1)

    def test_duplicate_shard_discards_both_files_even_for_disjoint_ids(self):
        a, b, c = IDS[:3]
        self.shard("other", [result(c)], shard=2)
        self.shard("ce", [result(a), result(b)], target="gitlab")
        self.shard("ce-other", [result(c)], shard=2, target="gitlab")
        for i, (first, last) in enumerate(((a, b), (b, a))):
            with self.subTest(first=first):
                left = self.shard(f"first-{i}", [result(first)])
                right = self.shard(f"last-{i}", [result(last)])
                data = self.render(2, IDS[:3], ("gitlab", "gitcrab"), shard_by_id={a: 1, b: 1, c: 2})
                self.assertEqual(data["problems"]["duplicate_shard"], 1)
                self.assertEqual(data["totals"]["gitlab"]["first"]["started"], 3)
                self.assertEqual(data["totals"]["gitcrab"]["first"]["started"], 1)
                self.assertEqual(data["comparisons"], {"infrastructure": 2, "both_passed": 1})
                for row in data["cases"][:2]:
                    self.assertNotIn("shard", row["gitcrab"][0])
                left.unlink()
                right.unlink()

    def test_duplicate_retry_preserves_first_attempt_and_other_retries(self):
        a, b = IDS[:2]
        self.shard("first", [result(a, "failed")])
        self.shard("second", [result(b, "failed")], shard=2)
        self.shard("retry-a", [result(a)], attempt=2)
        self.shard("retry-a-again", [result(a, "failed")], attempt=2)
        self.shard("retry-b", [result(b)], shard=2, attempt=2)
        data = self.render(2, IDS[:2], retry=True, shard_by_id={a: 1, b: 2})
        self.assertEqual(data["problems"]["duplicate_shard"], 1)
        self.assertEqual(data["problems"]["duplicate_record"], 1)
        self.assertEqual(data["cases"][0]["gitcrab"][0], result(a, "failed", shard=1))
        self.assertEqual(data["cases"][0]["gitcrab"][1]["status"], "not_run")
        self.assertNotIn("shard", data["cases"][0]["gitcrab"][1])
        self.assertEqual(data["cases"][1]["gitcrab"], [result(b, "failed", shard=2), result(b, shard=2)])
        self.assertEqual(data["flaky"], 1)

    def test_replay_requires_a_single_run_and_reference(self):
        self.shard("a", [result(IDS[0])], run=CI_RUN)
        for i, run in enumerate((CI_RUN, CI_RUN | {"run_id": "124"}, CI_RUN | {"run_attempt": "3"},
                                 CI_RUN | {"github_sha": "b" * 40}, LOCAL_RUN)):
            with self.subTest(run=run):
                other = self.shard(str(i + 1), [result(IDS[0])], target="gitlab", run=run)
                data = self.render(0 if run == CI_RUN else 2, IDS[:1], ("gitlab", "gitcrab"))
                if run == CI_RUN:
                    self.assertEqual(data["run"], CI_RUN)
                    self.assertEqual(data["comparisons"], {"both_passed": 1})
                else:
                    self.assertEqual(data["problems"]["run_mismatch"], 1)
                    self.assertEqual(data["comparisons"], {"infrastructure": 1})
                other.unlink()
        data = self.render(2, IDS[:1], expected_run=CI_RUN | {"run_attempt": "1"})
        self.assertEqual(data["totals"]["gitcrab"]["first"]["started"], 0)

    def test_local_retries_must_match_first_attempt(self):
        self.shard("first", [result(IDS[0], "failed")], run=LOCAL_RUN)
        self.shard("retry", [result(IDS[0])], run=LOCAL_RUN | {"local_id": "c" * 32}, attempt=2)
        data = self.render(2, IDS[:1], retry=True, expected_run=LOCAL_RUN)
        self.assertEqual(data["flaky"], 0)
        self.assertEqual(data["problems"], {"run_mismatch": 1, "missing_retry": 1})

    def test_missing_and_invalid_run_are_rejected_without_echoing_input(self):
        bad = (None, {}, LOCAL_RUN | {"local_id": "sensitive"}, CI_RUN | {"run_id": 123},
               CI_RUN | {"reference": "a" * 40}, CI_RUN | {"run_attempt": "0"},
               CI_RUN | {"github_sha": "ABC"}, CI_RUN | {"extra": "sensitive"})
        for i, run in enumerate(bad):
            with self.subTest(run=run):
                file = self.shard(str(i), [result(IDS[0])], run=run)
                if run is None:
                    shard = json.loads(file.read_bytes())
                    del shard["run"]
                    file.write_text(json.dumps(shard))
                data = self.render(2, IDS[:1])
                self.assertEqual(data["totals"]["gitcrab"]["first"]["started"], 0)
                self.assertNotIn("sensitive", json.dumps(data))
                file.unlink()

    def test_stage_prevents_attributing_setup_to_a_server(self):
        for stage in ("setup", "dependencies", "runner", "plan", "scenario", "browser", "teardown", "collect"):
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                validate_record(result(IDS[0], "failed", reason="exception", stage=stage), self.catalog[0])
        self.shard("ce", [result(IDS[0])], target="gitlab")
        self.shard("gc", [result(IDS[0], "failed", stage="example", reason="network_error")])
        data = self.render(1, IDS[:1], ("gitlab", "gitcrab"))
        self.assertEqual(data["comparisons"], {"gitcrab_failed": 1})

    def test_junit_collection_errors_do_not_create_extra_examples(self):
        problems = ["cleanup_failed", "teardown_timeout", "rspec_outside_examples"]
        self.shard("ok", [result(IDS[0])], problems=problems)
        data = self.render(2, IDS[:1])
        self.assertEqual(data["problems"], dict.fromkeys(problems, 1))
        root = ET.parse(self.out / "junit.xml").getroot()
        self.assertEqual((root.get("tests"), root.get("errors"), root.get("failures")), ("1", "3", "0"))
        self.assertEqual(len(root.findall(".//testcase")), 1)
        suite = root.find("./testsuite[@name='collection']")
        self.assertEqual((suite.get("tests"), suite.get("errors")), ("0", "3"))
        for code in problems:
            self.assertIn(code, suite.findtext("system-err"))

    def test_preflight_codes_belong_only_to_setup_errors(self):
        for stage, reason in (("dependencies", "bundle_unavailable"),
                              ("scenario", "invalid_arguments"),
                              ("setup", "authentication_failed")):
            with self.subTest(stage=stage):
                validate_record(result(IDS[0], "setup_error", started=False, stage=stage, reason=reason),
                                self.catalog[0])
                with self.assertRaises(ValueError):
                    validate_record(result(IDS[0], "failed", reason=reason), self.catalog[0])

    def test_all_368_and_escaped_output(self):
        self.shard("one", [result(k) for k in IDS[::2]])
        self.shard("two", [result(k) for k in IDS[1::2]], shard=2)
        data = self.render(0, shard_by_id={key: 1 + i % 2 for i, key in enumerate(IDS)})
        first = data["totals"]["gitcrab"]["first"]
        self.assertEqual((first["started"], first["statuses"]["passed"], first["seconds"]), (368, 368, 46))
        self.assertEqual(len(ET.parse(self.out / "junit.xml").findall(".//testcase")), 368)
        self.assertNotIn("<script>", (self.out / "report.html").read_text())
        self.assertIn(IDS[-1], (self.out / "report.md").read_text())

    def test_html_keeps_all_examples_without_script_and_escapes_filters(self):
        self.catalog[0].update(profile='smtp" <img>', reason="Requires <fixture> & mail")
        self.render(2, IDS[:1])
        html = (self.out / "report.html").read_text()
        self.assertEqual(html.count("<article "), 368)
        self.assertIn("Incomplete", html)
        self.assertIn("No examples started.", html)
        self.assertIn("missing_result · 1", html)
        for control in ("search", "profile", "comparison", "gaps"):
            self.assertIn(f'id="{control}"', html)
        self.assertNotIn("<img>", html)
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("<ol>", html)
        page, script = html.split('<script type="module">')
        for value in (IDS[-1], "Example &lt;script&gt; | &amp;", "smtp&quot; &lt;img&gt;",
                      "Requires &lt;fixture&gt; &amp; mail", "postgresql", "Test::Instance::All", "missing_result"):
            self.assertIn(value, page)
            self.assertNotIn(value, script)

    def test_html_ranks_only_first_failures_with_passing_ce(self):
        a, b, c, d, e = IDS[:5]
        self.shard("ce", [result(a), result(b), result(c), result(d, "failed")], target="gitlab")
        self.shard("gc", [result(a, "failed", reason="exception"), result(b, "failed"), result(c, "failed"),
                          result(d, "failed", reason="feature_flag_404"), result(e, "failed")])
        self.render(2, IDS[:5], ("gitlab", "gitcrab"))
        html = (self.out / "report.html").read_text()
        self.assertEqual(html.count('data-comparison="gitcrab_failed"'), 3)
        ranked = html.split("<ol>")[1].split("</ol>")[0]
        self.assertEqual(ranked, "<li>assertion · 2</li><li>exception · 1</li>")

    def test_first_results_survive_retry(self):
        a, b, c, d = IDS[:4]
        self.shard("gc", [result(a), result(b, "failed"), result(c, "failed"), result(d)])
        self.shard("ce", [result(a), result(b), result(c, "failed"), result(d, "failed")], target="gitlab")
        self.shard("retry-gc", [result(b), result(c, "failed")], attempt=2)
        self.shard("retry-ce", [result(c, "failed"), result(d, "failed")], target="gitlab", attempt=2)
        data = self.render(1, IDS[:4], ("gitlab", "gitcrab"), retry=True)
        self.assertEqual([r["comparison"] for r in data["cases"][:4]],
                         ["both_passed", "gitcrab_failed", "both_failed", "gitlab_failed"])
        self.assertEqual(data["cases"][1]["flaky"], ["gitcrab"])
        self.assertEqual(data["totals"]["gitcrab"]["first"]["reasons"], {"assertion": 2})
        self.assertEqual(data["totals"]["gitcrab"]["retry"]["statuses"]["passed"], 1)
        self.assertEqual(len(ET.parse(self.out / "junit.xml").findall(".//failure")), 7)
        html = (self.out / "report.html").read_text()
        self.assertIn("Flaky on gitcrab", html)
        self.assertIn("2. passed started=True", html)
        self.assertIn("<ol><li>assertion · 1</li></ol>", html)

    def test_missing_and_blocked_do_not_disappear(self):
        self.shard("missing", [result(IDS[0]), result(IDS[1], "blocked", started=False,
                                                      stage="setup", reason="unavailable_service")])
        data = self.render(2)
        first = data["totals"]["gitcrab"]["first"]
        self.assertEqual((sum(first["statuses"].values()), first["statuses"]["not_run"]), (368, 366))
        self.assertEqual(first["reasons"]["missing_result"], 366)
        self.assertEqual(first["started"], 1)
        self.assertEqual(data["cases"][1]["comparison"], "infrastructure")

    def test_incomplete_execution_fails(self):
        for status, reason in (("skipped", "upstream_skip"), ("pending", "upstream_pending"),
                               ("timeout", "timeout"), ("setup_error", "setup_failed")):
            with self.subTest(status=status):
                file = self.shard(status, [result(IDS[0], status, started=False, reason=reason)])
                self.render(2, IDS[:1])
                file.unlink()

    def test_invalid_record_never_reaches_artifacts(self):
        for override in (dict(started=1), dict(started=False), dict(duration=-1), dict(duration=float("nan")),
                         dict(stage="sensitive"), dict(reason="sensitive"), dict(exception="sensitive"),
                         dict(id=IDS[1]), dict(shard=1), dict(reason="upstream_skip"),
                         dict(status="failed", reason="upstream_skip"),
                         dict(status="pending", reason="assertion"), dict(status="failed", reason="missing_result")):
            with self.subTest(override=override), self.assertRaises(ValueError):
                validate_record(result(IDS[0], **override), self.catalog[0])
        self.shard("bad", [result(IDS[0], "failed", reason="sensitive")])
        self.render(2, IDS[:1])
        for path in self.out.iterdir():
            self.assertNotIn("sensitive", path.read_text())

    def test_duplicate_unexpected_or_wrong_run(self):
        self.shard("ok", [result(IDS[0])])
        for i, change in enumerate(({}, {"seed": True}, {"attempt": 2}, {"target": "gitlab"},
                                    {"browser": "firefox"}, {"seed": 42}, {"unexpected": True},
                                    {"records": [result(IDS[-1])]}, {"records": []})):
            with self.subTest(change=change):
                file = self.shard(str(i), **(dict(records=[result(IDS[0])]) | change))
                data = self.render(2, IDS[:1])
                if not change:
                    self.assertEqual(data["totals"]["gitcrab"]["first"]["statuses"]["passed"], 0)
                file.unlink()

    def test_missing_first_or_retry(self):
        self.shard("retry", [result(IDS[0])], attempt=2)
        self.shard("failed", [result(IDS[1], "failed")])
        self.render(2, IDS[:2], retry=True)

    def test_blocker_cannot_be_submitted_as_success(self):
        reason = "Requires a secondary Geo site."
        self.catalog[0]["reason"] = reason
        self.shard("contradiction", [result(IDS[0])])
        self.shard("expected", [result(IDS[0], "blocked", started=False, stage="plan", reason=reason)],
                   target="gitlab")
        data = self.render(2, IDS[:1], ("gitlab", "gitcrab"))
        self.assertEqual(data["totals"]["gitcrab"]["first"]["statuses"]["passed"], 0)
        self.assertEqual(data["totals"]["gitlab"]["first"]["reasons"], {reason: 1})

    def test_corrupt_or_duplicate_fields_do_not_hide_valid_sibling(self):
        self.shard("valid", [result(IDS[0])])
        self.shard("broken", [result(IDS[1])]).write_bytes(b"not JSON")
        duplicate = self.shard("duplicate", [result(IDS[2])])
        duplicate.write_text(duplicate.read_text().replace('{"id":', '{"id":"sensitive","id":'))
        data = self.render(2, IDS[:3])
        self.assertEqual(data["problems"], {"invalid_shard": 2, "missing_first": 2})
        self.assertEqual(data["totals"]["gitcrab"]["first"]["statuses"]["passed"], 1)

    def test_cleanup_error_after_start_and_known_gaps_are_counted(self):
        records = [result(k, "setup_error", stage="setup", started=False, reason="application_settings_422")
                   for k in IDS[:2]] + [result(IDS[2], "setup_error", stage="teardown", reason="cleanup_failed")]
        self.shard("failure", records)
        data = self.render(2, IDS[:3])
        first = data["totals"]["gitcrab"]["first"]
        self.assertEqual(first["started"], 1)
        self.assertEqual(list(first["reasons"].items()), [("application_settings_422", 2), ("cleanup_failed", 1)])

    def test_teardown_problems_do_not_overwrite_results_or_retries(self):
        a, b = IDS[:2]
        self.shard("gc", [result(a), result(b, "failed")], problems=["cleanup_failed"])
        self.shard("retry", [result(b)], attempt=2, problems=["teardown_timeout", "cleanup_failed"])
        self.shard("ce", [result(a), result(b)], target="gitlab")
        data = self.render(2, IDS[:2], ("gitlab", "gitcrab"), retry=True)
        self.assertEqual(data["problems"], {"cleanup_failed": 2, "teardown_timeout": 1})
        self.assertEqual(data["cases"][0]["comparison"], "both_passed")
        self.assertEqual(data["cases"][1]["comparison"], "gitcrab_failed")
        self.assertEqual(data["cases"][1]["gitcrab"], [result(b, "failed", shard=1), result(b, shard=1)])
        self.assertEqual(data["flaky"], 1)
        self.assertIn("cleanup_failed · 2", (self.out / "summary.md").read_text())

    def test_teardown_timeout_blocks_an_otherwise_green_run(self):
        self.shard("ok", [result(IDS[0])], problems=["teardown_timeout"])
        data = self.render(2, IDS[:1])
        self.assertEqual(data["problems"], {"teardown_timeout": 1})
        self.assertEqual(data["totals"]["gitcrab"]["first"]["statuses"]["passed"], 1)

    def test_rspec_outside_examples_blocks_success_without_changing_records(self):
        code = "rspec_outside_examples"
        self.shard("ok", [result(IDS[0])], problems=[code])
        data = self.render(2, IDS[:1])
        self.assertEqual(data["problems"], {code: 1})
        self.assertEqual(data["cases"][0]["gitcrab"], [result(IDS[0], shard=1)])
        for status in ("failed", "setup_error"):
            with self.subTest(status=status), self.assertRaises(ValueError):
                validate_record(result(IDS[0], status, reason=code), self.catalog[0])

    def test_reject_malformed_or_unrecognized_teardown_problems(self):
        for i, codes in enumerate((None, [], "cleanup_failed", {}, [[]], [3], ["cleanup_failed", "cleanup_failed"],
                                   ["rspec_outside_examples"] * 2, ["rspec_outside_examples", "sensitive"],
                                   ["cleanup_failed", "sensitive"])):
            with self.subTest(codes=codes):
                path = self.shard(str(i), [result(IDS[0])], problems=codes)
                data = self.render(2, IDS[:1])
                self.assertEqual(data["problems"], {"invalid_shard": 1, "missing_first": 1})
                self.assertNotIn("sensitive", (self.out / "report.json").read_text())
                path.unlink()

    def test_browser_session_is_infrastructure_even_if_ce_passes(self):
        error = result(IDS[0], "setup_error", stage="browser", reason="browser_session")
        self.shard("gc", [error])
        self.shard("ce", [result(IDS[0])], target="gitlab")
        data = self.render(2, IDS[:1], ("gitlab", "gitcrab"))
        self.assertEqual(data["comparisons"], {"infrastructure": 1})
        self.assertEqual(data["cases"][0]["gitcrab"], [error | {"shard": 1}])
        self.assertNotIn("<ol>", (self.out / "report.html").read_text())
        for override in ({"status": "failed"}, {"stage": "rspec"}):
            with self.assertRaises(ValueError):
                validate_record(error | override, self.catalog[0])

    def test_secondary_storage_blocker_only_applies_to_gitcrab_storage_examples(self):
        key = IDS[0]
        case = self.catalog[0]
        case.update(profile="repository_storage", services=["gitaly", "secondary_storage"])
        blocker = result(key, "blocked", started=False, stage="plan", reason="missing_secondary_storage")
        self.shard("gc", [blocker])
        self.shard("ce", [result(key)], target="gitlab")
        data = self.render(2, [key], ("gitlab", "gitcrab"))
        self.assertEqual(data["problems"], {})
        self.assertEqual(data["comparisons"], {"infrastructure": 1})
        self.assertEqual(data["cases"][0]["gitcrab"], [blocker | {"shard": 1}])
        self.assertEqual(data["cases"][0]["gitlab"], [result(key, shard=1)])
        for target, row, record in (("gitlab", case, blocker), ("gitcrab", case, result(key)),
                                    ("gitcrab", case | {"profile": "ordinary"}, blocker),
                                    ("gitcrab", case | {"reason": "Requires Praefect"}, blocker)):
            with self.subTest(target=target, row=row, record=record), self.assertRaises(ValueError):
                validate_record(record, row, target=target)

    def test_empty_selection_duplicate_ids_and_catalog_drift(self):
        for selected in ([], IDS[:1] * 2, ["unknown"]):
            self.render(2, selected)
        self.catalog[1] = self.catalog[0]
        self.assertEqual(report(self.catalog, IDS, ["gitcrab"], self.inputs, self.root / "bad",
                                seed=20261, browser="chrome", shard_by_id=dict.fromkeys(IDS, 1)), 2)
        self.catalog[1] = {}
        self.assertEqual(report(self.catalog, IDS, ["gitcrab"], self.inputs, self.root / "bad",
                                seed=20261, browser="chrome", shard_by_id=dict.fromkeys(IDS, 1)), 2)


if __name__ == "__main__":
    unittest.main()
