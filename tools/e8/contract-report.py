#!/usr/bin/env python3
"""Check an E8 report against the pinned CE inventory and emit one TSV row per contract."""

import argparse
import csv
import subprocess
import json
import sys
from collections import Counter
from pathlib import Path


def catalogs(fixtures):
    ids = json.loads((fixtures / "ce-19.6.2-contract-ids.json").read_bytes())
    rest = json.loads((fixtures / "ce-19.6.2-registered-routes.json").read_bytes())
    ids["rest"] = [" ".join(pair) for pair in rest["routes"]]
    with (fixtures / "ce-web-routes.tsv").open(encoding="utf-8", newline="") as web:
        ids["web"] = [f"{r['family']}/{r['state']}" for r in csv.DictReader(web, delimiter="\t")]
    return ids


def description(coverage, name):
    if name in coverage["scenarios"]:
        spec = coverage["scenarios"][name]
        return spec["client"], spec["roles"], spec["expected"], [spec[k] for k in "AB"]
    extra = coverage["supplemental"]
    spec = extra["contracts"][name]
    expected = "HTTP " + ", ".join(map(str, spec["http"]))
    if spec.get("expected"):
        expected += " / " + spec["expected"]
    return extra["client"], spec["roles"], expected, [extra[k][name] for k in "AB"]


def rows(coverage, ids):
    inventory = coverage["inventory"]
    if inventory.keys() != ids.keys():
        raise ValueError("inventory families differ")
    for family, keys in ids.items():
        group = inventory[family]
        links = dict(group["mappings"])
        contracts = group["contracts"]
        if len(set(keys)) != len(keys) or group["total"] != len(keys):
            raise ValueError(f"{family}: inventory size or uniqueness")
        if len(links) != len(group["mappings"]) or not links.keys() <= contracts.keys() <= set(keys):
            raise ValueError(f"{family}: duplicate, missing or unknown contract")
        if group["unmapped"] != len(keys) - len(links):
            raise ValueError(f"{family}: incorrect unmapped count")
        totals = {k: Counter(dict.fromkeys(("covered", "failed", "skipped", "missing"), 0))
                  for k in "AB"}
        for key in keys:
            # Publication may omit unassigned rows. Never infer a result for a mapped row.
            if key not in links:
                client = roles = expected = name = ""
                entry = {"A": "missing", "B": "missing"}
            else:
                name = links[key]
                client, roles, expected, (a, b) = description(coverage, name)
                if not client or not roles or not expected or "missing" in (a, b):
                    raise ValueError(f"{family}/{key}: incomplete scenario")
                entry = {"A": a, "B": b, "scenario": name}
            if contracts.get(key, entry) != entry:
                raise ValueError(f"{family}/{key}: conflicting verdict or scenario")
            for k, counts in totals.items():
                if entry[k] not in counts:
                    raise ValueError(f"{family}/{key}: unknown verdict")
                counts[entry[k]] += 1
            if isinstance(roles, list):
                roles = ", ".join(roles)
            yield family, key, entry["A"], entry["B"], name, roles, expected, client
        for k, counts in totals.items():
            if dict(counts) != group[k]:
                raise ValueError(f"{family}: incorrect totals in {k}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="E8 report, static inventory or original candidate input")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--inventory", action="store_true", help="Export the static catalog without results")
    mode.add_argument("--candidate", type=Path, metavar="RECORD", help="Require a separate lab receipt")
    parser.add_argument("--evaluator", type=Path, help="Trusted local E8 executable for --candidate")
    parser.add_argument("--access-log", type=Path, help="Private ce-access.yml comparison step output for --candidate")
    args = parser.parse_args()
    if bool(args.candidate) != bool(args.evaluator):
        parser.error("--candidate and --evaluator must be used together")
    if args.access_log and not args.candidate:
        parser.error("--access-log requires --candidate")
    import candidate

    fixtures = Path(__file__).resolve().parents[2] / "tests/fixtures/ce-19.6.2"
    try:
        ids = catalogs(fixtures)
        if args.candidate:
            result = candidate.evaluate(args.report, args.candidate, args.evaluator, rows, ids, access_log=args.access_log)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["verdict"] == "GO" else 1
        report = json.loads(args.report.read_bytes(), object_pairs_hook=candidate.unique)
        if args.inventory != (report.get("kind") == "inventory"):
            raise ValueError("use --inventory only with an inventory export")
        results = list(rows(report["coverage"], ids))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, subprocess.SubprocessError) as error:
        if args.candidate:
            # Paths, client output and malformed evidence may contain private data.
            print(json.dumps({**candidate.SUMMARY, "verdict": "NO-GO",
                              "reason": "invalid or incomplete candidate evidence"}))
            return 2
        sys.exit(f"Invalid exchange inventory: {error}")
    output = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    if args.inventory:
        output.writerow(["family", "contract", "scenario", "roles", "expected", "client", "applicability"])
        for family, key, _, _, *mapping in results:
            output.writerow([family, key, *(mapping if mapping[0] else ["unassigned"] * 4), "required"])
    else:
        output.writerow(["family", "contract", "A", "B", "scenario", "roles", "expected", "client"])
        output.writerows(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
