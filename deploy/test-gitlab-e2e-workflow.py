"""Check GitLab QA routing, artifacts and failure handling without running a lab."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/gitlab-e2e.yml"


class Workflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.jobs = cls.workflow["jobs"]

    def test_isolation(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        events = self.workflow.get("on", self.workflow.get(True))
        self.assertEqual(set(events), {"pull_request", "push", "workflow_dispatch", "schedule"})
        self.assertEqual(events["push"]["branches"], ["main"])
        self.assertTrue(events["schedule"])
        self.assertNotIn("secrets.", WORKFLOW.read_text())
        for job in self.jobs.values():
            self.assertEqual(job["runs-on"], "ubuntu-24.04")
            self.assertIn("timeout-minutes", job)
            for step in job["steps"]:
                self.assertNotIn("continue-on-error", step)
                action = step.get("uses", "")
                if action and not action.startswith("./"):
                    self.assertRegex(action, r"@[a-f0-9]{40}$")
                if action.startswith("actions/checkout@"):
                    self.assertFalse(step["with"]["persist-credentials"])
                if "run" in step:
                    subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)

    def test_plan(self):
        script = next(s["run"] for s in self.jobs["plan"]["steps"] if s.get("id") == "select")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, "options")
            for event, ref, requested, expected in (
                ("pull_request", "pull/1/merge", "all", ("gitcrab", "ordinary")),
                ("push", "heads/main", "all", ("gitcrab", "ordinary")),
                ("push", "heads/other", "all", None),
                ("workflow_dispatch", "heads/main", "orchestrated", ("both", "orchestrated")),
                ("workflow_dispatch", "heads/other", "orchestrated", None),
                ("schedule", "heads/main", "ordinary", ("both", "all")),
                ("workflow_dispatch", "heads/main", "smtp", ("both", "smtp")),
                ("workflow_dispatch", "heads/main", "smtp\ntarget=both", None),
                ("workflow_dispatch", "heads/other", "smtp", None),
                ("workflow_dispatch", "heads/other", "ordinary", ("gitcrab", "ordinary")),
            ):
                with self.subTest(event=event, ref=ref, requested=requested):
                    out.write_text("")
                    env = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF=f"refs/{ref}",
                               GITHUB_REPOSITORY="git-rust/git-crab", GITHUB_OUTPUT=str(out),
                               REQUEST_TARGET="gitcrab" if requested == "ordinary" else "both",
                               REQUEST_SUITE=requested)
                    run = subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=env)
                    self.assertEqual(run.returncode == 0, expected is not None)
                    if expected:
                        selected = dict(line.split("=", 1) for line in out.read_text().splitlines())
                        self.assertEqual((selected["target"], selected["suite"]), expected)

    def matrix(self, suite, event="workflow_dispatch"):
        scripts = {s["id"]: s["run"] for s in self.jobs["plan"]["steps"] if "id" in s}
        root = WORKFLOW.parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, "options")
            env = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/main",
                       GITHUB_REPOSITORY="git-rust/git-crab",
                       GITHUB_SHA=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
                       GITHUB_OUTPUT=str(out), REQUEST_TARGET="both", REQUEST_SUITE=suite, SHARD_COUNT="12",
                       QA_BROWSER="chrome", QA_SEED="20261")
            subprocess.run(["bash", "-c", scripts["select"]], cwd=root, env=env, check=True)
            selected = dict(line.split("=", 1) for line in out.read_text().splitlines())
            env.update(TARGET=selected["target"], SUITE=selected["suite"])
            subprocess.run(["bash", "-c", scripts["plan"]], cwd=root, env=env, check=True)
            data = dict(line.split("=", 1) for line in out.read_text().splitlines())
            return data["build"], json.loads(data["matrix"])["include"]

    def test_schedule_includes_both_servers_and_all_kinds_of_examples(self):
        build, jobs = self.matrix("ordinary", event="schedule")
        self.assertEqual(build, "true")
        for target in ("gitlab", "gitcrab"):
            profiles = {job["profile"] for job in jobs if job["target"] == target}
            self.assertLessEqual({"ordinary", "pending", "migrations", "repository_storage", "blocked"}, profiles)
        self.assertFalse(any(job["prepare"] for job in jobs if job["profile"] == "blocked"))

    def test_storage_skips_only_the_unavailable_candidate(self):
        build, jobs = self.matrix("repository_storage")
        self.assertEqual(build, "false")
        self.assertEqual({job["target"] for job in jobs}, {"gitlab", "gitcrab"})
        active = [(job["target"], job["profile"]) for job in jobs if job["prepare"]]
        self.assertEqual(active, [("gitlab", "repository_storage")])
        self.assertEqual(self.jobs["build"]["if"], "needs.plan.outputs.build == 'true'")
        prepare = next(step for step in self.jobs["shards"]["steps"] if step.get("id") == "prepare")
        self.assertEqual(prepare["if"], "matrix.prepare")

    def test_orchestrated_pairs_services_and_runs_migrations(self):
        build, jobs = self.matrix("orchestrated")
        self.assertEqual(build, "true")
        for target in ("gitlab", "gitcrab"):
            side = [job for job in jobs if job["target"] == target]
            self.assertFalse({"ordinary", "pending"} & {job["profile"] for job in side})
            active = [job["profile"] for job in side if job["prepare"]]
            self.assertEqual(active.count("migrations"), 2)
            self.assertLessEqual({"smtp", "webhooks", "metrics", "service_ping_disabled"}, set(active))
            self.assertEqual("repository_storage" in active, target == "gitlab")

    def test_offline_checks_run_independently(self):
        unit = self.jobs["unit"]
        self.assertNotIn("unit", self.jobs["shards"]["needs"])
        self.assertIn("unit", self.jobs["report"]["needs"])
        self.assertIn("python3 -B -m unittest discover -s deploy/gitlab_e2e -t .", json.dumps(unit))
        self.assertIn("needs.unit.result", json.dumps(self.jobs["report"]))

    def test_original_ce_checks_do_not_inherit_the_dispatch_environment(self):
        checks = [step["run"] for step in self.jobs["unit"]["steps"] if "env -i " in step.get("run", "")]
        for script in ("deploy/test-ce-native-qa.py", "deploy/test-ce-design-qa.py",
                       "tests/compat/test_qa_report.py", "deploy/test-ce-profiles.py"):
            self.assertTrue(any(script in check for check in checks), script)

    def test_gems_cache_has_one_writer_on_main(self):
        steps = self.jobs["shards"]["steps"]
        restore = next(s for s in steps if s.get("id") == "gems")
        save, = [s for s in steps if s.get("uses", "").startswith("actions/cache/save@")]
        self.assertNotIn("github.ref", restore["with"]["key"])
        self.assertEqual(save["with"]["key"], "${{ steps.gems.outputs.cache-primary-key }}")
        self.assertEqual(restore["with"]["path"], save["with"]["path"])
        for guard in ("github.event_name != 'pull_request'", "github.ref == 'refs/heads/main'",
                      "matrix.shard == 1", "matrix.target == 'gitcrab'", "steps.gems.outputs.cache-hit != 'true'"):
            self.assertIn(guard, save["if"])

    def test_browser_setup_and_reset_precede_every_runnable_shard(self):
        steps = self.jobs["shards"]["steps"]
        ids = {step["id"]: i for i, step in enumerate(steps) if "id" in step}
        run = next(i for i, step in enumerate(steps) if "--mode run" in step.get("run", ""))
        self.assertLess(ids["browser"], ids["gems"])
        self.assertLess(ids["gems"], ids["prepare"])
        self.assertLess(ids["prepare"], ids["preflight"])
        self.assertLess(ids["preflight"], run)
        bootstrap = steps[ids["browser"]]
        self.assertEqual(bootstrap["if"], "matrix.prepare && env.QA_BROWSER == 'chrome'")
        self.assertIn("bash deploy/prepare-gitlab-qa-browser.sh", bootstrap["run"])
        self.assertIn("bash deploy/test-prepare-gitlab-qa-browser.sh", json.dumps(self.jobs["unit"]))
        preflight = steps[ids["preflight"]]
        self.assertEqual(preflight["if"], "matrix.prepare")
        self.assertIn('bash deploy/check-gitlab-qa-browser.sh "$RUNNER_TEMP/qa"', preflight["run"])
        self.assertIn("steps.preflight.outcome != 'success'", steps[run]["env"]["SETUP_FAILED"])

    def test_setup_failure_records_unstarted_examples_in_both_browsers(self):
        run = next(s["run"] for s in self.jobs["shards"]["steps"] if "--mode run" in s.get("run", ""))
        for browser in ("chrome", "firefox"):
            with self.subTest(browser=browser), tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, GITHUB_EVENT_NAME="pull_request", TARGET="gitcrab", SUITE="ordinary",
                           SHARD_COUNT="12", SHARD="1", QA_BROWSER=browser, QA_SEED="20261", RUNNER_TEMP=tmp,
                           SETUP_FAILED="true", RETRY_FAILED="true")
                result = subprocess.run(["bash", "-c", run], cwd=WORKFLOW.parents[2], env=env)
                self.assertEqual(result.returncode, 2)
                artifact, = Path(tmp, "results").glob("result-*.json")
                records = json.loads(artifact.read_text())["records"]
                self.assertTrue(records)
                self.assertTrue(all(r["status"] == "setup_error" and not r["started"] for r in records))

    def test_cleanup_is_bounded_even_when_cancelled(self):
        steps = self.jobs["shards"]["steps"]
        cleanup, = [s for s in steps if "rm -rf" in s.get("run", "")]
        self.assertEqual(cleanup["if"], "always()")
        self.assertLessEqual(cleanup["timeout-minutes"], 2)
        self.assertIn("/qa-browser", cleanup["run"])

    def test_failure_and_artifact_boundaries(self):
        self.assertEqual(WORKFLOW.read_text().count("cargo build --locked"), 1)
        shards = self.jobs["shards"]
        self.assertFalse(shards["strategy"]["fail-fast"])
        self.assertEqual(shards["strategy"]["max-parallel"], 12)
        run = next(s for s in shards["steps"] if "--mode run" in s.get("run", ""))
        self.assertIn("steps.prepare.outcome", run["env"]["SETUP_FAILED"])
        self.assertIn("--setup-failed", run["run"])
        self.assertIn("--retry-failed", run["run"])
        self.assertIn("always()", run["if"])
        report = self.jobs["report"]
        self.assertIn("always()", report["if"])
        self.assertIn("GITHUB_STEP_SUMMARY", json.dumps(report))
        for job, names in ((shards, {"result-*.json"}),
                           (report, {"report.md", "report.json", "report.html", "junit.xml", "summary.md"})):
            upload, = [s for s in job["steps"] if s.get("uses", "").startswith("actions/upload-artifact@")]
            self.assertIn("always()", upload["if"])
            self.assertEqual(upload["with"]["if-no-files-found"], "error")
            self.assertEqual({Path(p).name for p in upload["with"]["path"].splitlines()}, names)


if __name__ == "__main__":
    unittest.main()
