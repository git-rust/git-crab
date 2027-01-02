"""Verify matrix selection, disposable attempts and failure handling offline."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from qa.gitlab_e2e import cli


def example(path, number=1, profile="ordinary", reason="", category="api"):
    return dict(id=f"{path}[{number}]", path=path, title="Example", category=category,
                profile=profile, reason=reason, services=["postgresql"], scenario=profile)


ACTIONS = {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_SHA": "a" * 40}
CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"

ROWS = [
    example("a", 1), example("a", 2), example("b", category="browser"), example("c"),
    example("d", profile="smtp"), example("e", profile="webhooks"),
    example("f", profile="pending"), example("g", profile="geo", reason="Geo requires a secondary site"),
]


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "output"
        self.labs = []
        self.runner = Mock(side_effect=self.passed)
        self.report = Mock(return_value=2)
        self.trusted = Mock(return_value=False)
        self.prepare = self.enterContext(patch("subprocess.run", side_effect=self.provision))
        self.enterContext(patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True))
        self.enterContext(patch.dict(sys.modules, {
            "qa.ce_lab": SimpleNamespace(PIN="gitlab-ce"),
            "qa.gitlab_e2e.catalog": SimpleNamespace(catalog=lambda: ROWS),
            "qa.gitlab_e2e.lab": SimpleNamespace(lab=self.lab),
            "qa.gitlab_e2e.runner": SimpleNamespace(run=self.runner),
            "qa.gitlab_e2e.services": SimpleNamespace(runner_allowed=self.trusted,
                                                         IMAGES={"smtp": "smtp-image", "webhooks": "webhook-image"}),
        }))

    @staticmethod
    def provision(cmd, **kwargs):
        if cmd[:2] == ["bash", "qa/prepare-gitlab-qa.sh"]:
            Path(cmd[-1]).mkdir()

    @contextmanager
    def lab(self, root, target, profile, browser, *, services):
        self.labs.append((target, profile))
        yield "http://127.0.0.1:1234", {}

    @staticmethod
    def passed(root, url, env, cases, *, seed, timeout, problems=None):
        return [dict(id=case["id"], status="passed", started=True, duration=0.1, stage="rspec", reason="")
                for case in cases]

    def execute(self, *args):
        return cli.main(["--mode", "run", "--shard", "1", "--root", str(self.root),
                         "--output", str(self.output), *args])

    def documents(self):
        return [json.loads(path.read_text()) for path in sorted(self.output.glob("result-*.json"))]

    def test_actions_run_and_report_bind_the_same_execution(self):
        with patch.dict(os.environ, ACTIONS):
            self.assertEqual(self.execute("--suite", "ordinary"), 0)
            shard, = self.documents()
            expected = dict(run_id="123", run_attempt="2", github_sha="a" * 40, reference=CE)
            self.assertEqual(shard["run"], expected)
            with patch("qa.gitlab_e2e.report.report", self.report):
                cli.main(["--mode", "report", "--output", str(self.root / "report"), "--inputs", str(self.output)])
            self.assertEqual(self.report.call_args.kwargs["expected_run"], expected)

    def test_actions_requires_valid_identity_and_disallows_local_override(self):
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA"):
            with self.subTest(key=key), patch.dict(os.environ, ACTIONS), redirect_stderr(StringIO()):
                del os.environ[key]
                with self.assertRaises(SystemExit):
                    self.execute("--suite", "ordinary")
        with patch.dict(os.environ, ACTIONS), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.execute("--suite", "ordinary", "--local-run-id", "b" * 32)
        self.assertFalse(self.output.exists())

    def test_manual_shards_can_share_an_explicit_local_run_id(self):
        self.assertEqual(self.execute("--suite", "ordinary", "--local-run-id", "b" * 32), 0)
        self.assertEqual(self.documents()[0]["run"], dict(reference=CE, local_id="b" * 32))

    def test_local_prebuilt_binary_has_one_unique_run_per_invocation_without_source_claim(self):
        runs = []

        def capture(catalog, selected, targets, inputs, output, **options):
            receipts = [json.loads(p.read_bytes()) for p in inputs.glob("result-*.json")]
            run = options["expected_run"]
            self.assertGreater(len(receipts), 1)
            self.assertTrue(all(r["run"] == run for r in receipts))
            self.assertEqual(options["shard_by_id"], {row["id"]: 1 for row in ROWS[:4]})
            self.assertTrue(all(type(r["shard"]) is int and r["shard"] == 1 for r in receipts))
            self.assertEqual(set(run), {"reference", "local_id"})
            self.assertEqual(run["reference"], CE)
            self.assertRegex(run["local_id"], r"^[a-f0-9]{32}$")
            runs.append(run)
            return 0

        with patch("qa.gitlab_e2e.report.report", capture), redirect_stdout(StringIO()), \
                patch.dict(os.environ, ACTIONS | {"FORGE_BIN": "prebuilt"}):
            for i in range(2):
                self.assertEqual(cli.main(["--target", "both", "--suite", "ordinary", "--root", str(self.root),
                                           "--output", str(self.root / f"report{i}")]), 0)
        self.assertNotEqual(*runs)

    def test_matrix_has_separate_profiles_and_no_empty_shards(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--mode", "plan", "--target", "both", "--shard-count", "8"]), 0)
        matrix = json.loads(out.getvalue())["include"]
        self.assertEqual(len(matrix), 14)
        for target in ("gitlab", "gitcrab"):
            jobs = [job for job in matrix if job["target"] == target]
            self.assertEqual([job["shard"] for job in jobs], [5, 6, 1, 2, 3, 4, 7])
            self.assertCountEqual([job["profile"] for job in jobs],
                                  ["ordinary"] * 3 + ["smtp", "webhooks", "pending", "blocked"])
        self.runner.assert_not_called()
        self.prepare.assert_not_called()

    def test_plan_pairs_targets_by_priority_without_renumbering(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--mode", "plan", "--target", "both", "--shard-count", "2"]), 0)
        jobs = json.loads(out.getvalue())["include"]
        expected = [(4, "smtp"), (5, "webhooks"), (1, "ordinary"), (2, "ordinary"), (3, "pending"), (6, "blocked")]
        self.assertEqual([(job["shard"], job["profile"], job["target"]) for job in jobs],
                         [(n, profile, target) for n, profile in expected for target in ("gitcrab", "gitlab")])

    def test_local_and_report_use_partition_numbers_before_priority_sorting(self):
        expected = {"a[1]": 1, "a[2]": 1, "b[1]": 2, "c[1]": 2, "f[1]": 3, "d[1]": 4, "e[1]": 5, "g[1]": 6}
        options = ["--target", "both", "--suite", "all", "--shard-count", "2"]
        with patch("qa.gitlab_e2e.report.report", self.report), redirect_stdout(StringIO()), \
                patch.dict(os.environ, FORGE_BIN="prebuilt"):
            for mode, source in (("local", "--root"), ("report", "--inputs")):
                with self.subTest(mode=mode):
                    self.report.reset_mock()
                    cli.main(["--mode", mode, *options, source, str(self.root), "--output", str(self.root / mode)])
                    self.report.assert_called_once()
                    by_id = self.report.call_args.kwargs["shard_by_id"]
                    self.assertEqual(by_id, expected)
                    self.assertTrue(all(type(number) is int for number in by_id.values()))

    def test_selection_and_balancing_preserve_files(self):
        shards = cli.partition(ROWS, 2)
        self.assertEqual(shards, cli.partition(list(reversed(ROWS)), 2))
        self.assertCountEqual([row["id"] for _, group in shards for row in group], [row["id"] for row in ROWS])
        self.assertEqual([len(group) for profile, group in shards if profile == "ordinary"], [2, 2])
        self.assertTrue(any([x["path"] for x in group] == ["a", "a"] for _, group in shards))
        for suite, paths in (("ordinary", "aabc"), ("orchestrated", "deg"),
                             ("api", "aacdefg"), ("browser", "b"), ("webhooks", "e")):
            self.assertCountEqual([x["path"] for x in cli.select(ROWS, suite)], paths)

    def test_blocked_needs_no_dependencies(self):
        self.assertEqual(self.execute("--suite", "geo"), 2)
        shard, = self.documents()
        self.assertIs(type(shard["shard"]), int)
        self.assertEqual(shard["shard"], 1)
        record, = shard["records"]
        self.assertEqual(record["status"], "blocked")
        self.assertEqual(record["reason"], ROWS[-1]["reason"])
        self.assertEqual(self.labs, [])
        self.prepare.assert_not_called()

    def test_privileged_cases_are_separated_before_planning(self):
        privileged = dict(example("a", 3), services=["runner", "privileged_runner"])
        cases = [ROWS[0], privileged]
        active, blocked = cli.partition(cli.restrict(cases), 1)
        self.assertEqual(active, ("ordinary", [ROWS[0]]))
        self.assertEqual(blocked[0], "blocked")
        self.assertEqual(blocked[1][0]["id"], privileged["id"])
        self.assertEqual(blocked[1][0]["reason"],
                         "GitLab QA starts a privileged Runner. This requires a trusted GitHub-hosted run on main.")
        self.trusted.return_value = True
        self.assertEqual(cli.partition(cli.restrict(cases), 1), [("ordinary", cases)])
        self.assertFalse(privileged["reason"])

    def test_trusted_runner_stays_in_dedicated_shards_within_budget(self):
        self.trusted.return_value = True
        rows = [*ROWS[:4], dict(example("c", 2), services=["runner", "privileged_runner"])]
        for requested in (1, 2, 3, 10):
            shards = cli.partition(cli.restrict(rows), requested)
            self.assertEqual(len(shards), min(requested, 3))
            self.assertCountEqual([row["id"] for _, group in shards for row in group], [row["id"] for row in rows])
            if requested > 1:
                runners, = [group for _, group in shards if "runner" in cli.services(group)]
                self.assertEqual([row["path"] for row in runners], ["c", "c"])

    def test_report_rechecks_runner_restrictions(self):
        catalog = sys.modules["qa.gitlab_e2e.catalog"]
        rows = [dict(example("d"), services=["runner", "privileged_runner"])]
        with patch.object(catalog, "catalog", return_value=rows), patch("qa.gitlab_e2e.report.report", self.report):
            cli.main(["--mode", "report", "--output", str(self.output), "--inputs", str(self.root / "inputs")])
        self.assertEqual(self.report.call_args.args[0][0]["reason"],
                         "GitLab QA starts a privileged Runner. This requires a trusted GitHub-hosted run on main.")

    def test_runner_blockers_preserve_static_reasons_and_validate(self):
        cases = [dict(example("d"), services=["runner", "privileged_runner"]),
                 dict(example("e", reason="Requires a separate registry"), services=["runner", "privileged_runner"])]
        with patch.object(sys.modules["qa.gitlab_e2e.catalog"], "catalog", return_value=cases):
            self.assertEqual(self.execute("--suite", "ordinary"), 2)
        records = self.documents()[0]["records"]
        self.assertIn("trusted GitHub-hosted run on main", records[0]["reason"])
        self.assertEqual(records[1]["reason"], cases[1]["reason"])
        for record, case in zip(records, cli.restrict(cases), strict=True):
            self.assertEqual(record["status"], "blocked")
            cli.validate_record(record, case)

    def test_only_selected_images_are_pulled(self):
        self.assertEqual(self.execute("--suite", "smtp", "--target", "gitlab"), 0)
        self.assertCountEqual([c.args[0][-1] for c in self.prepare.call_args_list], ["gitlab-ce", "smtp-image"])

    def test_gitcrab_migrations_also_need_source_ce(self):
        catalog = sys.modules["qa.gitlab_e2e.catalog"]
        with patch.object(catalog, "catalog", return_value=[example("x", profile="migrations")]):
            self.assertEqual(self.execute("--suite", "migrations"), 0)
        self.assertCountEqual([c.args[0][-1] for c in self.prepare.call_args_list], ["gitlab-ce", "smtp-image"])

    def test_secondary_storage_uses_same_shard_but_only_starts_gitlab(self):
        cases = [example("storage", n, profile="repository_storage") for n in range(1, 4)]
        cases.append(example("storage", 4, profile="repository_storage", reason="Requires Praefect"))
        with patch.object(sys.modules["qa.gitlab_e2e.catalog"], "catalog", return_value=cases):
            out = StringIO()
            with redirect_stdout(out):
                cli.main(["--mode", "plan", "--target", "both", "--suite", "repository_storage"])
            jobs = json.loads(out.getvalue())["include"]
            self.assertEqual([(job["target"], job["profile"], job["shard"]) for job in jobs], [
                ("gitcrab", "repository_storage", 1), ("gitlab", "repository_storage", 1),
                ("gitcrab", "blocked", 2), ("gitlab", "blocked", 2),
            ])
            with patch.object(cli, "pull_images", wraps=cli.pull_images) as pull:
                self.assertEqual(self.execute("--suite", "repository_storage"), 2)
            pull.assert_not_called()
            self.assertEqual(self.labs, [])
            blocked = self.documents()[0]["records"]
            self.assertEqual([(r["stage"], r["status"], r["reason"], r["started"]) for r in blocked],
                             [("plan", "blocked", "missing_secondary_storage", False)] * 3)
            for record, case in zip(blocked, cases[:3], strict=True):
                cli.validate_record(record, case, target="gitcrab")
            self.output = self.root / "gitlab"
            self.assertEqual(self.execute("--suite", "repository_storage", "--target", "gitlab"), 0)
            self.assertEqual(self.labs, [("gitlab", "repository_storage")])
            active = self.documents()[0]["records"]
            self.assertEqual([r["id"] for r in blocked], [r["id"] for r in active])
            self.assertTrue(all(r["started"] for r in active))
            self.assertTrue(all(not case["reason"] for case in cases[:3]))

    def test_local_gitcrab_storage_needs_no_dependencies(self):
        catalog = sys.modules["qa.gitlab_e2e.catalog"]
        rows = [example("storage", profile="repository_storage")]
        with patch.object(catalog, "catalog", return_value=rows), patch.object(sys, "platform", "linux"), \
                patch("qa.gitlab_e2e.report.report", self.report), redirect_stdout(StringIO()):
            self.assertEqual(cli.main(["--suite", "repository_storage", "--output", str(self.output)]), 2)
        self.prepare.assert_not_called()
        self.assertEqual(self.labs, [])

    def test_pull_error_with_safe_setup_status(self):
        self.prepare.side_effect = OSError("private output")
        err = StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.execute("--suite", "webhooks"), 2)
        self.assertIn("docker", err.getvalue())
        self.assertNotIn("private output", err.getvalue())
        result, = self.documents()
        self.assertEqual(result["records"][0]["stage"], "dependencies")
        self.assertNotIn("private output", json.dumps(result))
        self.assertEqual(self.labs, [])

    def test_failed_setup_preserves_ids_without_root(self):
        self.assertEqual(cli.main(["--mode", "run", "--shard", "1", "--target", "gitlab",
                                   "--suite", "ordinary", "--output", str(self.output), "--setup-failed"]), 2)
        rows = self.documents()[0]["records"]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(x["status"] == "setup_error" and not x["started"] for x in rows))
        self.assertEqual(self.labs, [])

    def test_retry_uses_fresh_lab_only_for_failed_and_keeps_first_failure(self):
        def flaky(*args, **kwargs):
            rows = self.passed(*args, **kwargs)
            if self.runner.call_count == 1:
                rows[0].update(status="failed", reason="assertion")
            return rows
        self.runner.side_effect = flaky
        self.assertEqual(self.execute("--suite", "ordinary", "--retry-failed"), 1)
        first, retry = self.documents()
        self.assertEqual((first["attempt"], retry["attempt"]), (1, 2))
        for result in (first, retry):
            self.assertIs(type(result["shard"]), int)
            self.assertEqual(result["shard"], 1)
        self.assertEqual(len(first["records"]), 4)
        self.assertEqual(first["records"][0]["status"], "failed")
        self.assertEqual([r["id"] for r in retry["records"]], [first["records"][0]["id"]])
        self.assertEqual(len(self.labs), 2)

    def test_retry_preserves_the_planned_smtp_shard_on_both_attempts(self):
        passed = dict(id="d[1]", status="passed", started=True, duration=0.1, stage="rspec", reason="")
        self.runner.side_effect = [[dict(passed, status="failed", reason="assertion")], [passed]]
        code = cli.main(["--mode", "run", "--suite", "all", "--shard-count", "2", "--shard", "4",
                         "--root", str(self.root), "--output", str(self.output), "--retry-failed"])
        self.assertEqual(code, 1)
        first, retry = self.documents()
        for attempt, result in enumerate((first, retry), 1):
            self.assertIs(type(result["shard"]), int)
            self.assertEqual((result["shard"], result["attempt"]), (4, attempt))
            self.assertEqual([row["id"] for row in result["records"]], ["d[1]"])

    def test_timeout_stays_in_first_attempt_and_keeps_shard_incomplete(self):
        def partial(*args, **kwargs):
            rows = self.passed(*args, **kwargs)
            if self.runner.call_count == 1:
                rows[0].update(status="timeout", stage="runner", reason="timeout")
                rows[1].update(status="failed", reason="assertion")
            return rows
        self.runner.side_effect = partial
        self.assertEqual(self.execute("--suite", "ordinary", "--retry-failed"), 2)
        first, retry = self.documents()
        self.assertEqual([r["status"] for r in first["records"]], ["timeout", "failed", "passed", "passed"])
        self.assertEqual([r["id"] for r in retry["records"]], [first["records"][1]["id"]])

    def test_missing_result_and_private_errors_never_pass(self):
        def incomplete(*args, **kwargs):
            rows = self.passed(*args, **kwargs)
            rows[1]["private"] = "not-for-publication"
            return rows[:-1]
        self.runner.side_effect = incomplete
        self.assertEqual(self.execute("--suite", "ordinary"), 2)
        result, = self.documents()
        self.assertNotIn("not-for-publication", json.dumps(result))
        self.assertEqual(len(result["records"]), 4)
        self.assertEqual([r["status"] for r in result["records"]], ["passed", "setup_error", "passed", "not_run"])

    def test_cleanup_failure_cannot_pass(self):
        @contextmanager
        def cleanup(*args, **kwargs):
            yield "http://127.0.0.1:1234", {}
            raise RuntimeError("private output")
        err = StringIO()
        with patch.object(sys.modules["qa.gitlab_e2e.lab"], "lab", cleanup), redirect_stderr(err):
            self.assertEqual(self.execute("--suite", "smtp"), 2)
        self.assertRegex(err.getvalue(), r"teardown.*test_cli.py:\d+")
        self.assertNotIn("private output", err.getvalue())
        result, = self.documents()
        self.assertEqual(result["problems"], ["cleanup_failed"])
        self.assertEqual(result["records"][0]["status"], "passed")
        self.assertTrue(result["records"][0]["started"])
        self.assertNotIn("private output", json.dumps(result))

    def test_timeout_during_cleanup_preserves_started(self):
        @contextmanager
        def cleanup(*args, **kwargs):
            yield "http://127.0.0.1:1234", {}
            raise subprocess.TimeoutExpired(["private"], 10)
        with patch.object(sys.modules["qa.gitlab_e2e.lab"], "lab", cleanup), redirect_stderr(StringIO()):
            self.assertEqual(self.execute("--suite", "smtp"), 2)
        result, = self.documents()
        self.assertEqual(result["problems"], ["teardown_timeout"])
        record, = result["records"]
        self.assertEqual((record["status"], record["stage"], record["started"]), ("passed", "rspec", True))
        self.assertEqual(record["duration"], 0.1)

    def test_teardown_timeout_keeps_failures_and_retries_only_failed_examples(self):
        @contextmanager
        def cleanup(*args, **kwargs):
            yield "http://127.0.0.1:1234", {}
            if self.runner.call_count == 1:
                raise subprocess.TimeoutExpired(["private"], 10)

        def flaky(*args, **kwargs):
            rows = self.passed(*args, **kwargs)
            if self.runner.call_count == 1:
                rows[0].update(status="failed", reason="assertion")
                kwargs["problems"].extend(["teardown_timeout", "cleanup_failed"])
            return rows

        self.runner.side_effect = flaky
        with patch.object(sys.modules["qa.gitlab_e2e.lab"], "lab", cleanup), redirect_stderr(StringIO()):
            self.assertEqual(self.execute("--suite", "ordinary", "--retry-failed"), 2)
        first, retry = self.documents()
        self.assertEqual(first["problems"], ["cleanup_failed", "teardown_timeout"])
        self.assertEqual([r["status"] for r in first["records"]], ["failed", "passed", "passed", "passed"])
        failed = first["records"][0]
        self.assertEqual((failed["reason"], failed["duration"], failed["started"]), ("assertion", 0.1, True))
        self.assertNotIn("problems", retry)
        self.assertEqual([(r["id"], r["status"]) for r in retry["records"]], [(failed["id"], "passed")])

    def test_runner_problems_alone_fail_the_shard(self):
        def late_error(*args, **kwargs):
            kwargs["problems"].append("cleanup_failed")
            return self.passed(*args, **kwargs)

        self.runner.side_effect = late_error
        self.assertEqual(self.execute("--suite", "ordinary", "--retry-failed"), 2)
        result, = self.documents()
        self.assertEqual(result["problems"], ["cleanup_failed"])
        self.assertEqual([r["status"] for r in result["records"]], ["passed"] * 4)

    def test_all_shards_continue_after_exception_and_local_build_once(self):
        def interrupted(*args, **kwargs):
            if self.runner.call_count == 1:
                raise RuntimeError("private")
            return self.passed(*args, **kwargs)
        self.runner.side_effect = interrupted
        with patch.object(sys, "platform", "linux"), redirect_stdout(StringIO()), redirect_stderr(StringIO()), \
                patch("qa.gitlab_e2e.report.report", self.report):
            status = cli.main(["--target", "both", "--suite", "all", "--output", str(self.output)])
        self.assertEqual(status, 2)
        self.assertEqual(self.runner.call_count, 8)
        self.assertEqual([c.args[0][0] for c in self.prepare.call_args_list].count("cargo"), 1)
        scripts = [c.args[0] for c in self.prepare.call_args_list if c.args[0][0] == "bash"]
        self.assertEqual([cmd[1] for cmd in scripts], ["qa/prepare-gitlab-qa.sh", "qa/check-gitlab-qa-browser.sh"])
        self.assertEqual(Path(scripts[0][2]).resolve(), Path(scripts[1][2]))
        self.assertCountEqual([c.args[0][-1] for c in self.prepare.call_args_list if c.args[0][0] == "docker"],
                              ["gitlab-ce", "smtp-image", "webhook-image"])
        self.assertEqual(self.report.call_args.args[1], [c["id"] for c in ROWS])
        self.assertEqual(self.report.call_args.args[2], ["gitcrab", "gitlab"])

    def test_local_preflight_failure_preserves_blockers_and_stops_before_accounts(self):
        records = []

        def capture(catalog, selected, targets, inputs, output, **options):
            for path in inputs.glob("result-*.json"):
                records.extend(json.loads(path.read_text())["records"])
            return 2

        self.prepare.side_effect = subprocess.CalledProcessError(1, ["private"])
        with patch("qa.gitlab_e2e.report.report", capture), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            code = cli.main(["--target", "both", "--suite", "all", "--browser", "firefox",
                             "--root", str(self.root), "--output", str(self.output)])
        self.assertEqual(code, 2)
        self.prepare.assert_called_once()
        self.assertEqual(self.prepare.call_args.args[0], ["bash", "qa/check-gitlab-qa-browser.sh",
                                                         str(self.root.resolve())])
        self.assertEqual(self.prepare.call_args.kwargs["env"]["QA_BROWSER"], "firefox")
        self.assertFalse(self.labs)
        self.runner.assert_not_called()
        self.assertCountEqual([(r["id"], r["status"], r["reason"], r["started"]) for r in records],
                              [(r["id"], "blocked" if r["reason"] else "setup_error",
                                r["reason"] or "setup_failed", False) for r in ROWS] * 2)

    def test_pull_request_cannot_enable_trusted_activities(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/heads/main",
                        GITHUB_REPOSITORY="git-rust/git-crab"):
            with self.assertRaises((SystemExit, ValueError)), redirect_stderr(StringIO()):
                self.execute("--suite", "smtp")
        self.assertEqual(self.labs, [])

    def test_report_inputs_must_be_separate(self):
        with self.assertRaises(SystemExit), redirect_stderr(StringIO()), \
                patch("qa.gitlab_e2e.report.report", self.report):
            cli.main(["--mode", "report", "--output", str(self.output), "--inputs", str(self.output)])
        self.report.assert_not_called()


if __name__ == "__main__":
    unittest.main()
