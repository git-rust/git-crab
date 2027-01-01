"""Offline checks for a single upstream QA invocation and the RSpec event stream."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import runner
else:
    import runner


A = "./qa/specs/features/api/foo_spec.rb[1:1]"
B = "./qa/specs/features/api/foo_spec.rb[1:2]"
C = "./qa/specs/features/browser_ui/bar_spec.rb[1:1]"
URL = "http://gitlab.test"
SCENARIO = "Test::Integration::SMTP"


def completed(key, status="passed", reason=""):
    return [["start", key, time.time()], ["finish", key, status, 0.125, reason]]


class Runner(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.qa = self.root / "source/qa"
        self.qa.mkdir(parents=True)
        ruby = self.root / "ruby/bin/ruby"
        ruby.parent.mkdir(parents=True)
        ruby.write_text(f"#!{sys.executable}\n" + """
import json, os, sys, time
args = sys.argv[1:]
with open("command.json", "w") as command:
    json.dump([args, dict(os.environ)], command)
with open(args[args.index("--out") + 1], "w") as out:
    for event in json.loads(os.environ["EVENTS"]):
        print(json.dumps(event), file=out, flush=True)
if os.environ["HANG"]:
    time.sleep(20)
print(os.environ["STDOUT"], flush=True)
print(os.environ["STDERR"], file=sys.stderr)
sys.exit(int(os.environ["EXIT"]))
""")
        ruby.chmod(0o700)

    def invoke(self, ids, events, *, code=0, hang=False, scenario=SCENARIO, stderr="", stdout="", problems=None,
               profile="smtp", timeout=None):
        env = dict(STDOUT=stdout, STDERR=stderr, EVENTS=json.dumps(events), EXIT=str(code), HANG="yes" if hang else "",
                   SPEC_OPTS="--dry-run", RSPEC_OPTS="--fail-fast", QA_RSPEC_DRY_RUN="true",
                   QA_RSPEC_RETRIED="true", QA_RETRY_FAILED_SPECS="true", QA_RUN_IN_PARALLEL="true",
                   QA_RUNTIME_SCENARIO_ATTRIBUTES="{}", TEST_ENV_NUMBER="1", CI_NODE_TOTAL="4",
                   CI_PROJECT_NAME="ci", CI_JOB_NAME="job", QA_RUN_TYPE="ci",
                   GITLAB_PASSWORD="sentinel-password", PATH=os.environ["PATH"])
        return runner.run(self.root, URL, env, [dict(id=key, scenario=scenario, profile=profile) for key in ids],
                          seed=20261, timeout=timeout or (2 if hang else 10), problems=problems)

    def test_exact_native_ids_seed_and_clean_environment(self):
        rows = self.invoke([B, C], [["suite", 20261, 2, False], *completed(C), *completed(B),
                                    ["summary", 2, 0, 0]])
        self.assertEqual([row["id"] for row in rows], [B, C])
        self.assertTrue(all(row["status"] == "passed" and row["started"] for row in rows))
        args, env = json.loads((self.qa / "command.json").read_text())
        self.assertEqual(args[:6], [str(self.root / "ruby/bin/bundle"), "exec", "ruby", "bin/qa", SCENARIO, URL])
        self.assertEqual(args[6:9], ["--", B, C])
        self.assertEqual(args[args.index("--seed") + 1], "20261")
        self.assertEqual(Path(args[args.index("--require") + 1]).name, "events.rb")
        self.assertNotIn("--dry-run", args)
        self.assertNotIn("sentinel-password", str(args))
        self.assertEqual(env["BUNDLE_FROZEN"], "true")
        self.assertEqual(env["BUNDLE_PATH"], str(self.root / "gems"))
        self.assertEqual(env["NO_KNAPSACK"], "true")
        for key in ("QA_RSPEC_DRY_RUN", "SPEC_OPTS", "RSPEC_OPTS", "QA_RSPEC_RETRIED",
                    "QA_RUNTIME_SCENARIO_ATTRIBUTES", "TEST_ENV_NUMBER", "CI_PROJECT_NAME", "CI_JOB_NAME", "QA_RUN_TYPE"):
            self.assertNotIn(key, env)
        for key in ("QA_RETRY_FAILED_SPECS", "QA_RUN_IN_PARALLEL"):
            self.assertNotEqual(env.get(key), "true")

    def test_normal_failed_run_preserves_other_results(self):
        rows = self.invoke([A, B, C], [["suite", 20261, 3, False], *completed(B, "skipped", "upstream_skip"),
                          *completed(C, "pending", "upstream_pending"), *completed(A, "failed", "assertion"),
                          ["summary", 3, 1, 0]], code=1, scenario="Test::Integration::Integrations")
        self.assertEqual([r["status"] for r in rows], ["failed", "skipped", "pending"])
        self.assertEqual(rows[0]["duration"], 0.125)

    def test_exception_log_contains_only_selected_id_class_and_verified_frame(self):
        path = "qa/qa/support/example.rb"
        source = self.root / "source" / path
        source.parent.mkdir(parents=True)
        source.write_text("secret-source\nline-two\n")
        source.with_name("secret.rb").write_text("private untracked source")
        link = source.with_name("link.rb")
        link.symlink_to(source)
        page_error = "QA::Page::Validatable::PageValidationError"
        frames = (
            ([page_error, path, 2], f"{page_error} {path}:2"),
            (["RuntimeError", path, 2], f"RuntimeError {path}:2"),
            (["Unknown::secret", path, 1], f"unknown {path}:1"),
            (["KeyError", path, 3], "KeyError"),
            (["KeyError", "qa/qa/support/link.rb", 1], "KeyError"),
            (["KeyError", "qa/qa/support/missing.rb", 1], "KeyError"),
            (["KeyError", "qa/qa/support/secret.rb", 1], "KeyError"),
            (["secret", "../secret.rb", 1], None),
        )
        pinned = {path, "qa/qa/support/link.rb", "qa/qa/support/missing.rb"}
        with patch.object(runner, "_pinned_files", return_value=pinned):
            for detail, expected in frames:
                with self.subTest(detail=detail), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    events = completed(A, "failed", "exception")
                    events[-1].append(detail)
                    row, = self.invoke([A], [["suite", 20261, 1, False], *events, ["summary", 1, 1, 0]],
                                       code=1, stdout="secret-stdout", stderr="secret-stderr")
                    self.assertEqual(row, dict(id=A, status="failed", stage="example", reason="exception",
                                               duration=0.125, started=True))
                    self.assertEqual(out.getvalue(), "")
                    self.assertEqual(err.getvalue(), f"QA exception {A} {expected}\n" if expected else "")

    def test_browser_session_counts_as_rspec_failure_but_reports_setup(self):
        rows = self.invoke([A, B], [["suite", 20261, 2, False], *completed(A, "failed", "browser_session"),
                                    *completed(B), ["summary", 2, 1, 0]], code=1)
        self.assertEqual(rows[0], dict(id=A, status="setup_error", started=True, duration=0.125,
                                       stage="browser", reason="browser_session"))
        self.assertEqual(rows[1]["status"], "passed")

    def test_teardown_problems_preserve_finished_results(self):
        events = [["suite", 20261, 2, False], *completed(A), *completed(B, "failed", "assertion")]
        outside = "rspec_outside_examples"
        for trailer, hang, expected, diagnostic in (
            ([["summary", 2, 1, 1]], False, [outside], ""),
            ([], True, ["teardown_timeout"], ""),
            ([["summary", 2, 1, 2]], True, [outside, "teardown_timeout"], ""),
            ([["summary", 2, 1, 1, ["after_suite", "http_404"]]], False, [outside],
             "rspec_outside_examples after_suite http_404\n"),
            ([["summary", 2, 1, 1, ["after_context", "network_error"]]], True, [outside, "teardown_timeout"],
             "rspec_outside_examples after_context network_error\n"),
        ):
            with self.subTest(trailer=trailer), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                problems = []
                rows = self.invoke([A, B], events + trailer, code=1, hang=hang, problems=problems,
                                   stdout="secret-body", stderr="secret-message")
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(err.getvalue(), diagnostic)
                self.assertEqual(problems, expected)
                self.assertEqual([(r["status"], r["reason"]) for r in rows], [("passed", ""), ("failed", "assertion")])

    def test_unconfirmed_hook_diagnostics_are_rejected_without_output(self):
        pair = ["after_suite", "http_404"]
        valid = ["summary", 1, 0, 1, pair]
        for trailer in (
            [["summary", 1, 0, 1, ["before_suite", "http_404"]]],
            [["summary", 1, 0, 1, ["after_context", "sentinel-password"]]],
            [["summary", 1, 0, 1, ["after_context", "authentication_failed"]]],
            [["summary", 1, 0, 1, [*pair, "private-file"]]],
            [["summary", 1, 0, 1, ["after_suite"]]],
            [["summary", 1, 0, 1, ["after_suite", ["http_404"]]]],
            [["summary", 1, 0, 1, pair, pair]],
            [["summary", 1, 0, 0, pair]],
            [["summary", 1, 0, 2, pair]],
            [["summary", 1, 0, True, pair]],
            [["summary", 0, 0, 1, pair]],
            [["summary", 2, 0, 1, pair]],
            [["summary", 1, 1, 1, pair]],
            [["start", B, time.time()], valid],
            [valid, valid],
        ):
            with self.subTest(trailer=trailer), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                problems = []
                row, _ = self.invoke([A, B], [["suite", 20261, 1, False], *completed(A), *trailer],
                                     code=1, problems=problems, stdout="secret-body", stderr="secret-message")
                self.assertEqual((row["status"], row["reason"]), ("setup_error", "invalid_result"))
                self.assertEqual(problems, [])
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_outside_errors_keep_row_reason_for_incomplete_or_unreported_results(self):
        for ids, problems in (([A, B], []), ([A], None)):
            with self.subTest(ids=ids):
                events = [["suite", 20261, len(ids), False], *completed(A), ["summary", 1, 0, 1]]
                rows = self.invoke(ids, events, code=1, problems=problems)
                self.assertFalse(problems)
                self.assertEqual([(r["status"], r["stage"], r["reason"]) for r in rows],
                                 [("setup_error", "teardown", "cleanup_failed")] * len(ids))

    def test_teardown_timeout_without_separate_reporting_still_fails(self):
        row, = self.invoke([A], [["suite", 20261, 1, False], *completed(A)], hang=True)
        self.assertEqual((row["status"], row["started"]), ("timeout", True))

    def test_incomplete_or_conflicting_summary_is_not_a_teardown_problem(self):
        for trailer in (["summary", 1, 1, 1], ["summary", 0, 0, 1]):
            with self.subTest(trailer=trailer):
                problems = []
                row, = self.invoke([A], [["suite", 20261, 1, False], *completed(A), trailer], code=1, problems=problems)
                self.assertEqual(problems, [])
                self.assertEqual(row["status"], "setup_error")

    def test_exit_between_deadline_and_process_group_kill_remains_timeout(self):
        def late_exit(process, deadline, trace):
            process.wait(timeout=deadline - time.monotonic())
            raise subprocess.TimeoutExpired(process.args, 0)

        with patch.object(runner, "_wait", side_effect=late_exit), patch.object(os, "killpg", side_effect=ProcessLookupError):
            row, = self.invoke([A], [["suite", 20261, 1, False], ["start", A, time.time()]])
        self.assertEqual((row["status"], row["started"]), ("timeout", True))

    def test_timeout_preserves_finished_started_and_unreached(self):
        with patch.object(runner, "EXAMPLE_TIMEOUT", 0.1):
            rows = self.invoke([A, B, C], [["suite", 20261, 3, False], *completed(A),
                                          ["start", B, time.time()]], hang=True)
        self.assertEqual([(r["status"], r["started"]) for r in rows],
                         [("passed", True), ("timeout", True), ("not_run", False)])
        self.assertGreater(rows[1]["duration"], 0)

    def test_ordinary_timeout_resumes_only_unreached_ids_after_stdout_closes(self):
        ruby = self.root / "ruby/bin/ruby"
        ruby.write_text(f"#!{sys.executable}\n" + """
import json, os, sys, time
args = sys.argv
ids = args[args.index("--") + 1:args.index("--seed")]
seed = int(args[args.index("--seed") + 1])
with open("calls", "a") as calls:
    print(json.dumps([ids, seed, args[args.index("--") - 1]]), file=calls)
with open(args[args.index("--out") + 1], "w") as out:
    if len(ids) == 1:
        events = [["suite", seed, 1, False], ["start", ids[0], time.time()],
                  ["finish", ids[0], "passed", 0.1, ""], ["summary", 1, 0, 0]]
    else:
        events = json.loads(os.environ["EVENTS"])
    for event in events:
        print(json.dumps(event), file=out)
    if len(ids) > 1:
        out.write('["finish",')
        out.flush()
        os.close(1)
        os.close(2)
        time.sleep(20)
""")
        skipped = "./qa/specs/features/api/foo_spec.rb[1:3]"
        events = [["suite", 20261, 4, False], *completed(A, "failed", "assertion"),
                  ["excluded", skipped, time.time()], ["finish", skipped, "skipped", 0.0, "upstream_skip"],
                  ["start", B, time.time()]]
        ids = [A, B, C, skipped]
        with patch.object(runner, "EXAMPLE_TIMEOUT", 0.1), patch.object(runner, "_wait", wraps=runner._wait) as waits:
            rows = self.invoke(ids, events, scenario="Test::Instance::All", profile="ordinary", timeout=6)
        self.assertEqual([(r["status"], r["started"]) for r in rows],
                         [("failed", True), ("timeout", True), ("passed", True), ("skipped", False)])
        self.assertEqual([json.loads(line) for line in (self.qa / "calls").read_text().splitlines()],
                         [[ids, 20261, URL], [[C], 20261, URL]])
        self.assertEqual(waits.call_args_list[0].args[1], waits.call_args_list[1].args[1])

    def ordinary_timeout(self, ids, events, *, expired=False, problems=None):
        calls = []
        now = 0.0

        def wait(process, deadline, trace):
            nonlocal now
            args = process.args
            selected = args[args.index("--") + 1:args.index("--seed")]
            calls.append((selected, deadline))
            self.assertEqual(process.wait(timeout=5), 0)
            if len(calls) == 1:
                now = deadline if expired else 300.0
                raise subprocess.TimeoutExpired(args, now)
            self.assertEqual(len(calls), 2)
            # The resumed invocation succeeds for exactly the requested examples.
            results = [["suite", 20261, len(selected), False]]
            for key in selected:
                results.extend(completed(key))
            results.append(["summary", len(selected), 0, 0])
            trace.seek(0)
            trace.truncate()
            trace.writelines(json.dumps(event).encode() + b"\n" for event in results)
            return 0, None

        clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now)
        with (patch.object(runner, "time", clock), patch.object(runner, "_wait", wait),
              patch.object(os, "killpg", side_effect=ProcessLookupError)):
            rows = self.invoke(ids, events, scenario="Test::Instance::All", profile="ordinary",
                               timeout=3600, problems=problems)
        return rows, calls

    def test_ordinary_timeout_resumes_only_missing_ids_after_context_setup_errors(self):
        ids = [f"./qa/specs/features/api/foo_spec.rb[1:{n}]" for n in range(1, 14)]
        events = [["suite", 20261, 13, False], *completed(ids[0])]
        for key in ids[1:3]:
            events.extend([["excluded", key, 0], ["finish", key, "failed", 0.125, "exception"]])
        events.append(["start", ids[3], 0])
        rows, calls = self.ordinary_timeout(ids, events)
        self.assertEqual(calls, [(ids, 3600), (ids[4:], 3600)])
        self.assertEqual([row["id"] for row in rows], ids)
        self.assertEqual([(r["status"], r["started"], r["stage"], r["reason"]) for r in rows], [
            ("passed", True, "example", ""),
            ("setup_error", False, "setup", "setup_failed"),
            ("setup_error", False, "setup", "setup_failed"),
            ("timeout", True, "runner", "timeout"),
            *([("passed", True, "example", "")] * 9),
        ])
        self.assertEqual(rows[3]["duration"], 300)

    def test_ordinary_timeout_requires_confirmed_selection_and_time_to_resume(self):
        start = ["start", B, 0]
        for label, count, events, options in (
            ("browser", 3, [*completed(A, "failed", "browser_session"), start], {}),
            ("excluded_browser", 3, [["excluded", A, 0], ["finish", A, "failed", 0.1, "browser_session"], start], {}),
            ("shard", 3, [start], {"problems": ["rspec_outside_examples"]}),
            ("selection", 2, [start], {}),
            ("multiple_active", 3, [["start", A, 0], start], {}),
            ("summary", 3, [start, ["summary", 0, 0, 1]], {}),
            ("deadline", 3, [start], {"expired": True}),
        ):
            with self.subTest(label=label):
                _, calls = self.ordinary_timeout([A, B, C], [["suite", 20261, count, False], *events], **options)
                self.assertEqual(calls, [([A, B, C], 3600)])

    def test_fragmented_finish_clears_only_the_example_limit(self):
        now = 0

        def tick(readers, writers, errors, seconds):
            nonlocal now
            now += seconds
            return [], [], []

        trace = Mock()
        trace.read.side_effect = [b'["start","a",0]\n', b'["fin', b'ish","a","passed",1,""]\n',
                                  b'["excluded","b",1]\n', b"", b"", b""]
        process = SimpleNamespace(args=[], stdout=None)
        with (patch.object(runner, "EXAMPLE_TIMEOUT", 1), patch.object(runner.select, "select", tick),
              patch.object(runner.time, "monotonic", lambda: now), self.assertRaises(subprocess.TimeoutExpired)):
            runner._wait(process, 3, trace)
        self.assertEqual(now, 3)

    def test_filtered_id_and_setup_failure(self):
        rows = self.invoke([A, B], [["suite", 20261, 1, False], *completed(B), ["summary", 1, 0, 0]])
        self.assertEqual((rows[0]["status"], rows[0]["started"]), ("not_run", False))
        self.assertEqual(rows[1]["status"], "passed")
        for events in ([], [["suite", 20261, 1, False], ["summary", 0, 0, 1]]):
            row, = self.invoke([A], events, code=1)
            self.assertEqual((row["status"], row["started"]), ("setup_error", False))

    def test_before_suite_failure_applies_only_confirmed_codes_to_unstarted_examples(self):
        for reason, stage in (("application_settings_422", "setup"), ("feature_flag_404", "setup"),
                              ("feature_flag_rejected", "setup"), ("missing_notification", "setup"),
                              ("http_404", "setup"), ("browser_session", "browser"),
                              ("authentication_failed", "setup")):
            with self.subTest(reason=reason):
                rows = self.invoke([A, B], [["suite", 20261, 2, False], ["summary", 0, 0, 1, reason]], code=1)
                self.assertEqual([(r["status"], r["started"], r["stage"], r["reason"]) for r in rows],
                                 [("setup_error", False, stage, reason)] * 2)

    def test_reject_unverified_before_suite_diagnostics(self):
        for events in (
            [["summary", 0, 0, 1, "sentinel-password"]],
            [["summary", 0, 0, 0, "http_404"]],
            [*completed(A), ["summary", 1, 0, 1, "http_404"]],
        ):
            with self.subTest(events=events):
                problems = []
                row, = self.invoke([A], [["suite", 20261, 1, False], *events], code=1, problems=problems)
                self.assertEqual((row["status"], row["reason"]), ("setup_error", "invalid_result"))
                self.assertEqual(problems, [])

    def test_diagnose_startup_only_by_known_markers(self):
        for marker, stage, reason in (
            ("Bundler::GemNotFound", "dependencies", "bundle_unavailable"),
            ("OptionParser::InvalidOption", "scenario", "invalid_arguments"),
            ("QA::Runtime::User::InvalidCredentialsError", "setup", "authentication_failed"),
            ("Errno::ECONNREFUSED", "setup", "unavailable_service"),
            ("Selenium::WebDriver::Error::SessionNotCreatedError", "browser", "setup_failed"),
            ("Failed at 404", "scenario", "setup_failed"),
        ):
            with self.subTest(marker=marker):
                row, = self.invoke([A], [], code=1, stderr=f"({marker}) sentinel-password")
                self.assertEqual((row["stage"], row["reason"]), (stage, reason))
                self.assertNotIn("sentinel-password", str(row))

    def test_startup_error_on_stdout_without_events(self):
        row, = self.invoke([A], [], code=1, stdout="x" * 65530 + "\n  Bundler::GemNotFound:\nsecret-body")
        self.assertEqual((row["stage"], row["reason"]), ("dependencies", "bundle_unavailable"))
        self.assertNotIn("secret-body", str(row))
        row, = self.invoke([A], [], code=1, stdout="OtherBundler::GemNotFound: unrelated")
        self.assertEqual(row["reason"], "setup_failed")
        row, = self.invoke([A], [], code=0, stdout="unknown")
        self.assertEqual((row["stage"], row["reason"]), ("collect", "invalid_result"))

    def test_formatter_only_exports_known_failure_codes(self):
        fixture = """
module RSpec
  def self.current_scope; :before_suite_hook; end
  module Core
    module Formatters
      def self.register(*events); end
    end
  end
end
require ARGV.fetch(0)
puts JSON.generate(GitCrabEvents::DIAGNOSTIC_CLASSES)
module QA
  module Runtime
    module Feature
      SetFeatureError = Class.new(RuntimeError)
    end
  end
  module Resource
    module Errors
      ResourceFabricationFailedError = Class.new(RuntimeError)
      ResourceNotFoundError = Class.new(RuntimeError)
    end
  end
end
module Capybara
  ElementNotFound = Class.new(RuntimeError)
end
module Selenium
  module WebDriver
    module Error
      SessionNotCreatedError = Class.new(RuntimeError)
    end
  end
end
result = Struct.new(:status, :run_time, :example_skipped?).new(:failed, 0.1, false)
example = Struct.new(:id, :execution_result, :exception).new("example", result)
notification = Struct.new(:example).new(example)
observer = GitCrabEvents.new($stdout)
feature = QA::Runtime::Feature::SetFeatureError
prefix = 'Setting feature flag hide_incident_management_features to false failed with '
fabrication = QA::Resource::Errors::ResourceFabricationFailedError
message = 'Fabrication of QA::Resource::Project using the API failed (422) with `secret-body`.'
selector = Capybara::ElementNotFound.new('secret-body')
settings = RuntimeError.new("Couldn't set application settings {allow_local_requests_from_web_hooks_and_services: true}, code: '422'")
[
  fabrication.new(message), fabrication.new(message.sub('422', '499')), RuntimeError.new(message),
  QA::Resource::Errors::ResourceNotFoundError.new('Resource at http://local could not be found (404): `secret-body`.'),
  feature.new(prefix + '`Not Found`.'), feature.new(prefix + '`{"error":"404 Not Found"}`.'),
  feature.new(prefix + '`project 404 Not Found`.'), feature.new(prefix + '`{"project_id":404}`.'),
  feature.new(prefix.sub('hide_incident_management_features', 'other') + '`404 Not Found`.'),
  RuntimeError.new(prefix + '`404 Not Found`.'),
  selector, Selenium::WebDriver::Error::SessionNotCreatedError.new, Errno::ECONNREFUSED.new,
  Struct.new(:all_exceptions).new([selector, settings])
].each do |error|
  example.exception = error
  observer.example_finished(notification)
end

summary = Struct.new(:example_count, :failure_count, :errors_outside_of_examples_count).new(0, 0, 1)
note = Struct.new(:message).new('An error occurred in a `before(:suite)` hook. secret-body')
[ArgumentError.new(settings.message), settings].each do |error|
  formatter = GitCrabEvents.new($stdout)
  begin
    raise error
  rescue StandardError
    formatter.message(note)
  end
  formatter.dump_summary(summary)
end
"""
        result = subprocess.run(["ruby", "-e", fixture, Path(__file__).with_name("events.rb").resolve()],
                                capture_output=True, check=True, timeout=10)
        self.assertNotIn(b"secret-body", result.stdout)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(set(events.pop(0)), runner.DIAGNOSTIC_CLASSES)
        self.assertEqual(events[-2:], [["summary", 0, 0, 1], ["summary", 0, 0, 1, "application_settings_422"]])
        reasons = [event[4] for event in events[:-2]]
        self.assertEqual(events[2][5], ["RuntimeError", None, None])
        self.assertEqual(reasons, ["http_422", "exception", "exception", "http_404", "feature_flag_rejected",
                                   "feature_flag_404", "feature_flag_rejected", "feature_flag_rejected",
                                   "exception", "exception", "element_not_found",
                                   "browser_session", "network_error", "application_settings_422"])
        self.assertLessEqual(set(reasons), runner.REASONS["failed"])

    def test_timeout_between_examples_preserves_finished_example(self):
        rows = self.invoke([A, B], [["suite", 20261, 2, False], *completed(A)], hang=True)
        self.assertEqual([(r["status"], r["started"]) for r in rows], [("passed", True), ("timeout", False)])

    def test_invalid_or_incomplete_events_cannot_pass(self):
        suite = ["suite", 20261, 1, False]
        summary = ["summary", 1, 0, 0]
        for events, code in (
            ([suite, *completed(A), summary], 1),
            ([suite, *completed(A), ["summary", 1, 0, 1]], 1),
            ([suite, *completed(A)], 0),
            ([suite, *completed(A), *completed(B), summary], 0),
            ([suite, *completed(A), *completed(A), summary], 0),
            ([suite, *completed(A, "failed", "sentinel-password"), ["summary", 1, 1, 0]], 1),
            ([suite, completed(A)[1], summary], 0),
            ([["suite", 20261, 1, True], *completed(A), summary], 0),
            ([["suite", 72, 1, False], *completed(A), summary], 0),
        ):
            with self.subTest(events=events):
                row, = self.invoke([A], events, code=code)
                self.assertEqual(row["status"], "setup_error")
                self.assertNotIn("sentinel-password", str(row))

    def test_before_context_failure_is_not_an_example_start(self):
        rows = self.invoke([A, B], [["suite", 20261, 2, False], ["excluded", A, time.time()],
                           ["finish", A, "failed", 0.1, "application_settings_422"], ["excluded", B, time.time()],
                           ["finish", B, "skipped", 0.0, "upstream_skip"], ["summary", 2, 1, 0]], code=1)
        self.assertEqual([(r["status"], r["started"], r["reason"]) for r in rows],
                         [("setup_error", False, "application_settings_422"), ("skipped", False, "upstream_skip")])

    def test_refuse_ambiguous_selection(self):
        for ids in ([], [A, A], ["--dry-run"]):
            with self.assertRaises(ValueError):
                self.invoke(ids, [])

    def test_no_observer_reuse_between_attempts(self):
        self.invoke([A], [["suite", 20261, 1, False], *completed(A), ["summary", 1, 0, 0]])
        row, = self.invoke([A], [], code=1)
        self.assertEqual(row["status"], "setup_error")
        self.assertFalse(row["started"])


if __name__ == "__main__":
    unittest.main()
