"""Resolve compatibility follow-ups in the public GitCrab repository."""
import argparse
import csv
import json
from pathlib import Path
import re
import subprocess
from urllib.request import urlopen


TITLES = {
    20: "Replace GitCrab’s custom web UI with the GitLab CE frontend",
    22: "[Audit] GitLab CE 19.6.2 replacement readiness and migration decision",
    25: "[P1] Distinguish REST route shape, dynamic dispatch and verified behavior",
    43: "[P1] Connect native GitLab QA examples and REST schemas to the candidate report",
    47: "[P1] Verify and implement the CE merge request rebase contract for protected workflows",
}
# Only the stable key is stored at call sites. Null is a deliberate lack of an owner.
TARGETS = dict.fromkeys("""
    membership credentials git_transport branch_tag_protection repository_history profile
    work_items repository_lifecycle webhooks merge_requests ci_configuration container_registry
    pipeline package_registry integrations instance_administration runner pipeline_schedules
    notifications ci_artifacts_and_variables planning_metadata deployment project_content
    project_transfer_and_publication namespace_lifecycle project_lifecycle groups_namespaces
    users_credentials admin_internal background_jobs
""".split())
REST_SECTIONS = {"project_repository", "project_planning", "project_reviews", "project_ci",
                 "project_registries", "project_other", "instance_runner", "instance_other"}
TARGETS.update(dict.fromkeys(REST_SECTIONS, 25))
TARGETS.update(frontend=20, replacement_audit=22, rest_contracts=25, native_qa=43, rebase=47)

GAPS = {
    "transfer of populated projects": "project_transfer_and_publication",
    "administrative changes beyond the default project limit": "instance_administration",
    "LFS": "git_transport", "protected refs": "branch_tag_protection", "boards": "planning_metadata",
    "merge requests": "merge_requests", "reviews": "merge_requests", "search": "project_content",
    "wiki": "project_content", "snippets": "project_content", "releases": "project_content",
    "attachments": "project_content", "environments": "deployment",
    "Pages": "project_transfer_and_publication", "integrations": "integrations",
    "webhooks": "webhooks", "notifications": "notifications", "background jobs": "background_jobs",
    "import/export": "project_transfer_and_publication", "full paired page inventory": "frontend",
    "native QA and schemas": "native_qa",
}


def followup(key):
    if key not in TARGETS:
        raise ValueError(f"Unknown compatibility tracking key {key!r}")
    number = TARGETS[key]
    if number is not None and number not in TITLES:
        raise ValueError(f"Unverified public issue {number} for {key}")
    return {"key": key, "issue": number}


def verify_issue(number, data):
    if ("pull_request" in data or data.get("number") != number or data.get("title") != TITLES[number]):
        raise ValueError(f"Check the public destination and scope of issue {number}")


def exchange_gaps(root, required):
    companion = root / "tools/ce"
    if not (companion / ".git").exists():
        if required:
            raise ValueError("Run git submodule update --init tools/ce to check the benchmark")
        return GAPS
    pinned = subprocess.check_output(["git", "rev-parse", "HEAD:tools/ce"], cwd=root)
    current = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=companion)
    if current != pinned:
        raise ValueError("Expected the pinned tools/ce revision")
    gaps = json.loads((companion / "benchmark/tools/e8/coverage.json").read_text())["missing"]
    if set(gaps) != GAPS.keys() or len(gaps) != len(GAPS):
        raise ValueError("Check exchange rehearsal gaps against the public tracking map")
    return gaps


def audit(root, *, benchmark=False):
    from rest_contract_catalog import PROBES, RESOURCE_FAMILIES

    for _, _, key, _ in PROBES:
        followup(key)
    for key, _ in RESOURCE_FAMILIES:
        followup(key)
    gaps = exchange_gaps(root, benchmark)
    web = root / "tests/fixtures/ce-19.6.2/ce-web-routes.tsv"
    with web.open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    states = [row["family"] + "/" + row["state"] for row in rows]
    if len(set(states)) != len(rows) or not states:
        raise ValueError("Missing or repeated web states")
    for row in rows:
        if "follow_up" in row or "followup" in row or re.search(r"#\d+", row["gap"]):
            raise ValueError(f"Unexpected web issue reference in {row['family']} {row['state']}")
    return {"web": {**followup("frontend"), "states": states},
            "missing": {label: followup(GAPS[label]) for label in gaps}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", help="Check public GitHub issue titles")
    parser.add_argument("--benchmark", action="store_true", help="Require the pinned tools/ce benchmark")
    args = parser.parse_args()
    try:
        report = audit(Path(__file__).resolve().parents[2], benchmark=args.benchmark)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    if args.online:
        for issue in TITLES:
            with urlopen(f"https://api.github.com/repos/git-rust/git-crab/issues/{issue}", timeout=15) as response:
                verify_issue(issue, json.load(response))
    print(json.dumps(report, indent=2))
