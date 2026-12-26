"""Cross-reference DB Swap cases with the pinned CE inventory, offline.

This describes the reach of a sample. It cannot certify a route or an installation.
No response payloads, private URLs or credentials are written to the index.
"""
import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import sys

import compare
import lab

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parent))
from rest_contract_catalog import CE_REVISION, normalize_ce_path  # noqa: E402

FIXTURES = HERE.parents[1] / "fixtures" / "ce-19.6.2"
VERSION = "19.6.2"
KINDS = {"rest", "graphql_operations", "graphql_roots", "qa", "page_entry", "web_state"}


def unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate JSON key")
        data[key] = value
    return data


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def catalog(root=FIXTURES):
    rest = read(root / "ce-19.6.2-registered-routes.json")
    pages = read(root / "ce-page-entries.json")
    if ((rest["version"], rest["release"], rest.get("revision", lab.PIN)) != (VERSION, "CE", lab.PIN)
            or (pages["version"], pages["ce_revision"]) != (VERSION, lab.PIN)):
        raise ValueError("Wrong reference catalog")
    ids = read(root / "ce-19.6.2-contract-ids.json")
    ids["rest"] = [method + " " + normalize_ce_path(path) for method, path in rest["routes"]]
    ids["page_entry"] = pages["entries"]
    with (root / "ce-web-routes.tsv").open(encoding="utf-8", newline="") as stream:
        ids["web_state"] = [r["family"] + "/" + r["state"] for r in csv.DictReader(stream, delimiter="\t")]
    if set(ids) != KINDS:
        raise ValueError("Incomplete CE inventory")
    for keys in ids.values():
        if not keys or not all(isinstance(k, str) and k for k in keys) or len(set(keys)) != len(keys):
            raise ValueError("Missing or duplicated CE identifiers")
    return ids


def is_response(case):
    return (case.get("kind") == "rest" and type(case.get("status")) is int
            and 100 <= case["status"] <= 599 and "body" in case and isinstance(case.get("headers"), dict))


def diagnostic(phase, cases, name):
    """Recognize only extra records emitted when the planned workload cannot finish."""
    row = cases[name]
    if name in {"git", "git.ssh", "issues", "mr"} or (phase == "replay" and name == "auth.revoke"):
        return (row.get("kind") == "skip" and row.get("ok") is False
                and isinstance(row.get("reason"), str) and bool(row["reason"]))
    if (phase != "replay" or "issues.next" in cases or name not in {"replay.existing", "replay.write"}
            or "replay.existing" not in cases):
        return False
    # A transport error still produces a diagnostic even without a response.
    return type(row.get("ok")) is bool and (is_response(row) or (
        row.get("kind") == "rest" and type(row.get("status")) is int and row["status"] == 0
        and not row["ok"] and row.get("headers") == {} and "body" in row and row["body"] is None))


def assess(data):
    if (data["ce"] != CE_REVISION or data["ce"] != lab.PIN or data["image"] != lab.IMAGE
            or data["version"] != VERSION or data.get("source_dirty") is not False
            or not re.fullmatch("[a-f0-9]{40}", data["gitcrab"])
            or not re.fullmatch("[a-f0-9]{64}", data["binary_sha256"])):
        raise ValueError("Run must identify a clean build and the pinned CE image")
    plan = read(HERE / "cases.json")
    if data["expected"] != plan or set(data["runs"]) != set(compare.TARGETS):
        raise ValueError("Use the matching workload and all four targets")
    ids = catalog()
    mapping = read(HERE / "rest-cases.json")
    if (not set(mapping) <= set(plan["seed"] + plan["replay"])
            or not set(mapping.values()) <= set(ids["rest"])):
        raise ValueError("Stale REST case map")
    planned = {}
    for phase, targets in compare.PAIRS.items():
        expected = set(plan[phase])
        for target in targets:
            run = data["runs"][target]
            if run["phase"] != phase:
                raise ValueError("Unexpected workload phase")
            cases = {}
            for name, result in run["cases"].items():
                if name not in expected:
                    if run["started"] is True and diagnostic(phase, run["cases"], name):
                        continue
                    raise ValueError("Unexpected workload case")
                if result.get("kind") == "rest" and name not in mapping:
                    raise ValueError("REST case has no route mapping")
                cases[name] = result
            planned[target] = {**run, "cases": cases}
    # Recompute outcomes from the observations. Never trust a saved summary.
    pairs = {phase: compare._pair(phase, planned, names, []) for phase, names in plan.items()}
    index = {}
    for phase, targets in compare.PAIRS.items():
        matched = defaultdict(list)
        counts = Counter()
        for case in plan[phase]:
            if case not in mapping:
                continue
            outcome = pairs[phase]["cases"][case]["result"]
            responses = [planned[t]["cases"].get(case, {}) for t in targets]
            if outcome not in ("missing", "blocked", "skipped") and not all(map(is_response, responses)):
                outcome = "incomplete"
            counts[outcome] += 1
            matched[mapping[case]].append({"case": case, "outcome": outcome})
        observed = {k for k, cases in matched.items() if any(
            x["outcome"] in ("passed", "failed") for x in cases)}
        differing = {k for k in observed if any(x["outcome"] == "failed" for x in matched[k])}
        index[phase] = {
            "rest_cases": dict(counts), "observed_routes": len(observed),
            "routes_with_failures": len(differing), "cases_by_route": dict(sorted(matched.items())),
            "without_paired_response": sorted(set(ids["rest"]) - observed),
        }
    return {
        "gitcrab": data["gitcrab"], "binary_sha256": data["binary_sha256"],
        "ce": data["ce"], "version": data["version"],
        "inventory": {k: len(v) for k, v in ids.items()},
        "phases": index,
        "workload_counts": {k: p["counts"] for k, p in pairs.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    try:
        index = assess(read(args.results))
    except (OSError, KeyError, AttributeError, IndexError, TypeError, ValueError):
        parser.error("Cannot reconcile this result with the pinned workload and inventory")
    print(json.dumps(index, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
