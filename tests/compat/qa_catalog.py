"""Index original CE QA declarations against a disposable lab's verified runs."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from run import PIN


SUITE = "bin/qa Test::Instance::All"
DIRECTORIES = ("api", "browser_ui")
BROWSER_CLIENTS = {
    "chrome": "stock GitLab QA (requested browser Chrome)",
    "firefox": "stock GitLab QA (requested browser Firefox)",
    None: "stock GitLab QA (browser unspecified)",
}
SELECTION_FILTERS = {
    "orchestrated": "The instance runner excludes the orchestrated tag by default",
    "geo": "The instance runner excludes the geo tag outside Geo environments",
}
ENVIRONMENT_REQUIREMENTS = {
    "requires_admin": "Requires QA_CAN_TEST_ADMIN_FEATURES and an instance administrator",
    "requires_git_protocol_v2": "Requires QA_CAN_TEST_GIT_PROTOCOL_V2 and Git protocol v2",
    "requires_praefect": "Requires QA_CAN_TEST_PRAEFECT and a Praefect cluster",
    "skip_signup_disabled": "The instance runner excludes signup scenarios when signup is disabled",
    "skip_live_env": "The instance runner excludes this tag for GitLab.com",
    "skip_dedicated": "The instance runner excludes this tag on Dedicated",
    "skip_cells": "The instance runner excludes this tag on Cells",
    "skip_fips_env": "Use a test environment without FIPS mode for this QA example",
}
PROBE_SERVICES = {
    "api/4_verify/job_downloads_artifacts_spec.rb": ["project_runner", "artifacts"],
    "api/4_verify/file_variable_spec.rb": ["project_runner"],
    "browser_ui/5_package/package_registry/generic_repository_spec.rb": ["project_runner", "generic_packages"],
}
CATEGORY_SERVICES = {"container_registry": "container_registry", "gitaly": "gitaly", "pages": "pages", "cell": "cells"}
TAG_SERVICES = {
    "smtp": "mail", "registry": "container_registry", "gitaly_cluster": "praefect",
    "requires_praefect": "praefect", "repository_storage": "additional_repository_storage",
    "geo": "geo", "jira": "jira", "github": "github", "oauth": "oauth_provider",
    "ldap": "ldap", "object_storage": "object_storage", "external_api_calls": "external_fixture",
}
SOURCE_SERVICES = {
    "project_runner": re.compile(r"\b(?:create|build)\s*\(\s*:(?:project|group|instance)_runner\b|\bResource::Runner\b"),
    "git_storage": re.compile(r"\bGit::Repository\.perform\b"),
    "background_effect": re.compile(r"\b(?:wait_for_push|wait_for_import(?:_completion)?|wait_for_migration)\b"),
}
LAB_SERVICES = {
    "gitaly": "local", "git_storage": "local", "background_effect": "local_workers",
    "project_runner": "per_project", "artifacts": "local", "generic_packages": "local",
    "container_registry": "disabled", "object_storage": "disabled", "mail": "sendmail_executable_absent",
}
SERVICE_VERIFICATION = {
    "gitaly": "Use a local storage on the pinned CE and the corresponding Forge Git repository (#43).",
    "git_storage": "Create a throwaway repository and compare Git objects, refs and permissions after push (#43).",
    "background_effect": "Wait for the declared Gitaly callback, event or import result on both targets and verify the resulting state (#47).",
    "project_runner": "Register an official 19.6.0 project Runner, assign a unique tag and verify the selected job and trace (#34).",
    "artifacts": "Upload and read the declared artifact with the isolated Runner and compare the file (#38).",
    "generic_packages": "Publish and download the declared version and compare bytes (#31).",
    "container_registry": "Enable an isolated OCI registry and auth on both targets, then repeat login, push and pull with a disposable image (#29).",
    "object_storage": "Repeat this example with isolated S3-compatible buckets on the target and compare the uploaded and downloaded data (#43).",
    "mail": "Enable an SMTP capture service and assert recipient, subject and event for the stock QA example (#37).",
    "pages": "Enable a separate Pages service and domain, deploy via a project Runner and fetch the resulting page (#42).",
    "praefect": "Deploy a test Gitaly Cluster, run the storage-specific example and compare any supported Forge failure and recovery behavior (#47).",
    "additional_repository_storage": "Add a second test storage and verify move or replication against the target storage configuration (#43).",
    "geo": "Use the Geo topology required by the original QA context and record applicability to the CE migration target (#42).",
    "cells": "Use the required disposable Cells topology and record whether the scenario applies to the CE migration target (#42).",
    "jira": "Use the stock QA Jira integration with an isolated test tenant and verify its callback or import effect (#42).",
    "github": "Use an authorized synthetic source repository and check the imported data on the target (#42).",
    "oauth_provider": "Configure a test identity provider and verify the callback with a synthetic account (#18).",
    "ldap": "Provide the isolated test directory required by the original QA scenario (#18).",
    "external_fixture": "Inspect the example's external client or fixture declaration and provision a synthetic target service or package source.",
}
PENDING_VERIFICATION = {
    "gitlab_migration_large_project_spec.rb": "Use the import-metrics job and synthetic source GitLab project; compare imported project data and timing (#42).",
    "import_large_github_repo_spec.rb": "Use the import-metrics job with an authorized synthetic GitHub repository; compare imported refs and timing (#42).",
    "rate_limits_spec.rb": "Use a disposable Omnibus QA profile with the original QA_RUN_TYPE and verify the documented status and retry headers under the configured rate limit.",
    "pull_container_registry_image_spec.rb": "Use the original staging QA context with an isolated image, or the matching self-managed registry scenario for the CE deployment (#29).",
}
EXAMPLES = re.compile(r"(\d+) examples?, (\d+) failures?(?:, (\d+) pending)?")
STARTED = re.compile(r"Starting test: ([^\r\n]+)")


def read(path):
    contents = path.read_bytes()
    return json.loads(contents), sha256(contents).hexdigest()


def by_id(examples):
    rows = {row["id"]: row for row in examples}
    if not rows or len(rows) != len(examples):
        raise ValueError("Missing declarations or duplicate RSpec example IDs")
    return rows


def matches_selector(row, selector):
    path, separator, line = selector.partition(":")
    return (row["file"] == path.removeprefix("./")
            and (not separator or (line.isdecimal() and str(row["line"]) == line)))


def flag_names(metadata):
    flag = metadata.get("feature_flag")
    names = flag.get("name") if isinstance(flag, dict) else flag
    return [] if names is None else names if isinstance(names, list) else [names]


def examples(directory, flag_states, services, upstream=None):
    result, sources = {}, {}
    for directory_name in DIRECTORIES:
        selected, selected_hash = read(directory / f"{directory_name}.json")
        extended, extended_hash = read(directory / f"{directory_name}.metadata.json")
        active = by_id(selected["examples"])
        all_rows = by_id(extended)
        if active.keys() - all_rows.keys() or result.keys() & all_rows.keys():
            raise ValueError(f"Inconsistent RSpec metadata for {directory_name}")
        # Only the extended metadata is byte-pinned. Reconcile the lab-specific
        # RSpec dry run before using it to classify selected and pending examples.
        if any(row.get("full_description") != all_rows[key]["full_description"]
               or row.get("status") not in ("passed", "pending") for key, row in active.items()):
            raise ValueError(f"Inconsistent RSpec dry-run example for {directory_name}")
        expected = {"example_count": len(active), "failure_count": 0,
                    "pending_count": sum(row["status"] == "pending" for row in active.values()),
                    "errors_outside_of_examples_count": 0}
        summary = selected.get("summary")
        if not isinstance(summary, dict) or any(type(summary.get(key)) is not int or summary[key] != value
                                                for key, value in expected.items()):
            raise ValueError(f"Inconsistent RSpec dry-run summary for {directory_name}")
        sources[directory_name] = {"default_dry_run_sha256": selected_hash, "extended_metadata_sha256": extended_hash}
        source_services = {}
        for example_id, row in all_rows.items():
            selected_row = active.get(example_id)
            tags = row["declared_tags"]
            file = example_id.partition("[")[0].removeprefix("./")
            if not re.fullmatch(r"qa/specs/features/(?:api|browser_ui)/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.rb", file):
                raise ValueError(f"Invalid pinned QA example path {file}")
            relative_file = file.removeprefix("qa/specs/features/")
            category = row.get("feature_category") or "unknown"
            links = {name: {"relationship": "spec_fixture"} for name in PROBE_SERVICES.get(relative_file, ())}
            if category in CATEGORY_SERVICES:
                links[CATEGORY_SERVICES[category]] = {"relationship": "feature_category"}
            if upstream is not None:
                if file not in source_services:
                    source = (upstream / "qa" / file).read_text(encoding="utf-8")
                    source_services[file] = {name: [i for i, line in enumerate(source.splitlines(), 1) if marker.search(line)]
                                             for name, marker in SOURCE_SERVICES.items()}
                for name, lines in source_services[file].items():
                    if lines:
                        links[name] = {"relationship": "source_file", "lines": lines}
            for tag in tags:
                if tag in TAG_SERVICES:
                    relation = "deployment_variant" if tag == "object_storage" else "qa_tag"
                    links[TAG_SERVICES[tag]] = {"relationship": relation, "tag": tag}
            related_services = [{"name": name, **details,
                                 "stock_lab_availability": services.get(name, "not_provisioned_in_baseline"),
                                 "verification": SERVICE_VERIFICATION[name]}
                                for name, details in sorted(links.items())]
            pending = selected_row is not None and selected_row["status"] == "pending"
            selection = "excluded" if selected_row is None else "pending" if pending else "selected"
            reason = None
            if selected_row is None:
                reason = {tag: SELECTION_FILTERS[tag] for tag in tags if tag in SELECTION_FILTERS} or "unknown"
            elif pending:
                reason = selected_row.get("pending_message") or "unknown"
            result[example_id] = {
                "id": example_id, "directory": directory_name, "file": file,
                "description": row["full_description"], "feature_category": category,
                "lab_dry_run": selection, "selection_reason": reason, "declared_tags": tags,
                "line": row.get("line"), "environment": row.get("environment", {}),
                "environment_requirements": [ENVIRONMENT_REQUIREMENTS[tag] for tag in tags if tag in ENVIRONMENT_REQUIREMENTS],
                "quarantine": row.get("quarantine"),
                "feature_flag": row.get("feature_flag"),
                "stock_flag_states": {name: flag_states.get(name, "unknown") for name in flag_names(row)},
                "related_services": related_services or "unknown",
                "execution": {"ce": "unknown", "forge": "unknown"},
                "verification": {"runner": SUITE, "rspec_id": example_id.removeprefix("./")},
            }
            if pending:
                result[example_id]["verification"]["environment"] = PENDING_VERIFICATION.get(Path(file).name, reason)
            elif selection == "excluded":
                result[example_id]["verification"]["environment"] = (
                    "Use the upstream QA environment matching the declared tags and conditions, then run this RSpec ID."
                )
    return result, sources


def valid_rspec_evidence(report, examples, *, failed=0, pending=0):
    """Check the JSON formatter's counts and exit alongside the individual outcomes."""
    digest = report.get("rspec_json_sha256")
    summary = report.get("summary")
    expected = {"example_count": examples, "failure_count": failed,
                "pending_count": pending, "errors_outside_of_examples_count": 0}
    return (isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) is not None
            and type(report.get("exit")) is int and report["exit"] == int(bool(failed))
            and isinstance(summary, dict)
            and all(type(summary.get(key)) is int and summary[key] == count for key, count in expected.items()))


def record_execution(rows, reports):
    by_description = defaultdict(list)
    for row in rows.values():
        by_description[row["description"]].append(row)
    evidence = []
    credited = set()
    for target, path in reports:
        path = Path(path)
        report, digest = read(path)
        if target not in ("ce", "forge") or report.get("upstream") != PIN or report.get("runner") != SUITE:
            raise ValueError(f"Expected a pinned native CE or Forge run in {path}")
        if report.get("target", target) != target:
            raise ValueError(f"QA target does not match {target} in {path}")
        if "browser" in report and report["browser"] not in ("chrome", "firefox"):
            raise ValueError("Invalid QA browser")
        mode = "upstream_qa_with_preload" if report.get("setup") else report.get("mode", "upstream_qa")
        summaries = report["rspec"]
        summary = EXAMPLES.fullmatch(summaries[-1]) if summaries else None
        descriptions = report.get("examples")
        log_hash = None
        log_path = path.with_name("rspec.log")
        if descriptions is None and log_path.is_file():
            # Early native.py reports stored example names only in the redacted log.
            log = log_path.read_bytes()
            log_hash = sha256(log).hexdigest()
            descriptions = STARTED.findall(log.decode("utf-8", errors="replace"))
        descriptions = descriptions or []
        asserted_pass = (bool(descriptions) and summary is not None
                         and valid_rspec_evidence(report, len(descriptions))
                         and report.get("target") == target and report.get("mode") == "upstream_qa"
                         and int(summary[1]) == len(descriptions)
                         and int(summary[2]) == 0 and int(summary[3] or 0) == 0)
        observed, unresolved = [], []
        # Legacy names and counts can locate observations but never establish a pass.
        results = report.get("results")
        if not results:
            asserted_pass = False
        if results is not None:
            ids = [row["id"] for row in results]
            if (len(set(ids)) != len(results)
                    or [row["full_description"] for row in results] != descriptions
                    or any(row["status"] != "passed" for row in results)):
                asserted_pass = False
        for index, description in enumerate(descriptions):
            candidates = [row for row in by_description[description]
                          if any(matches_selector(row, spec) for spec in report["specs"])]
            if results is not None:
                example_id = results[index]["id"] if index < len(results) else None
                candidates = [row for row in candidates if row["id"] == example_id]
            if len(candidates) != 1:
                unresolved.append(description)
                continue
            row = candidates[0]
            observed.append(row["id"])
        asserted_pass = asserted_pass and not unresolved and mode == "upstream_qa"
        if asserted_pass:
            for example_id in observed:
                credit = (target, example_id)
                if credit in credited:
                    raise ValueError(f"Duplicate QA credit for {target} {example_id}")
                credited.add(credit)
        evidence.append({
            "target": target, "report_target_label": report.get("target"), "report_sha256": digest,
            "mode": mode, "setup": report.get("setup"),
            "names_log_sha256": log_hash,
            "group_visibility": report.get("group_visibility"),
            "exit": report.get("exit"), "rspec_summary": summaries, "observed_ids": sorted(observed),
            "ambiguous_or_unmatched": sorted(unresolved), "all_observed_passed": asserted_pass,
        })
        if any(spec.removeprefix("./").startswith("qa/specs/features/browser_ui/") for spec in report.get("specs", ())):
            evidence[-1]["requested_browser"] = report.get("browser")
    if len({run["requested_browser"] for run in evidence if "requested_browser" in run}) > 1:
        raise ValueError("Mixed QA browser reports")
    for target, example_id in credited:
        rows[example_id]["execution"][target] = "passed"
    return evidence


def main(args):
    settings, settings_hash = read(args.stock_settings) if args.stock_settings else ({}, None)
    revision = settings.get("revision", "")
    if args.stock_settings and (settings.get("version") != "19.6.2" or settings.get("enterprise") is not False
                                or not re.fullmatch(r"[0-9a-f]{7,40}", revision) or not PIN.startswith(revision)):
        raise ValueError("Expected the pinned GitLab FOSS CE stock settings")
    if args.upstream:
        git = ["git", "-C", str(args.upstream)]
        if (subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip() != PIN
                or subprocess.check_output([*git, "status", "--porcelain", "--untracked-files=no", "--", "qa"], text=True)):
            raise ValueError("Expected the clean pinned GitLab FOSS QA source")
    services = LAB_SERVICES | settings.get("lab_services", {})
    rows, sources = examples(args.declarations, settings.get("feature_flags", {}), services, args.upstream)
    evidence = record_execution(rows, args.native_report or ())
    browser = next((run["requested_browser"] for run in evidence if "requested_browser" in run), None)
    result = {
        "upstream": PIN, "stock_settings_sha256": settings_hash,
        "target_clients": {"api": "stock GitLab QA API and Git clients", "browser_ui": BROWSER_CLIENTS[browser]},
        "lab_services": services, "service_verification": SERVICE_VERIFICATION,
        "declared_flag_observation": settings.get("flag_observation"),
        "service_source": settings.get("service_source"),
        "declaration_sources": sources, "native_runs": evidence,
        "counts": {
            "declared": len(rows), "default_dry_run": dict(Counter(row["lab_dry_run"] for row in rows.values())),
            "with_declared_feature_flag": sum(bool(row["feature_flag"]) for row in rows.values()),
            "with_known_flag_state": sum(any(state != "unknown" for state in row["stock_flag_states"].values())
                                         for row in rows.values()),
            "with_related_services": sum(row["related_services"] != "unknown" for row in rows.values()),
            "execution_passed": {target: sum(row["execution"][target] == "passed" for row in rows.values())
                                 for target in ("ce", "forge")},
        },
        "examples": [rows[key] for key in sorted(rows)],
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--declarations", type=Path, required=True, help="Directory with ordinary and extended QA JSON")
    parser.add_argument("--upstream", type=Path, help="Clean pinned CE checkout for spec-file evidence")
    parser.add_argument("--stock-settings", type=Path, help="Pinned CE settings from the test instance")
    parser.add_argument("--native-report", action="append", nargs=2, metavar=("ce|forge", "REPORT"),
                        help="One report.json from GitLab QA. Repeat for more reports.")
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args())
