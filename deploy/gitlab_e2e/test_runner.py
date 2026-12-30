"""Offline checks for a single upstream QA invocation and the RSpec event stream."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

if __package__:
    from .runner import run
else:
    from runner import run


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
print(os.environ["STDERR"], file=sys.stderr)
sys.exit(int(os.environ["EXIT"]))
""")
        ruby.chmod(0o700)

    def invoke(self, ids, events, *, code=0, hang=False, scenario=SCENARIO, stderr=""):
        env = dict(STDERR=stderr, EVENTS=json.dumps(events), EXIT=str(code), HANG="yes" if hang else "",
                   SPEC_OPTS="--dry-run", RSPEC_OPTS="--fail-fast", QA_RSPEC_DRY_RUN="true",
                   QA_RSPEC_RETRIED="true", QA_RETRY_FAILED_SPECS="true", QA_RUN_IN_PARALLEL="true",
                   QA_RUNTIME_SCENARIO_ATTRIBUTES="{}", TEST_ENV_NUMBER="1", CI_NODE_TOTAL="4",
                   CI_PROJECT_NAME="ci", CI_JOB_NAME="job", QA_RUN_TYPE="ci",
                   GITLAB_PASSWORD="sentinel-password", PATH=os.environ["PATH"])
        return run(self.root, URL, env, [dict(id=key, scenario=scenario) for key in ids],
                   seed=20261, timeout=1 if hang else 10)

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

    def test_timeout_preserves_finished_started_and_unreached(self):
        rows = self.invoke([A, B, C], [["suite", 20261, 3, False], *completed(A),
                                      ["start", B, time.time()]], hang=True)
        self.assertEqual([(r["status"], r["started"]) for r in rows],
                         [("passed", True), ("timeout", True), ("not_run", False)])
        self.assertGreater(rows[1]["duration"], 0)

    def test_filtered_id_and_setup_failure(self):
        rows = self.invoke([A, B], [["suite", 20261, 1, False], *completed(B), ["summary", 1, 0, 0]])
        self.assertEqual((rows[0]["status"], rows[0]["started"]), ("not_run", False))
        self.assertEqual(rows[1]["status"], "passed")
        for events in ([], [["suite", 20261, 1, False], ["summary", 0, 0, 1]]):
            row, = self.invoke([A], events, code=1)
            self.assertEqual((row["status"], row["started"]), ("setup_error", False))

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
