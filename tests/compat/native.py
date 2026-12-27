"""Run the pinned GitLab QA client with its original factories, runner and RSpec examples."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

from run import PIN, ce_tools, api, git, server, smoke, valid_run_id
import qa_failures


SPECS = [
    "qa/specs/features/api/3_create/repository/add_list_delete_branches_spec.rb",
    "qa/specs/features/api/2_plan/closes_issue_via_pushing_a_commit_spec.rb",
]
LOGIN = "qa/specs/features/browser_ui/10_software_supply_chain_security/login/"


ARTIFACT = "qa/specs/features/api/4_verify/job_downloads_artifacts_spec.rb"
FILE_VARIABLE = "qa/specs/features/api/4_verify/file_variable_spec.rb"
USERS = "qa/specs/features/api/9_tenant_scale/users_spec.rb"
PUSH_EVENTS = "qa/specs/features/api/3_create/repository/push_postreceive_idempotent_spec.rb"
ISSUE_SPEC = "qa/specs/features/browser_ui/2_plan/issue/create_issue_spec.rb"
GENERIC_PACKAGE = "qa/specs/features/browser_ui/5_package/package_registry/generic_repository_spec.rb"
MR_PUSH = "qa/specs/features/api/3_create/merge_request/push_options"
WIKI_ROOT = "qa/specs/features/browser_ui/2_plan/project_wiki/"
REPOSITORY_UI = "qa/specs/features/browser_ui/3_create/repository/"
# Use RSpec's block source location (the opening 'do') for every line selector.
# An interior line can run the example but cannot match its declaration metadata.
SUITES = {
    "mr-create": (["qa/specs/features/browser_ui/3_create/merge_request/create_merge_request_spec.rb:22"], 1),
    "mr-create-metadata": (["qa/specs/features/browser_ui/3_create/merge_request/create_merge_request_spec.rb:45"], 1),
    "branch-rules": ([REPOSITORY_UI + "add_new_branch_rule_spec.rb"], 1),
    "protected-tags": ([REPOSITORY_UI + "protected_tags_spec.rb"], 4),
    "mr-download": (["qa/specs/features/browser_ui/3_create/merge_request/view_merge_request_diff_patch_spec.rb"], 2),
    "repository-commit": ([REPOSITORY_UI + "user_views_commit_diff_patch_spec.rb"], 2),
    "repository-template": ([REPOSITORY_UI + "add_file_template_spec.rb"], 1),
    "repository-browser": ([REPOSITORY_UI + "branch_with_unusual_name_spec.rb", REPOSITORY_UI + "push_over_http_spec.rb:6"], 2),
    "repository-clone": ([REPOSITORY_UI + "clone_spec.rb"], 2),
    "local-includes": (["qa/specs/features/browser_ui/4_verify/pipeline/include_local_config_file_paths_with_wildcard_spec.rb"], 1),
    "pipeline-prefill": (["qa/specs/features/browser_ui/4_verify/ci_variable/prefill_variables_spec.rb"], 2),
    "wiki-all": ([WIKI_ROOT+name for name in (
        "project_based_content_creation_spec.rb","project_based_content_manipulation_spec.rb",
        "project_based_directory_management_spec.rb","project_based_file_upload_spec.rb",
        "project_based_list_spec.rb","project_based_page_deletion_spec.rb")],14),
    "mr-push-options": ([MR_PUSH+"_spec.rb", MR_PUSH+"_remove_source_branch_spec.rb"], 3),
    "storage-size": (["qa/specs/features/api/3_create/repository/storage_size_spec.rb"], 1),
    "files": (["qa/specs/features/api/3_create/repository/files_spec.rb"], 2),
    "generic-package": ([GENERIC_PACKAGE], 1),
    "api": (SPECS, 2),
    "browser": ([LOGIN + "log_in_spec.rb"], 1),
    "mfa": ([LOGIN + "log_in_with_2fa_spec.rb", LOGIN + "2fa_recovery_spec.rb"], 2),
    "artifacts": ([ARTIFACT], 1),
    "file-variables": ([FILE_VARIABLE], 2),
    "directory-events": ([USERS, PUSH_EVENTS], 4),
    "issue-template": (["qa/specs/features/browser_ui/2_plan/issue/custom_issue_template_spec.rb"], 1),
    "issue-create": ([f"{ISSUE_SPEC}:25"], 1),
    "issue-owner": (["qa/specs/features/browser_ui/9_tenant_scale/project/project_owner_permissions_spec.rb"], 4),
    "issue-all": ([ISSUE_SPEC], 4),
    "issue-attachment": ([f"{ISSUE_SPEC}:79"], 1),
    "issue-edit-close": ([f"{ISSUE_SPEC}:38", f"{ISSUE_SPEC}:61"], 2),
}


def rspec_json(raw, pending, suite=None, observed=b""):
    """Keep IDs, per-example outcomes and counts. Exceptions can contain private request data."""
    data = json.loads(raw)
    flags = json.loads(pending)
    if not isinstance(flags, list):
        raise ValueError("Invalid pending example list")
    skipped = {}
    for event in flags:
        if (not isinstance(event, dict) or set(event) != {"id", "skipped"}
                or not isinstance(event["id"], str) or type(event["skipped"]) is not bool
                or event["id"] in skipped):
            raise ValueError("Invalid pending example")
        skipped[event["id"]] = event["skipped"]
    results = []
    for row in data["examples"]:
        status = row["status"]
        if not all(isinstance(row[k], str) for k in ("id", "full_description")) or status not in (
                "passed", "failed", "pending"):
            raise ValueError("Invalid RSpec result")
        if status == "pending":
            if row["id"] not in skipped:
                raise ValueError("Missing pending example")
            if skipped.pop(row["id"]):
                status = "skipped"
        results.append({"id": row["id"], "full_description": row["full_description"], "status": status})
    if skipped:
        raise ValueError("Unexpected pending example")
    counts = ("example_count", "failure_count", "pending_count", "errors_outside_of_examples_count")
    result = {"results": results, "summary": {k: data["summary"].get(k) for k in counts},
              "rspec_json_sha256": hashlib.sha256(raw).hexdigest()}
    if suite in qa_failures.BROWSER_STEPS:
        result["browser_failures"] = qa_failures.browser_failures(data["examples"], suite, observed)
    return result


def main(args):
    env = os.environ.copy()
    if "QA_BROWSER" in env and env["QA_BROWSER"] not in ("chrome", "firefox"):
        raise SystemExit("QA_BROWSER must be chrome or firefox")
    if (args.run_id is None) != (args.round is None):
        raise SystemExit("Supply --run-id and --round together")
    if args.run_id is not None and (not valid_run_id(args.run_id) or args.label not in ("ce", "forge") or not args.base):
        raise SystemExit("Paired QA requires a valid run ID, a ce or forge target and --base")
    initialization = ["--require", str(ce_tools.require("qa/qa_preload_user.rb"))] if args.preload_user else []
    checkout = args.upstream.resolve()
    assert git(checkout, "rev-parse", "HEAD") == PIN, "expected GitLab FOSS CE 19.6.2"
    specs, expected_examples = SUITES[args.suite]
    if args.suite in ("artifacts", "file-variables", "generic-package") and not args.base:
        raise SystemExit("Use --base with a disposable instance reachable by the Runner container.")
    qa = checkout / "qa"
    tracked = ["qa", "gems/gitlab-utils", "config/bundler_setup.rb", "lib/gitlab_edition.rb"]
    assert not git(checkout, "status", "--porcelain", "--untracked-files=no", "--", *tracked), "modified QA source"
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    # A previous declaration capture must not silently turn this into another dry run.
    for name in ("QA_RSPEC_DRY_RUN", "SPEC_OPTS", "RSPEC_OPTS"):
        env.pop(name, None)
    ruby = env.get("NATIVE_QA_RUBY") or shutil.which("ruby")
    bundle = env.get("NATIVE_QA_BUNDLE") or shutil.which("bundle")
    if not ruby or not bundle:
        raise SystemExit("Install Ruby with Bundler and the dependencies from qa/Gemfile.lock.")
    with tempfile.TemporaryDirectory(prefix="forge-native-qa-") as temp, contextlib.ExitStack() as stack:
        root = Path(temp)
        if args.base:
            base = args.base.rstrip("/")
            user, password, token = (env[key] for key in ("GITLAB_USERNAME", "GITLAB_PASSWORD", "GITLAB_QA_ACCESS_TOKEN"))
        else:
            base, user, token = stack.enter_context(server(root, env, None))
            password = secrets.token_urlsafe(24)
            subprocess.run([smoke.BINARY, "set-password", user], env=env, check=True, input=(password+"\n").encode())
            if args.suite == "repository-commit":
                smoke.run(smoke.BINARY, "set-primary-email", user, user + "@example.test", env=env)
                smoke.run(smoke.BINARY, "set-commit-email", user, "primary", env=env)
            status, _ = api(base, token, "/groups", "POST", {"name":args.group, "path":args.group, "visibility":args.group_visibility})
            assert status == 201, ("create native QA fixture group", status)
            env.pop("GITLAB_QA_ADMIN_ACCESS_TOKEN", None)
            env["QA_NO_ADMIN_ENV"] = "true"
            if args.instance_admin:
                admin = "qaadmin"
                admin_token = smoke.run(smoke.BINARY, "create-user", admin, env=env).stdout.decode().strip()
                smoke.run(smoke.BINARY, "grant-instance-admin", admin, env=env)
                env.update(GITLAB_QA_ADMIN_ACCESS_TOKEN=admin_token, QA_NO_ADMIN_ENV="false")
        status, group = api(base, token, "/groups/" + quote(args.group, safe=""))
        assert status == 200 and group["visibility"] == args.group_visibility, ("native QA group visibility", status)
        home = root / "home"
        home.mkdir()
        env.update(GITLAB_USERNAME=user, GITLAB_PASSWORD=password, GITLAB_QA_ACCESS_TOKEN=token,
                   GITLAB_SANDBOX_NAME=args.group, QA_CREATE_UNIQUE_TEST_USERS=env.get("QA_CREATE_UNIQUE_TEST_USERS", "false"),
                   WEBDRIVER_HEADLESS="true", HOME=str(home), GIT_CONFIG_GLOBAL=str(home/".gitconfig"),
                   GIT_TERMINAL_PROMPT="0", BUNDLE_GEMFILE=str(qa/"Gemfile"), BUNDLE_FROZEN="true")
        # GitLab QA writes report files in qa/tmp. Serialize access to a shared checkout.
        tmp = qa / "tmp"
        tmp.mkdir(exist_ok=True)
        with (tmp/".forge-qa.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            evidence = root / "rspec.json"
            pending = root / "pending.json"
            failures = root / "failures.jsonl"
            observer = []
            if args.suite in qa_failures.BROWSER_STEPS:
                formatter = Path(__file__).resolve().parents[2] / "deploy/ce_design_failures.rb"
                observer = ["--require", str(formatter), "--format", "GitCrabDesignFailures", "--out", str(failures)]
            command = [ruby, bundle, "exec", "ruby", "bin/qa", "Test::Instance::All", base, "--",
                       *initialization, "--seed", "20261", "--format", "progress", "--format", "json",
                       "--out", str(evidence), "--require", str(Path(__file__).with_name("qa_pending.rb").resolve()),
                       "--format", "GitCrabQAPending", "--out", str(pending), *observer, *specs]
            result = subprocess.run(command, cwd=qa, env=env, text=True, errors="replace",
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
        log = result.stdout
        for secret in [password, token, env.get("GITLAB_QA_ADMIN_ACCESS_TOKEN")]:
            if secret:
                log = log.replace(secret, "[redacted]")
        log = re.sub(r"\x1b\[[0-9;]*m", "", log)
        log = re.sub(r"(?:glpat-|glrt-|glcbt-|fg_)[A-Za-z0-9_-]+", "[redacted]", log)
        summary = re.findall(r"^\d+ examples?, \d+ failures?[^\n]*", log, re.M)
        (output / "rspec.log").write_text(log)
        executed = re.findall(r"Starting test: ([^\r\n]+)", log)
        report = {"examples": executed, "upstream": PIN, "target": args.label, "runner": "bin/qa Test::Instance::All",
                  "specs": specs, "group_visibility":args.group_visibility, "exit": result.returncode, "rspec": summary}
        if "QA_BROWSER" in env:
            report["browser"] = env["QA_BROWSER"]
        if args.run_id is not None:
            report.update(run_id=args.run_id, round=args.round)
        report["mode"] = "upstream_qa_with_preload" if args.preload_user else "upstream_qa"
        try:
            observed = failures.read_bytes() if observer else b""
        except OSError:
            observed = b""
        try:
            report.update(rspec_json(evidence.read_bytes(), pending.read_bytes(), args.suite, observed))
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            report["evidence_error"] = "Missing or malformed RSpec JSON"
        if args.preload_user:
            report["setup"] = "preload the predefined QA user's original API client before examples"
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report))
        if args.suite == "issue-create" and executed != ["Plan Issue creation creates an issue"]:
            return 1
        if args.suite == "issue-edit-close" and set(executed) != {
            "Plan Issue creation closes an issue", "Plan Issue creation creates an issue and updates the description",
        }:
            return 1
        if result.returncode:
            return result.returncode
        counts = report.get("summary", {})
        results = report.get("results", [])
        return int(counts.get("example_count") != expected_examples or len(results) != expected_examples
                   or len({row["id"] for row in results}) != expected_examples
                   or any(counts.get(k) != 0 for k in ("failure_count", "pending_count", "errors_outside_of_examples_count"))
                   or any(row["status"] != "passed" for row in results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("--instance-admin", action="store_true", help="Provision a separate operator-granted admin for a disposable local QA database")
    parser.add_argument("--base", help="Existing disposable server with a test user owning --group")
    parser.add_argument("--preload-user", action="store_true", help="Preload the official QA user client before examples")
    parser.add_argument("--group", default="native-qa-lab")
    parser.add_argument("--group-visibility", choices=("public", "private"), default="public")
    parser.add_argument("--suite", choices=tuple(SUITES), default="api")
    parser.add_argument("--label", default="forge")
    parser.add_argument("--run-id", help="Paired candidate run ID")
    parser.add_argument("--round", choices=("A", "B"), help="Paired candidate round")
    parser.add_argument("--output", type=Path, required=True)
    sys.exit(main(parser.parse_args()))
