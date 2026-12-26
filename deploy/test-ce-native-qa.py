"""Offline-only checks for the hosted native QA and schema runner."""
import json
import os
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ce_native_qa as replay
from test_qa_report import declarations


def results():
    rows = declarations()
    plan = replay.qa_report.selection(rows)
    candidate = {"run_id": "123a1", "revision": "b" * 40, "binary_sha256": "c" * 64,
                 "ce_revision": replay.PIN, "private": "never-export"}
    report = {"qa_plan": {"declarations": rows, "suites": plan}, "round": "A", "candidate": candidate,
              "rspec_sha256": {}, "results": []}
    qa, schemas = {}, {}
    for target in ("ce", "forge"):
        qa[target] = {key: "passed" for suite in plan.values() for key in suite}
        schemas[target] = dict.fromkeys(replay.REST_SCHEMAS, "passed")
        report["rspec_sha256"][target] = dict.fromkeys(plan, "a" * 64)
        for name in ("schemas", *("qa_native_" + s for s in plan)):
            report["results"].append({"target": target, "mode": name, "evidence_sha256": "d" * 64,
                                      "evidence": "never-export"})
    return report, qa, schemas


def prepare(work, profile, *, ruby="3.4.10", bundler="4.0.19", installed=None):
    root = Path(work)
    for command in ("dirname", "mkdir", "awk", "grep", "cut"):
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
            "sha256sum": '[[ $1 == --check || $1 == Gemfile.lock ]]',
            "npm": "true", "ruby": "echo 3.4.10", "make": "true", "gem": "true",
            "bundle": """case "$*" in
                "_4.0.19_ install --jobs 3 --retry 2") [[ $BUNDLE_FROZEN == true ]] ;;
                check) echo checked > "$RUNNER_TEMP/checked" ;;
                --version) echo "$ACTUAL_BUNDLER" ;;
                *) exit 2 ;;
                esac""",
            "google-chrome": "echo Google Chrome 145.0.0.0",
            "chromedriver": "echo ChromeDriver 145.0.0.1",
        })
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
    env["ACTUAL_BUNDLER"] = installed or ""
    return subprocess.run(["/bin/bash", script, profile], env=env, capture_output=True, text=True)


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
            report, qa, schemas = results()
            key = next(iter(qa["ce"]))
            qa["ce"][key] = state
            schemas["forge"][replay.REST_SCHEMAS[0]] = "failed"
            output, passed = replay.summarize(report, qa, schemas)
            self.assertFalse(passed)
            self.assertEqual(output["qa"][key], {"ce": state, "forge": "passed", "covered": False})
            self.assertIn(key, output["remaining_qa"])
            self.assertEqual(sum(row["covered"] for row in output["qa"].values()), 8)
            self.assertEqual(sum(row["covered"] for row in output["schemas"].values()), 13)

    def test_incomplete_or_unbound_results_fail_closed(self):
        for mutate in (
            lambda r, q, s: r["candidate"].update(ce_revision="0" * 40),
            lambda r, q, s: r["results"].pop(),
            lambda r, q, s: r["results"].append(r["results"][0]),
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
