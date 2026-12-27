"""Offline-only checks for the hosted native QA and schema runner."""
import json
import os
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from itertools import product

import ce_native_qa as replay
from test_qa_report import declarations


def results(state=None):
    rows = declarations()
    plan = replay.qa_report.selection(rows)
    candidate = {"browser": "chrome", "run_id": "123a1", "revision": "b" * 40, "binary_sha256": "c" * 64,
                 "ce_revision": replay.PIN, "private": "never-export"}
    report = {"qa_plan": {"declarations": rows, "suites": plan}, "round": "A", "candidate": candidate,
              "rspec_sha256": {}, "results": []}
    qa, schemas = {}, {}
    for target in ("ce", "forge"):
        qa[target] = {key: "passed" for suite in plan.values() for key in suite}
        schemas[target] = dict.fromkeys(replay.REST_SCHEMAS, "passed")
        if state and target == "ce":
            qa[target][next(iter(qa[target]))] = state
        if state and target == "forge":
            schemas[target][replay.REST_SCHEMAS[0]] = "failed"
        report["rspec_sha256"][target] = dict.fromkeys(plan, "a" * 64)
        checks = {"schemas": schemas[target]}
        checks.update({"qa_native_" + suite: {key: qa[target][key] for key in ids} for suite, ids in plan.items()})
        for name, cases in checks.items():
            passed = all(status == "passed" for status in cases.values())
            report["results"].append({"target": target, "mode": name, "evidence_sha256": "d" * 64,
                                      "evidence": "never-export", "expected": len(cases),
                                      "cases": [{"id": key, "status": cases[key]} for key in sorted(cases)],
                                      "command_exit": int(not passed), "status": "passed" if passed else "failed"})
    return report, qa, schemas


def prepare(work, profile, *, ruby="3.4.10", bundler="4.0.19", installed=None,
            browser=None, missing=None, override=None, chrome_fallback=False):
    root = Path(work)
    for command in ("dirname", "mkdir", "awk", "grep", "cut", "ln"):
        (root / command).symlink_to(shutil.which(command))
    commands = {
        "git": """case "$*" in
           init*) mkdir -p "$3/qa"
                echo "$RUBY" > "$3/.ruby-version"
                printf 'BUNDLED WITH\\n   %s\\n' "$BUNDLER" > "$3/qa/Gemfile.lock" ;;
           *rev-parse*) echo "$GITHUB_SHA" ;;
           esac""",
        "curl": 'echo "$*" >> "$RUNNER_TEMP/requests"; echo invalid > "${!#}"',
        "tar": 'echo unpacked > "$RUNNER_TEMP/unpacked"',
    }
    if installed is None:
        (root / "sha256sum").symlink_to(shutil.which("sha256sum"))
    else:
        # Simulate the build and clients. The bad archive case uses the real checksum tool.
        commands.update({
            "sha256sum": 'if [[ $1 == --check ]]; then read -r digest file; else [[ $1 == Gemfile.lock ]]; fi',
            "npm": "true", "ruby": "echo 3.4.10", "make": "mkdir -p ../ruby/bin", "gem": "true",
            "bundle": """case "$*" in
                "_4.0.19_ install --jobs 3 --retry 2") [[ $BUNDLE_FROZEN == true ]] ;;
                check) echo checked > "$RUNNER_TEMP/checked" ;;
                --version) echo "$ACTUAL_BUNDLER" ;;
                *) exit 2 ;;
                esac""",
            "google-chrome": "echo Google Chrome 145.0.0.0",
            "chromedriver": "echo ChromeDriver 145.0.0.1",
            "firefox": "echo Mozilla Firefox 161.0",
            "geckodriver": "echo 'geckodriver 0.37.1 (build)'; echo never-export",
        })
        if missing:
            del commands[missing]
        if override:
            commands.update(override)
        commands["tar"] = 'mkdir ruby-3.4.10; echo "#!/bin/bash" > ruby-3.4.10/configure; chmod +x ruby-3.4.10/configure'
        (root / "chmod").symlink_to(shutil.which("chmod"))
    for name, script in commands.items():
        (root / name).write_text("#!/bin/bash\n" + script + "\n")
        (root / name).chmod(0o700)
    for name in ("tools/ce/api/schemas.rb", "tools/ce/qa/qa_metadata.rb"):
        (root / name).parent.mkdir(parents=True)
        (root / name).write_text("fixture")
    (root / "deploy").mkdir()
    script = root / "deploy/prepare-ce-qa.sh"
    shutil.copyfile(Path(__file__).with_name(script.name), script)
    env = {"PATH": work, "RUNNER_TEMP": work, "GITHUB_SHA": replay.PIN, "GITHUB_REF": "refs/heads/main",
           "GITHUB_EVENT_NAME": "workflow_dispatch", "RUBY": ruby, "BUNDLER": bundler}
    if browser is not None:
        env["QA_BROWSER"] = browser
    if chrome_fallback:
        directory = root / "drivers"
        directory.mkdir()
        (root / "chromedriver").rename(directory / "chromedriver")
        env["CHROMEWEBDRIVER"] = str(directory)
    env["ACTUAL_BUNDLER"] = installed or ""
    return subprocess.run(["/bin/bash", script, profile], env=env, capture_output=True, text=True)


class BrowserReset(unittest.TestCase):
    def test_probe_is_private_and_requires_a_completed_reset(self):
        probe = Path(__file__).resolve().with_name("check-ce-qa-browser.sh")
        browsers = (("chrome", "chromedriver"), ("firefox", "geckodriver"))
        for profile, (browser, driver) in product(("native", "design"), browsers):
            for status, marker, expected in (
                (0, "passed", "passed"), (0, "", "failed"), (0, "unexpected", "failed"),
                (42, "invalid-argument", "invalid-argument"), (42, "", "failed"),
                (124, "", "timeout"), (1, "passed", "failed"),
            ):
                with self.subTest(profile=profile, browser=browser, status=status, marker=marker), tempfile.TemporaryDirectory() as work:
                    root = Path(work, "paired-" + profile)
                    qa = root / "source/qa"
                    qa.mkdir(parents=True)
                    (root / driver).symlink_to(shutil.which("true"))
                    bundle = root / "ruby/bin/bundle"
                    bundle.parent.mkdir(parents=True)
                    bundle.write_text(f"""#!/bin/bash
set -eu
[[ $QA_BROWSER == "{browser}" && ! -v SE_CHROMEDRIVER && ! -v SE_MANAGER_PATH ]]
if [[ $QA_BROWSER == firefox ]]; then
    [[ $SE_GECKODRIVER == "{root}/geckodriver" ]]
else
    [[ ! -v SE_GECKODRIVER ]]
fi
[[ $PWD == "{qa}" && $BUNDLE_GEMFILE == "$PWD/Gemfile" && $BUNDLE_PATH == "{root}/gems" ]]
[[ $BUNDLE_FROZEN == true && $SE_OFFLINE == true && $SE_AVOID_STATS == true && $WEBDRIVER_HEADLESS == true ]]
[[ $HOME == "$TMPDIR" && -d $HOME && -z ${{QA_TOKEN:-}}${{QA_REMOTE_GRID:-}}${{CI:-}} ]]
[[ $1 == exec && $2 == ruby && $3 == "{probe.with_name('ce_qa_browser.rb')}" && -f $3 ]]
echo never-export
echo never-export >&2
echo "$HOME" > "{root}/scratch"
if [[ -n "{marker}" ]]; then echo "{marker}" > "$TMPDIR/reset-status"; fi
exit {status}
""")
                    bundle.chmod(0o700)
                    env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=work, QA_TOKEN="never-export",
                               QA_BROWSER=browser, QA_REMOTE_GRID="never-export", CI="true",
                               SE_CHROMEDRIVER="never-export", SE_GECKODRIVER="never-export", SE_MANAGER_PATH="never-export")
                    result = subprocess.run(["bash", probe, profile], env=env, capture_output=True, text=True)
                    self.assertEqual(result.stdout, f"Checking Capybara reset with {browser}\nCapybara reset: {expected}\n")
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.returncode, int(expected != "passed"))
                    self.assertFalse(Path((root / "scratch").read_text().strip()).exists())

    def test_chrome_keeps_offline_discovery_for_both_driver_locations(self):
        for profile, fallback in product(("native", "design"), (False, True)):
            with self.subTest(profile=profile, fallback=fallback), tempfile.TemporaryDirectory() as work:
                result = prepare(work, profile, installed="4.0.19", chrome_fallback=fallback)
                self.assertEqual(result.returncode, 0, result.stderr)
                bundle = Path(work, "paired-" + profile)
                local = bundle / "ruby/bin/chromedriver"
                self.assertEqual(local.is_symlink(), fallback)
                if fallback:
                    self.assertTrue(local.samefile(Path(work, "drivers/chromedriver")))
                for env in ({}, {"QA_BROWSER": "chrome"}):
                    with patch.dict(os.environ, env, clear=True):
                        self.assertEqual(replay.qa_browser(bundle), {"QA_BROWSER": "chrome"})

    def test_only_the_requested_local_driver_is_accepted(self):
        for profile in ("native", "design"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as work:
                result = prepare(work, profile, installed="4.0.19", browser="firefox")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Firefox 161.0, geckodriver 0.37.1", result.stdout)
                self.assertNotIn("never-export", result.stdout + result.stderr)
                bundle = Path(work, "paired-" + profile)
                with patch.dict(os.environ, {"QA_BROWSER": "firefox"}):
                    self.assertEqual(replay.qa_browser(bundle),
                                     {"QA_BROWSER": "firefox", "SE_GECKODRIVER": str(bundle / "geckodriver")})
                for other in ("chrome", "", "never-export"):
                    with patch.dict(os.environ, {"QA_BROWSER": other}), self.assertRaises(ValueError):
                        replay.qa_browser(bundle)

    def test_missing_driver_or_unknown_selection_does_not_fall_back(self):
        for browser, missing in (("firefox", "geckodriver"), ("firefox", "firefox"), ("chrome", "chromedriver"),
                                 ("never-export", None), ("", None)):
            with self.subTest(browser=browser, missing=missing), tempfile.TemporaryDirectory() as work:
                result = prepare(work, "native", installed="4.0.19", browser=browser, missing=missing)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("never-export", result.stdout + result.stderr)
                if missing is None:
                    self.assertFalse(Path(work, "requests").exists())
                probe = Path(__file__).with_name("check-ce-qa-browser.sh")
                env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": work, "QA_BROWSER": browser}
                blocked = subprocess.run(["bash", probe, "native"], env=env, capture_output=True, text=True)
                self.assertNotEqual(blocked.returncode, 0)
                self.assertNotIn("never-export", blocked.stdout + blocked.stderr)

    def test_misidentified_browsers_and_drivers_are_rejected(self):
        for browser, name, version in (
            ("chrome", "google-chrome", "Mozilla Firefox 145.0.0.0"),
            ("chrome", "chromedriver", "geckodriver 145.0.0.1"),
            ("chrome", "chromedriver", "ChromeDriver 146.0.0.1"),
            ("firefox", "firefox", "Google Chrome 161.0.0.0"),
            ("firefox", "geckodriver", "ChromeDriver 161.0.0.1"),
        ):
            with self.subTest(browser=browser, name=name), tempfile.TemporaryDirectory() as work:
                result = prepare(work, "native", installed="4.0.19", browser=browser,
                                 override={name: "echo " + version})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(version, result.stdout + result.stderr)

    def test_native_sides_reject_mixed_or_missing_browser_evidence(self):
        for target, base in (("ce", "http://127.0.0.1:18765"), ("forge", None)):
            report = {"qa_plan": {"suites": {"browser": ["id"]}}, "candidate": {"browser": "firefox"}}
            env = {"QA_BROWSER": "firefox", "QA_TOKEN": "fixture", "GITLAB_PASSWORD": "fixture"}
            for observed in ("firefox", "chrome", None):
                record = {"browser": observed, "rspec_json_sha256": "a" * 64}
                with self.subTest(target=target, observed=observed), \
                        patch.object(replay.paired, "target_checks", return_value=({"id": "passed"}, {})), \
                        patch.object(replay.paired, "read_json", return_value=record):
                    args = (target, Path("."), None, env, report, "fixture", base)
                    if observed == "firefox":
                        self.assertEqual(replay.measure(*args), ({"id": "passed"}, {}))
                    else:
                        with self.assertRaises(ValueError):
                            replay.measure(*args)


class NativeReplay(unittest.TestCase):
    def test_pinned_dependencies_reject_version_drift_and_bad_download_offline(self):
        for ruby, bundler, fetch in (("3.4.10", "4.0.19", True), ("3.4.9", "4.0.19", False),
                                      ("3.4.10", "4.0.18", False)):
            with self.subTest(ruby=ruby, bundler=bundler), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                result = prepare(work, "native", ruby=ruby, bundler=bundler)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse((root / "unpacked").exists())
                requests = root / "requests"
                self.assertEqual(requests.exists(), fetch)
                if fetch:
                    self.assertEqual(len(requests.read_text().splitlines()), 1)
                    self.assertIn("https://cache.ruby-lang.org/pub/ruby/3.4/ruby-3.4.10.tar.xz ", requests.read_text())
                    self.assertIn("ruby-3.4.10.tar.xz: FAILED", result.stdout)

    def test_bundler_four_reports_a_bare_pinned_version_for_both_profiles(self):
        for profile in ("native", "design"):
            for actual in ("4.0.19", "4.0.18", "Bundler version 4.0.19",
                           "4.0.19 (simulating Bundler 5)", "never-export"):
                with self.subTest(profile=profile, actual=actual), tempfile.TemporaryDirectory() as work:
                    result = prepare(work, profile, installed=actual)
                    self.assertTrue(Path(work, "checked").exists())
                    if actual == "4.0.19":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn("Bundler 4.0.19, Chrome 145.0.0.0, ChromeDriver 145.0.0.1", result.stdout)
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertIn("Expected Bundler 4.0.19", result.stderr)
                        self.assertNotIn("never-export", result.stdout + result.stderr)

    def test_browser_diagnostics_emit_only_fixed_categories_for_confirmed_failures(self):
        key = "never-export"
        row = dict(failure_kind="authentication", failure_step="sign-in", failure_source="single", failure_frame="spec")

        def output(categories, target="ce", suite="browser", status="failed"):
            with redirect_stdout(StringIO()) as stream:
                replay.browser_diagnostics(target, suite, [key], {key: status}, {key: categories})
            self.assertNotIn(key, stream.getvalue())
            return stream.getvalue()

        self.assertEqual(json.loads(output(row)), dict(stage="qa.failure", target="ce", suite="browser",
                                                     example=1, **row))
        for bad in (row | {"private": key}, {}, key, None):
            self.assertFalse(output(bad))
        for field in row:
            for bad in (key, {}, [key], 1, None):
                self.assertFalse(output(row | {field: bad}))
        for status in ("passed", "pending", "skipped", "setup_error"):
            self.assertFalse(output(row, status=status))
        self.assertFalse(output(row, target=key))
        self.assertFalse(output(row, suite="api"))
        self.assertFalse(output(row, suite="repository-clone"))
        self.assertFalse(output(row | {"failure_step": "edit"}, suite="mr-create"))

    def test_exact_paired_slice_and_redacted_expansion(self):
        outcome, passed = replay.summarize(*results())
        self.assertTrue(passed)
        self.assertEqual(len(outcome["qa"]), 9)
        self.assertEqual(len(outcome["schemas"]), 14)
        remaining = outcome["remaining_qa"]
        self.assertEqual(len(remaining), 359)
        self.assertEqual(remaining, sorted(set(remaining)))
        self.assertNotIn("never-export", json.dumps(outcome))

    def test_preserve_partial_results_without_one_sided_credit(self):
        for state in ("pending", "skipped", "failed", "setup_error"):
            report, qa, schemas = results(state)
            key = next(iter(qa["ce"]))
            output, passed = replay.summarize(report, qa, schemas)
            self.assertFalse(passed)
            self.assertEqual(output["qa"][key], {"ce": state, "forge": "passed", "covered": False})
            self.assertIn(key, output["remaining_qa"])
            self.assertEqual(sum(row["covered"] for row in output["qa"].values()), 8)
            self.assertEqual(sum(row["covered"] for row in output["schemas"].values()), 13)
            self.assertEqual(output["schema_counts"]["forge"]["failed"], 1)
            self.assertEqual(output["counts"]["ce"][state], 1)
            self.assertEqual(output["counts"]["forge"][state], 0)

    def test_partial_run_logs_only_verified_candidate_fields_and_paired_counts(self):
        data = results("failed")
        data[0]["candidate"]["run_id"] = "123a2"
        summary = StringIO()
        with redirect_stdout(StringIO()) as log, self.assertRaises(ValueError):
            replay.write_results(*data, summary)
        self.assertNotIn("never-export", log.getvalue())
        identity, totals = map(json.loads, log.getvalue().splitlines())
        self.assertEqual(identity, {
            "stage": "qa.candidate", "round": "A", "paired_qa": 8,
            "candidate": {"revision": "b" * 40, "binary_sha256": "c" * 64,
                          "ce_revision": replay.PIN, "run_id": "123a2", "browser": "chrome"},
        })
        saved = json.loads(summary.getvalue().split("```json\n")[1].split("```")[0])
        self.assertEqual(identity["candidate"], saved["candidate"])
        self.assertEqual(totals, {"qa": saved["counts"], "schemas": saved["schema_counts"],
                                  "remaining_qa": 360, "paired_schemas": 13})

    def test_invalid_candidate_never_reaches_the_job_log_or_summary(self):
        for field in ("binary_sha256", "revision", "ce_revision", "run_id", "browser"):
            data = results()
            data[0]["candidate"][field] = "never-export"
            summary = StringIO()
            with self.subTest(field=field), redirect_stdout(StringIO()) as log, self.assertRaises(ValueError):
                replay.write_results(*data, summary)
            self.assertEqual(log.getvalue(), "")
            self.assertEqual(summary.getvalue(), "")

    def test_each_record_must_match_the_exact_cases_under_its_suite_and_target(self):
        for mode in ("qa_native_api", "schemas"):
            for change in (
                lambda row: row.update(expected=0),
                lambda row: row.update(status="failed"),
                lambda row: row.update(command_exit=1),
                lambda row: row.update(cases=[]),
                lambda row: row["cases"][0].update(status="pending"),
                lambda row: row["cases"][0].update(id=row["cases"][1]["id"]),
                lambda row: row["cases"][0].update(id="never-export"),
            ):
                report, qa, schemas = results()
                row = next(r for r in report["results"] if r["mode"] == mode and r["target"] == "ce")
                change(row)
                with self.subTest(mode=mode, mutation=change), self.assertRaises(ValueError):
                    replay.summarize(report, qa, schemas)

    def test_recorded_cases_match_the_paired_driver(self):
        report, qa, schemas = results()
        report["results"] = []
        with tempfile.TemporaryDirectory() as work, patch("builtins.print"):
            root = Path(work)
            args = replay.SimpleNamespace(output=root)
            path = root / "never-export"
            path.write_text("synthetic observation")
            for target in replay.qa_report.TARGETS:
                replay.paired.record(args, report["results"], "schemas", target, schemas[target], path, path, 0)
                for suite, ids in report["qa_plan"]["suites"].items():
                    cases = {key: qa[target][key] for key in ids}
                    replay.paired.record(args, report["results"], "qa_native_" + suite, target, cases, path, path, 0)
                replay.paired.check(report["results"], "performance", target, None, None)
        result, passed = replay.summarize(report, qa, schemas)
        self.assertTrue(passed)
        self.assertNotIn("never-export", json.dumps(result))

    def test_setup_error_can_have_a_timeout_or_no_report(self):
        report, qa, schemas = results()
        ids = report["qa_plan"]["suites"]["api"]
        row = next(r for r in report["results"] if r["mode"] == "qa_native_api" and r["target"] == "ce")
        row.update(status="failed", cases=[{"id": key, "status": "setup_error"} for key in ids])
        report["rspec_sha256"]["ce"]["api"] = None
        qa["ce"].update(dict.fromkeys(ids, "setup_error"))
        for code in (0, 1, 124):
            row["command_exit"] = code
            output, passed = replay.summarize(report, qa, schemas)
            self.assertFalse(passed)
            self.assertEqual(output["counts"]["ce"]["setup_error"], 2)
            self.assertEqual(sum(row["covered"] for row in output["qa"].values()), 7)

    def test_incomplete_or_unbound_results_fail_closed(self):
        for mutate in (
            lambda r, q, s: r["candidate"].update(ce_revision="0" * 40),
            lambda r, q, s: r["results"].pop(),
            lambda r, q, s: r["results"].append(r["results"][0]),
            lambda r, q, s: r["results"].append(r["results"][0] | {"target": "unknown"}),
            lambda r, q, s: r["results"].append(r["results"][0] | {"mode": "unknown"}),
            lambda r, q, s: r["rspec_sha256"]["ce"].update(api=None),
            lambda r, q, s: r["qa_plan"]["suites"]["api"].clear(),
            lambda r, q, s: q["forge"].popitem(),
            lambda r, q, s: s["ce"].clear(),
        ):
            data = results()
            mutate(*data)
            with self.assertRaises(ValueError):
                replay.summarize(*data)

    def test_allow_only_the_lab_peer_and_loopback(self):
        private = {"FORGE_TEST_CE_URL": "http://127.0.0.1:8080", "QA_TOKEN": "fixture-root",
                   "QA_PEER_USERNAME": "rollbackpeer", "QA_PEER_PASSWORD": "peer-password",
                   "QA_PEER_TOKEN": "fixture-peer"}
        url, env = replay.ce_target(private)
        self.assertEqual(url, private["FORGE_TEST_CE_URL"])
        self.assertNotIn("fixture-root", env.values())
        for changes in ({"FORGE_TEST_CE_URL": "https://example.invalid"}, {"QA_PEER_USERNAME": "root"},
                        {"QA_PEER_TOKEN": "fixture-root"}, {"FORGE_TEST_CE_URL": "http://127.0.0.1:80@other"}):
            with self.assertRaises(ValueError):
                replay.ce_target(private | changes)

    def test_native_factories_get_fresh_public_parents_on_both_disposable_targets(self):
        base = "http://127.0.0.1:8080"
        private = {"FORGE_TEST_CE_URL": base, "QA_TOKEN": "fixture-root", "QA_PEER_USERNAME": "rollbackpeer",
                   "QA_PEER_PASSWORD": "peer-password", "QA_PEER_TOKEN": "fixture-peer"}
        name = "native-fixture"
        group = {"name": name, "path": name, "visibility": "public"}
        with patch.object(replay.secrets, "token_hex", return_value="fixture"), \
                patch.object(replay, "api", return_value=(201, group)) as post:
            origin, env, sandbox = replay.ce_sandbox(private)
            self.assertEqual((origin, sandbox), (base, name))
            post.assert_called_once_with(base, "fixture-peer", "/groups", "POST", group)
            self.assertNotIn("fixture-root", env.values())
            for response in ((200, group), (201, group | {"visibility": "private"}), (201, group | {"path": "other"})):
                post.return_value = response
                with self.assertRaises(ValueError):
                    replay.ce_sandbox(private)
        report = {"qa_plan": {"suites": {}}}
        for target, address in (("ce", base), ("forge", None)):
            with patch.object(replay.paired, "target_checks", return_value=({}, {})) as checks:
                replay.measure(target, Path("."), None, env if address else {}, report, name, address)
                args = checks.call_args.args[0]
                self.assertEqual((args.ce_qa_group, args.ce_qa_group_visibility), (name, "public"))
                if address is None:
                    local = nullcontext((None, {}, base, "tester", "local-token"))
                    with patch.object(replay.paired, "disposable_server", return_value=local), \
                            patch.object(subprocess, "run"), patch.object(replay.paired, "api", return_value=(201, group)) as create:
                        with replay.paired.qa_target(args, False, {}) as (_, child, _):
                            self.assertEqual(child["QA_NO_ADMIN_ENV"], "true")
                        create.assert_called_once_with(base, "local-token", "/groups", "POST", group)
                        create.return_value = (201, group | {"visibility": "private"})
                        with self.assertRaises(RuntimeError), replay.paired.qa_target(args, False, {}):
                            self.fail("unexpected private sandbox")

    def test_native_sandbox_rejects_non_loopback_before_using_any_credential(self):
        args = replay.SimpleNamespace(ce_qa_group="native-fixture", ce_qa_group_visibility="public")
        with patch.object(replay, "api") as ce, patch.object(replay.paired, "api") as forge, \
                patch.object(subprocess, "run") as command:
            for base in ("http://other:80", "http://127.0.0.1:80@other", "http://127.0.0.1:80/x",
                         "http://127.0.0.1:0", "http://127.0.0.1:65536", "https://127.0.0.1:443"):
                with self.assertRaises(ValueError):
                    replay.ce_sandbox({"FORGE_TEST_CE_URL": base})
                local = nullcontext((None, {}, base, "tester", "local-token"))
                with patch.object(replay.paired, "disposable_server", return_value=local), self.assertRaises(RuntimeError):
                    with replay.paired.qa_target(args, False, {}):
                        self.fail("unexpected external QA target")
            ce.assert_not_called()
            forge.assert_not_called()
            command.assert_not_called()

    def test_local_target_receives_no_inherited_credentials_or_preload(self):
        with patch.dict(os.environ, {"QA_TOKEN": "never-export", "SPEC_OPTS": "skip",
                                     "RUBYOPT": "never-export", "GITHUB_TOKEN": "never-export"}):
            root = Path("/tmp/fixture")
            with replay.isolated(replay.environment(root, root, root / "binary")):
                self.assertNotIn("never-export", os.environ.values())
                self.assertNotIn("SPEC_OPTS", os.environ)
                self.assertEqual(os.environ["BUNDLE_FROZEN"], "true")
            self.assertEqual(os.environ["QA_TOKEN"], "never-export")

    def test_independent_offline_source_trees(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "source"
            source.mkdir()
            env = replay.environment(root, root, root / "binary")

            def git(*args):
                return subprocess.check_output(["git", "-C", source, *args], env=env, text=True).strip()

            git("init", "-q")
            paths = ["qa/Gemfile.lock", "gems/gitlab-utils/fixture", "lib/gitlab_edition.rb",
                     "config/bundler_setup.rb", "spec/fixtures/api/schemas/issue.json"]
            for name in paths + ["outside/fixture"]:
                file = source / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("fixture")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
            git("sparse-checkout", "set", "qa", "config", "gems", "lib", "spec/fixtures/api/schemas")
            with replay.isolated(env), patch.object(replay, "PIN", git("rev-parse", "HEAD")):
                for side in ("ce", "forge"):
                    tree = replay.source_tree(root, root / side, env)
                    self.assertTrue(all((tree / name).is_file() for name in paths))
                    self.assertFalse((tree / "outside").exists())
                    sentinel = tree / "qa/temporary-state"
                    self.assertFalse(sentinel.exists())
                    sentinel.write_text("private")

    def test_inventory_failure_reports_only_the_step_and_failure_category(self):
        for failure, category in (
            (subprocess.CalledProcessError(1, ["secret-command"], stderr=b"secret-stderr"), "exit"),
            (subprocess.TimeoutExpired(["secret-command"], 300), "timeout"),
            (OSError("secret-path"), "start"),
        ):
            with self.subTest(category=category), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                env = replay.environment(root, root, root / "binary")
                log = StringIO()
                with patch.object(replay.subprocess, "run", side_effect=[None, failure]), \
                        patch.object(replay.qa_report, "declarations") as collect, \
                        redirect_stdout(log), self.assertRaises(type(failure)):
                    replay.capture(root, root, env, "secret-base")
                collect.assert_not_called()
                self.assertEqual(log.getvalue().splitlines(), [
                    "QA inventory api dry-run started", "QA inventory api metadata started",
                    f"QA inventory api metadata failed ({category})",
                ])

    def test_capture_is_dry_and_uses_pinned_declarations(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            env = replay.environment(root, root, root / "binary")
            with patch.object(replay.subprocess, "run") as invoke, \
                    patch.object(replay.qa_report, "declarations", return_value=(declarations(), {})):
                plan = replay.capture(root, root, env, "http://127.0.0.1:8080")
            self.assertEqual(len(plan["declarations"]), 368)
            self.assertEqual(invoke.call_count, 4)
            for call in invoke.call_args_list:
                command = call.args[0]
                self.assertEqual(call.kwargs["env"]["QA_RSPEC_DRY_RUN"], "true")
                self.assertNotIn("QA_RSPEC_DRY_RUN", env)
                self.assertIn("20261", command)
                self.assertNotEqual("--dry-run" in command, "--test-metadata-only" in command)


if __name__ == "__main__":
    unittest.main()
