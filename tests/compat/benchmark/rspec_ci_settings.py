"""Verify the exact CE skip-branch-pipelines GraphQL request and response controls."""
import argparse
import os
from pathlib import Path
import subprocess
import tarfile
import textwrap

import ledger
import rspec
import rspec_inherited as native
import rspec_mr_pipelines as family

PROJECT = "swap-lab/mr-pipelines"
RESOURCE = "qa/qa/resource/project.rb"
BLOB = "315d319c6eeec1c719769f5a94f2adb0b2fa29ad"
HARNESS = Path(__file__).with_suffix(".rb").resolve()
FIELD = "skipBranchPipelinesForMrs"
OP = "projectCiCdSettingsUpdate"
SETTINGS = "ciCdSettings"
DEPENDENTS = sorted(key for key, (_, _, _, skip, _) in family.MAPPING.items() if skip)
CONTROL = 'query { project(fullPath: "' + PROJECT + '") { ciCdSettings { keepLatestArtifact } } }'
READ = CONTROL.replace("keepLatestArtifact", FIELD)
REFERENCES = {
    "input": "app/graphql/mutations/ci/project_ci_cd_settings_update.rb#L55",
    "payload": "app/graphql/mutations/ci/project_ci_cd_settings_update.rb#L69",
    "setting": "app/graphql/types/ci/ci_cd_setting_type.rb#L74",
    "read": "app/graphql/types/project_type.rb#L594",
    "persist": "spec/requests/api/graphql/mutations/ci/project_ci_cd_settings_update_spec.rb#L193",
    "default": "db/structure.sql#L29688",
}
# mode -> (requested value, HTTP status, rejected by original helper, strict response valid)
CASES = {
    "enabled": (True, 200, False, True),
    "disabled": (False, 200, False, True),
    "graphql": (True, 200, True, False),
    "operation": (True, 200, True, False),
    "http": (True, 400, True, False),
    "missing": (True, 200, False, False),
    "opposite": (True, 200, False, False),
}


def documents(source, plan):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], source, None, "git")

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE
                   and git("rev-parse", ledger.CE + ":" + RESOURCE).decode().strip() == BLOB
                   and all(plan[name]["ce_blob"] == family.BLOB for name in DEPENDENTS)
                   and len(DEPENDENTS) == 8, "wrong upstream dependencies")
    lines = git("show", ledger.CE + ":" + RESOURCE).decode().splitlines(keepends=True)
    ledger.require(lines[338].strip() == "def change_skip_branch_pipelines_for_mrs(enabled)"
                   and lines[339].strip() == "mutation = <<~GQL" and lines[351].strip() == "GQL", "helper drift")
    template = textwrap.dedent("".join(lines[340:351]))
    ledger.require(template.count("#{full_path}") == template.count("#{enabled}") == 1, "wrong placeholders")
    return {value: template.replace("#{full_path}", PROJECT).replace("#{enabled}", str(value).lower())
            for value in (True, False)}


def project(status, media, body, mode, wanted):
    """Report only fixed error categories, never server messages or raw data."""
    ledger.require(mode in ("control", "read", "write") and (type(wanted) is bool or
                   (mode == "control" and wanted is None)), "invalid measurement")
    mime = (media or "").partition(";")[0].strip().lower()
    valid_json = mime in ("application/json", "application/graphql-response+json")
    issues = []
    hints = set()
    if status != 200:
        issues.append("http")
    if not valid_json or not isinstance(body, dict):
        issues.append("json")
    response = body if isinstance(body, dict) else {}
    if "errors" in response and response["errors"] != []:
        issues.append("graphql_errors")
        errors = response["errors"]
        for item in errors if isinstance(errors, list) else []:
            message = item.get("message") if isinstance(item, dict) else None
            if isinstance(message, str):
                hints.update(name for name in (OP, FIELD, SETTINGS) if name in message)
    data = response.get("data")
    root = OP if mode == "write" else "project"
    node = data.get(root) if isinstance(data, dict) else None
    if not isinstance(node, dict):
        issues.append("missing_root")
        node = {}
    if mode == "write" and node.get("errors") != []:
        issues.append("mutation_errors")
    settings = node.get(SETTINGS)
    name = "keepLatestArtifact" if mode == "control" else FIELD
    if not isinstance(settings, dict) or name not in settings:
        issues.append("missing_field")
        observed = "absent"
    else:
        value = settings[name]
        observed = value if type(value) is bool else "null" if value is None else "wrong_type"
        if type(value) is not bool:
            issues.append("not_boolean")
        elif mode != "control" and value is not wanted:
            issues.append("wrong_value")
    return dict(status=status, json=valid_json, differences=issues, observed=observed, mentioned=sorted(hints))


def check(rows, queries):
    ledger.require(isinstance(rows, list) and [item["name"] for item in rows] == list(CASES), "missing controls")
    checked = {}
    for item in rows:
        mode = item["name"]
        value, code, rejected, valid = CASES[mode]
        ledger.require(item["requested"] is value and type(item["status"]) is int and item["status"] == code
                       and item["query"] == queries[value] and item["rejected"] is rejected, "unexpected QA result")
        seen = project(code, "application/json", item["body"], "write", value)
        ledger.require((not seen["differences"]) is valid, "undetected response fault")
        if mode in ("missing", "opposite", "operation", "graphql"):
            required = {"missing": "missing_field", "opposite": "wrong_value", "operation": "mutation_errors",
                        "graphql": "graphql_errors"}[mode]
            ledger.require(required in seen["differences"], "wrong fault")
        checked[mode] = dict(seen, qa_rejected=rejected, document_sha256=ledger.digest(item["query"].encode()))
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() or args.out.is_symlink() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source)):
        parser.error("keep evidence outside source trees")
    os.umask(0o077)
    scope, plan = rspec.read_plan(args.scope)
    report = family.summary(scope)
    report.update(mode="qa_project_mutation_control", resource_blob=BLOB, references=REFERENCES, stage="documents",
                  dependent_ids=DEPENDENTS, mutation_helper_sha256=ledger.digest(HARNESS.read_bytes()))

    def controls(qa, env, state):
        state["stage"] = "request_controls"
        raw = rspec.command(["bundle", "exec", "ruby", str(HARNESS)], qa, dict(env, BENCHMARK_REPLY="expected"),
                            "saved QA mutation")
        state["controls"] = check(ledger.decode(raw), queries)

    try:
        queries = documents(args.ce_source, plan)
        native.execute(args.ce_source, plan, report, mapping=DEPENDENTS, run_controls=controls,
                       spec=family.SPEC, blob=family.BLOB)
        ledger.require(report["controls"].keys() == CASES.keys(), "incomplete controls")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError):
        report.update(status="blocked")
    else:
        report.update(status="controls_verified", stage="done")
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(report["status"], report["stage"])
    return int(report["status"] != "controls_verified")


if __name__ == "__main__":
    raise SystemExit(main())
