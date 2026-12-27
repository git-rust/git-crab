"""Plan the pinned compatibility slice and join strictly per-case observations."""
from collections import Counter
import hashlib
import json

import native
import qa_catalog
from run import HERE, PIN, REST_SCHEMAS, valid_run_id


FIXTURES = HERE.parent / "fixtures/ce-19.6.2"
SELECTION = ("api", "browser", "issue-create", "issue-edit-close", "repository-clone", "mr-create")
TARGETS = ("ce", "forge")


def pinned_ids():
    ids = json.loads((FIXTURES / "ce-19.6.2-contract-ids.json").read_bytes())["qa"]
    reference = json.loads((FIXTURES / "ce-qa-19.6.2.json").read_bytes())
    digest = hashlib.sha256(("\n".join(ids) + "\n").encode()).hexdigest()
    if (ids != sorted(set(ids)) or len(ids) != reference["counts"]["declared"]
            or digest != reference["declaration_ids_sha256"]):
        raise ValueError("Pinned QA inventory is inconsistent")
    return ids


def declarations(directory, upstream):
    reference = json.loads((FIXTURES / "ce-qa-19.6.2.json").read_bytes())
    for name in qa_catalog.DIRECTORIES:
        digest = hashlib.sha256((directory / f"{name}.metadata.json").read_bytes()).hexdigest()
        if digest != reference["declaration_sources"][name]["extended_metadata_sha256"]:
            raise ValueError(f"Unrecognized pinned QA declarations for {name}")
    rows, sources = qa_catalog.examples(directory, {}, qa_catalog.LAB_SERVICES, upstream)
    if sorted(rows) != pinned_ids():
        raise ValueError("QA examples do not match the pinned inventory")
    return rows, sources


def selection(rows, suites=SELECTION):
    plan, seen = {}, set()
    for suite in suites:
        selectors, expected = native.SUITES[suite]
        ids = []
        for selector in selectors:
            selected = [key for key, row in rows.items() if qa_catalog.matches_selector(row, selector)]
            if not selected:
                raise ValueError(f"No declaration for {selector}")
            ids.extend(selected)
        if seen.intersection(ids) or len(set(ids)) != len(ids):
            raise ValueError(f"QA selection overlap in {suite}")
        if len(ids) != expected:
            raise ValueError(f"Expected {expected} examples in {suite}, selected {len(ids)}")
        plan[suite] = sorted(ids)
        seen.update(ids)
    return plan


def native_cases(report, target, suite, declarations, ids, command_exit):
    invalid = dict.fromkeys(ids, "setup_error")
    if (target not in TARGETS or report.get("target") != target or report.get("upstream") != PIN
            or report.get("mode") != "upstream_qa" or report.get("setup")
            or report.get("runner") != qa_catalog.SUITE or report.get("specs") != native.SUITES[suite][0]):
        return invalid
    try:
        cases = qa_catalog.by_id(report["results"])
        if set(cases) != set(ids):
            return invalid
        if any(cases[key]["full_description"] != declarations[key]["description"] for key in ids):
            return invalid
        statuses = {key: cases[key]["status"] for key in ids}
        counts = Counter(statuses.values())
        if set(counts) - {"passed", "failed", "pending", "skipped"}:
            return invalid
        # A statically skipped example need not have run its before hook.
        started = Counter(report["examples"])
        required = Counter(row["full_description"] for row in cases.values() if row["status"] in ("passed", "failed"))
        if not required <= started <= Counter(row["full_description"] for row in cases.values()):
            return invalid
        if not qa_catalog.valid_rspec_evidence(report, len(ids), failed=counts["failed"],
                                               pending=counts["pending"] + counts["skipped"]):
            return invalid
        # The Python wrapper also fails a pending-only run, even though RSpec exits zero.
        if type(command_exit) is not int or command_exit != int(counts["passed"] != len(ids)):
            return invalid
        return statuses
    except (KeyError, TypeError, ValueError):
        return invalid


def matches_run(report, candidate, round_name):
    return (candidate.get("ce_revision") == PIN and valid_run_id(candidate.get("run_id"))
            and report.get("run_id") == candidate["run_id"]
            and round_name in ("A", "B") and report.get("round") == round_name)


def schema_cases(report, target, candidate, round_name, command_exit):
    invalid = dict.fromkeys(REST_SCHEMAS, "setup_error")
    if (target not in TARGETS or report.get("target") != target or type(command_exit) is not int
            or report.get("gitlab_ce") != PIN or not matches_run(report, candidate, round_name)):
        return invalid
    if target == "ce" and any(key in report for key in ("forge", "binary_sha256", "source_dirty")):
        return invalid
    if target == "forge" and (report.get("forge") != candidate["revision"]
                              or report.get("binary_sha256") != candidate["binary_sha256"]
                              or report.get("source_dirty") is not False):
        return invalid
    try:
        checks = report["checks"]
        cases = {row["schema"]: row for row in checks}
        if len(cases) != len(checks) or set(cases) != set(REST_SCHEMAS):
            return invalid
        if any(not isinstance(row["errors"], list) or type(row["http"]) is not int for row in checks):
            return invalid
        result = {key: "failed" if row["errors"] or row["http"] != 200 else "passed"
                  for key, row in cases.items()}
        return result if command_exit == int("failed" in result.values()) else invalid
    except (KeyError, TypeError, ValueError):
        return invalid


def join(declarations, plan, qa, schemas):
    selected = {key for suite in plan.values() for key in suite}
    if not selected <= declarations.keys() or len(selected) != sum(map(len, plan.values())):
        raise ValueError("Unknown or overlapping QA selections")
    for evidence, allowed in ((qa, selected), (schemas, set(REST_SCHEMAS))):
        for side, observations in evidence.items():
            if side not in TARGETS or not observations.keys() <= allowed:
                raise ValueError("Unexpected target or case outside the paired selection")

    def pair(evidence, key, missing):
        outcomes = {target: evidence.get(target, {}).get(key, missing) for target in TARGETS}
        return {**outcomes, "covered": all(value == "passed" for value in outcomes.values())}

    examples = {key: pair(qa, key, "setup_error" if key in selected else "not_selected")
                for key in sorted(declarations)}
    return {"qa": examples, "schemas": {key: pair(schemas, key, "setup_error") for key in sorted(REST_SCHEMAS)},
            "remaining_qa": [key for key, outcome in examples.items() if not outcome["covered"]]}
