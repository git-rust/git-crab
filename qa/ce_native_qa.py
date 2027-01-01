"""Run unmodified, pinned GitLab QA and REST contracts in one isolated candidate round."""
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from ce_lab import disposable, qa_browser, require
from ce_profiles import candidate

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/compat"))
import qa_catalog
import qa_failures
import qa_report
import replacement_report as paired
from run import PIN, REST_SCHEMAS, api, git, smoke

SUITES = {"api": 2, "browser": 1, "issue-create": 1, "issue-edit-close": 2, "repository-clone": 2, "mr-create": 1}
OUTCOMES = {"passed", "failed", "pending", "skipped", "setup_error"}
# Pinned QA creates public subgroups for the API, clone and MR examples.
SANDBOX_VISIBILITY = "public"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def trusted_revision():
    revision = git(ROOT, "rev-parse", "HEAD")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_SHA") == revision and re.fullmatch("[a-f0-9]{40}", revision)
            and Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT
            and not git(ROOT, "status", "--porcelain"))
    require(git(ROOT / "tools/ce", "rev-parse", "HEAD") == git(ROOT, "rev-parse", "HEAD:tools/ce"))
    return revision


def environment(root, bundle, binary):
    # No inherited runner credentials, test selectors, external clients or preload hooks.
    return {
        "PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root), "LANG": "C.UTF-8",
        "FORGE_BIN": str(binary), "FORGE_GRAVATAR_ENABLED": "false", "FORGE_SENDMAIL": "/bin/false",
        "GIT_LFS_SKIP_SMUDGE": "1", "GIT_ALLOW_PROTOCOL": "file:http", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
        "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
        "SE_OFFLINE": "true", "SE_AVOID_STATS": "true", "WEBDRIVER_HEADLESS": "true",
        "QA_CREATE_UNIQUE_TEST_USERS": "false", "QA_NO_ADMIN_ENV": "true",
        "BUNDLE_PATH": str(bundle / "gems"), "BUNDLE_FROZEN": "true",
        "NATIVE_QA_RUBY": str(bundle / "ruby/bin/ruby"), "RUBY": str(bundle / "ruby/bin/ruby"),
        "NATIVE_QA_BUNDLE": str(bundle / "ruby/bin/bundle"),
    }


@contextmanager
def isolated(env):
    # replacement_report starts each local PostgreSQL cluster using os.environ.
    previous = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(env)
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


def ce_target(private):
    base = private["FORGE_TEST_CE_URL"]
    require(paired.loopback_origin(base))
    user, password, token = (private["QA_PEER_" + name] for name in ("USERNAME", "PASSWORD", "TOKEN"))
    require(user == "rollbackpeer" and password and token and token != private["QA_TOKEN"])
    return base, {"QA_USERNAME": user, "QA_TOKEN": token, "GITLAB_USERNAME": user,
                  "GITLAB_PASSWORD": password, "GITLAB_QA_ACCESS_TOKEN": token}


def ce_sandbox(private):
    base, account = ce_target(private)
    group = "native-" + secrets.token_hex(8)
    code, created = api(base, account["QA_TOKEN"], "/groups", "POST",
                        {"name": group, "path": group, "visibility": SANDBOX_VISIBILITY})
    require(code == 201 and created["path"] == group and created["visibility"] == SANDBOX_VISIBILITY)
    return base, account, group


def source_tree(bundle, root, env):
    # Each side writes QA state only to its own disposable worktree.
    root.mkdir(mode=0o700)
    checkout = root / "source"
    source = bundle / "source"
    require(git(source, "rev-parse", "HEAD") == PIN and not git(source, "remote"))
    subprocess.run(["git", "-C", source, "worktree", "add", "--detach", "--no-checkout", checkout, PIN],
                   capture_output=True, check=True, env=env, timeout=120)
    subprocess.run(["git", "-C", checkout, "sparse-checkout", "set", "qa", "config", "gems", "lib",
                    "spec/fixtures/api/schemas"], capture_output=True, check=True, env=env, timeout=120)
    subprocess.run(["git", "-C", checkout, "checkout", "--detach", PIN],
                   capture_output=True, check=True, env=env, timeout=180)
    require(git(checkout, "rev-parse", "HEAD") == PIN and not git(checkout, "status", "--porcelain"))
    return checkout


def capture(upstream, work, env, base):
    qa = upstream / "qa"
    metadata = ROOT / "tools/ce/qa/qa_metadata.rb"
    args = [env["NATIVE_QA_RUBY"], env["NATIVE_QA_BUNDLE"], "exec", "ruby", "bin/qa", "Test::Instance::All", base]
    dry = env | {"QA_RSPEC_DRY_RUN": "true", "BUNDLE_GEMFILE": str(qa / "Gemfile")}
    for suite in qa_catalog.DIRECTORIES:
        specs = "qa/specs/features/" + suite
        steps = {
            "dry-run": ["--", specs, "--dry-run", "--seed", "20261", "--format", "QA::Support::JsonFormatter",
                        "--out", work / f"{suite}.json"],
            "metadata": ["--test-metadata-only", "--", specs, "--seed", "20261", "--require", metadata,
                         "--format", "GitRustQAMetadata", "--out", work / f"{suite}.metadata.json"],
        }
        for step, options in steps.items():
            label = f"QA inventory {suite} {step}"
            print(label, "started", flush=True)
            try:
                subprocess.run([*args, *options], cwd=qa, env=dry, check=True, capture_output=True, timeout=300)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
                # The command, paths and captured streams may contain private lab data.
                if isinstance(error, subprocess.TimeoutExpired):
                    category = "timeout"
                elif isinstance(error, subprocess.CalledProcessError):
                    category = "exit"
                else:
                    category = "start"
                print(label, f"failed ({category})", flush=True)
                raise
    print("Checking pinned QA inventory digests and example IDs", flush=True)
    declarations, sources = qa_report.declarations(work, upstream)
    print("Checking QA suite selectors and counts", flush=True)
    suites = qa_report.selection(declarations)
    require({name: len(ids) for name, ids in suites.items()} == SUITES)
    return {"declarations": declarations, "declaration_sources": sources, "suites": suites}


def browser_diagnostics(target, suite, ids, qa, failures):
    # Revalidate the private file at the public log boundary. Never relay an ID or free text.
    if target not in qa_report.TARGETS or suite not in qa_failures.BROWSER_STEPS or not isinstance(failures, dict):
        return
    allowed = {
        "failure_kind": {"unknown", *qa_failures.FAILURE_KINDS.values()},
        "failure_step": {"unknown", *qa_failures.BROWSER_STEPS[suite].values(), *qa_failures.HOOK_STEPS.values()},
        "failure_frame": {"spec", "hook", "other", "empty"},
        "failure_source": {"single", "primary", "stock"},
    }
    for index, key in enumerate(ids, 1):
        row = failures.get(key)
        if (qa.get(key) == "failed" and isinstance(row, dict) and row.keys() == allowed.keys()
                and all(isinstance(row[k], str) and row[k] in options for k, options in allowed.items())):
            print(json.dumps({"stage": "qa.failure", "target": target, "suite": suite,
                              "example": index, **row}), flush=True)


def measure(target, root, source, env, report, group, base=None):
    require((target == "ce" and base and paired.loopback_origin(base)) or (target == "forge" and base is None))
    args = SimpleNamespace(ce_base=base, ce_qa_group=group, ce_qa_group_visibility=SANDBOX_VISIBILITY,
                           upstream=source, output=root, performance=False)
    credentials = (env["QA_TOKEN"], env["GITLAB_PASSWORD"]) if base else ()
    with isolated(env):
        qa, schemas = paired.target_checks(args, target, env, report, credentials)
    # Retain hashes of RSpec's original JSON, never its raw failures.
    fingerprints = {}
    for suite, ids in report["qa_plan"]["suites"].items():
        observed = paired.read_json(root / target / f"native-{suite}" / "report.json")
        if observed:
            require(observed.get("browser") == report["candidate"]["browser"] == env["QA_BROWSER"])
        checksum = observed.get("rspec_json_sha256")
        if not isinstance(checksum, str) or not re.fullmatch("[a-f0-9]{64}", checksum):
            require(all(qa[key] == "setup_error" for key in ids))
            checksum = None
        fingerprints[suite] = checksum
        browser_diagnostics(target, suite, ids, qa, observed.get("browser_failures"))
    report.setdefault("rspec_sha256", {})[target] = fingerprints
    return qa, schemas


def verify_record(row, cases):
    expected = [{"id": key, "status": cases[key]} for key in sorted(cases)]
    passed = all(status == "passed" for status in cases.values())
    require(type(row.get("expected")) is int and row["expected"] == len(cases)
            and row.get("cases") == expected and row.get("status") == ("passed" if passed else "failed"))
    # Timeouts and missing reports produce setup errors even if a wrapper exited zero.
    require(type(row.get("command_exit")) is int
            and ("setup_error" in cases.values() or row["command_exit"] == int(not passed)))


def counts(observations):
    totals = Counter(observations.values())
    return {state: totals[state] for state in sorted(OUTCOMES)}


def summarize(report, qa, schemas):
    # Emit only predeclared IDs, statuses, numeric totals and evidence digests.
    plan = report["qa_plan"]["suites"]
    selected = {key for examples in plan.values() for key in examples}
    require({name: len(ids) for name, ids in plan.items()} == SUITES)
    require(set(qa) == set(schemas) == {"ce", "forge"})
    for target in qa_report.TARGETS:
        require(set(qa[target]) == selected and set(schemas[target]) == set(REST_SCHEMAS))
        require(set(qa[target].values()) <= OUTCOMES and set(schemas[target].values()) <= OUTCOMES)
    declarations = report["qa_plan"]["declarations"]
    require(sorted(declarations) == qa_report.pinned_ids() and qa_report.selection(declarations) == plan)
    require(report["candidate"]["ce_revision"] == PIN and report["round"] == "A")
    require(re.fullmatch("[a-f0-9]{40}", report["candidate"]["revision"]))
    require(re.fullmatch("[a-f0-9]{64}", report["candidate"]["binary_sha256"]))
    require(re.fullmatch("[0-9]{1,24}a[0-9]{1,12}", report["candidate"]["run_id"]))
    joined = qa_report.join(declarations, plan, qa, schemas)
    outcomes = {key: joined["qa"][key] for key in sorted(selected)}
    require(report["candidate"]["browser"] in ("chrome", "firefox"))
    candidate = {key: report["candidate"][key] for key in ("run_id", "revision", "binary_sha256", "ce_revision", "browser")}
    dry_run = {key: declarations[key]["lab_dry_run"] for key in sorted(selected)}
    require(set(dry_run.values()) <= {"selected", "pending", "excluded"})
    result = {"candidate": candidate, "round": report["round"], "dry_run": dry_run,
              "expected_per_side": {"qa": SUITES, "schemas": len(REST_SCHEMAS)},
              "qa": outcomes, "schemas": joined["schemas"], "remaining_qa": joined["remaining_qa"],
              "counts": {target: counts(qa[target]) for target in qa_report.TARGETS},
              "schema_counts": {target: counts(schemas[target]) for target in qa_report.TARGETS},
              "evidence": {}, "rspec_sha256": {}}
    records = [row for row in report["results"] if row["mode"] != "performance"]
    require(all(row["target"] in qa_report.TARGETS for row in records))
    for target in qa_report.TARGETS:
        expected = {"schemas": schemas[target]}
        for suite, ids in plan.items():
            expected["qa_native_" + suite] = {key: qa[target][key] for key in ids}
        rows = [row for row in records if row["target"] == target]
        require(len(rows) == len(expected) and {row["mode"] for row in rows} == expected.keys())
        for row in rows:
            verify_record(row, expected[row["mode"]])
            require(re.fullmatch("[a-f0-9]{64}", row["evidence_sha256"]))
        result["evidence"][target] = {row["mode"]: row["evidence_sha256"] for row in rows}
        result["rspec_sha256"][target] = {}
        for suite, ids in plan.items():
            checksum = report["rspec_sha256"][target][suite]
            require((checksum is None and all(qa[target][key] == "setup_error" for key in ids))
                    or (isinstance(checksum, str) and re.fullmatch("[a-f0-9]{64}", checksum)))
            result["rspec_sha256"][target][suite] = checksum
    return result, all(row["covered"] for row in [*outcomes.values(), *joined["schemas"].values()])


def write_results(report, qa, schemas, file):
    summary, passed = summarize(report, qa, schemas)
    print("## Native QA and REST contracts\n\n```json", json.dumps(summary, indent=2), "```", sep="\n", file=file)
    # Keep the existing totals line stable for readers of the step log.
    print(json.dumps({"stage": "qa.candidate", "round": summary["round"], "candidate": summary["candidate"],
                      "paired_qa": sum(row["covered"] for row in summary["qa"].values())}), flush=True)
    print(json.dumps({"qa": summary["counts"], "schemas": summary["schema_counts"],
                      "remaining_qa": len(summary["remaining_qa"]),
                      "paired_schemas": sum(row["covered"] for row in summary["schemas"].values())}), flush=True)
    require(passed)


def exercise():
    os.chdir(ROOT)
    os.umask(0o077)
    require(__debug__)
    revision = trusted_revision()
    binary, _ = candidate(False)
    require(Path(smoke.BINARY) == binary)
    run_id = os.environ["GITHUB_RUN_ID"] + "a" + os.environ["GITHUB_RUN_ATTEMPT"]
    require(re.fullmatch("[0-9]{1,24}a[0-9]{1,12}", run_id))
    bundle = Path(os.environ["RUNNER_TEMP"]) / "paired-native"
    require(bundle.is_absolute() and not bundle.resolve().is_relative_to(ROOT))
    ce_revision = git(bundle / "source", "rev-parse", "HEAD")
    require(ce_revision == PIN)
    selected = qa_browser(bundle)
    report = {"candidate": {"browser": selected["QA_BROWSER"], "revision": revision, "binary_sha256": digest(binary), "ce_revision": ce_revision,
                            "run_id": run_id}, "round": "A", "results": []}
    print("Checking the native QA and schema inputs", flush=True)
    qa, schemas = {}, {}
    with tempfile.TemporaryDirectory(prefix="native-contracts-") as directory:
        root = Path(directory)
        common = environment(root, bundle, binary) | selected
        with isolated(common):
            sources = {side: source_tree(bundle, root / side, common) for side in qa_report.TARGETS}
        with disposable(peer=True) as private:
            with isolated(common):
                base, account, group = ce_sandbox(private)
            env = common | account
            print("Checking pinned QA declarations and dry-run selection", flush=True)
            report["qa_plan"] = capture(sources["ce"], root, env, base)
            print("Checking CE schemas and native examples", flush=True)
            qa["ce"], schemas["ce"] = measure("ce", root, sources["ce"], env, report, group, base)
        print("Checking GitCrab schemas and native examples", flush=True)
        qa["forge"], schemas["forge"] = measure("forge", root, sources["forge"], common, report, group)
        require(trusted_revision() == revision and digest(binary) == report["candidate"]["binary_sha256"])
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            write_results(report, qa, schemas, file)


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Native CE QA failed. Review the last completed stage and any recorded case outcomes.")
