"""Reconcile two full benchmark outputs without accessing either server."""
import argparse
import json
import math
from pathlib import Path
import sys

from compare import PAIRS, TARGETS, active_record_confirmed, copy_error

MEASURES = ("p50_ms", "p95_ms", "p99_ms", "rps", "mean_mib", "peak_mib")


def valid_metrics(row):
    if not isinstance(row, dict):
        return False
    samples = row.get("samples")
    # Each complete cycle samples four paths. Validate both reports before division.
    return (type(samples) is int and samples > 0 and samples % 4 == 0
            and type(row.get("failures")) is int and row["failures"] == 0
            and isinstance(row.get("scope"), str) and bool(row["scope"].strip())
            and all(type(row.get(key)) in (int, float) and 0 < row[key] <= sys.float_info.max for key in MEASURES)
            and row["p50_ms"] <= row["p95_ms"] <= row["p99_ms"]
            and row["mean_mib"] <= row["peak_mib"])


def counts_match(actual, expected):
    return actual == expected and all(type(value) is int for value in actual.values())


def candidate_passed(report):
    """Require the saved verdict and all underlying outcomes to agree."""
    if report.get("passed") is not True or report.get("differences") != []:
        return False
    if report["pairs"].keys() != PAIRS.keys() or report["runs"].keys() != TARGETS.keys():
        return False
    total = 0
    for phase, targets in PAIRS.items():
        pair = report["pairs"][phase]
        cases = pair["cases"]
        if (pair.get("passed") is not True or pair.get("ready") is not True or not cases
                or (pair.get("left"), pair.get("right")) != targets):
            return False
        counts = dict(passed=len(cases), failed=0, skipped=0)
        if not counts_match(pair.get("counts"), dict(counts, missing=0, blocked=0)):
            return False
        for target in targets:
            run = report["runs"][target]
            if (not isinstance(run, dict) or run.get("startup") != "started" or run.get("errors") != []
                    or not counts_match(run.get("counts"), counts)):
                return False
        for case in cases.values():
            if (case.get("result") != "passed" or type(case.get("differences")) is not int
                    or case["differences"] != 0):
                return False
            for target in targets:
                observation = case.get(target)
                if (not isinstance(observation, dict) or observation.get("result") != "passed"
                        or observation.get("schema_errors", []) != []):
                    return False
        total += len(cases)
    return counts_match(report.get("totals"), dict(passed=total, failed=0, skipped=0, missing=0,
                                                   blocked=0, startup_failed=0, startup_blocked=0))


def compare_runs(before, after):
    if any(not before.get(k) or before[k] != after.get(k) for k in ("ce", "version", "image", "schemas")):
        raise ValueError("CE versions, images and schema validation modes must match")
    clean = all(d.get("source_dirty") is False for d in (before, after))
    differences = [d.get("differences") for d in (before, after)]
    observations = {target: [d["runs"].get(target) for d in (before, after)] for target in TARGETS}
    replay_ready = {}
    for target in PAIRS["replay"]:
        replay_ready[target] = all(isinstance(run, dict) and run.get("startup") == "started"
                                   and copy_error(target, run.get("witness")) is None
                                   and (target != "C" or active_record_confirmed(run))
                                   for run in observations[target])
    evidence = {}
    for phase in PAIRS:
        old, new = (d["pairs"][phase] for d in (before, after))
        complete = ((phase != "replay" or all(replay_ready.values()))
                    and all(isinstance(entries, list) for entries in differences)
                    and old.get("ready") is True and new.get("ready") is True and bool(old["cases"])
                    and old["cases"].keys() == new["cases"].keys()
                    and all(c.get("result") in ("passed", "failed") for group in (old, new)
                            for c in group["cases"].values()))
        cases = {}
        for case in sorted(old["cases"].keys() | new["cases"].keys()):
            pair = [p["cases"].get(case, {}).get("result", "missing") for p in (old, new)]
            if pair[0] != pair[1]:
                cases[case] = pair
        paths = [{(e["case"], e["path"]) for e in entries if e["phase"] == phase}
                 for entries in differences] if complete else []
        evidence[phase] = dict(comparable=complete, changes=cases,
                               removed=sorted(paths[0]-paths[1]) if complete else [],
                               added=sorted(paths[1]-paths[0]) if complete else [])
    metrics = {}
    for target, runs in observations.items():
        a, b = [run.get("metrics") if isinstance(run, dict) else None for run in runs]
        if (not replay_ready.get(target, True) or not valid_metrics(a) or not valid_metrics(b)
                or a["samples"] != b["samples"] or a["scope"] != b["scope"]):
            metrics[target] = None
            continue
        changes = {m: (b[m] / a[m] - 1) * 100 for m in MEASURES}
        if not all(map(math.isfinite, changes.values())):
            metrics[target] = None
            continue
        metrics[target] = {m: {"before": a[m], "after": b[m],
                              "change_pct": round(changes[m], 2),
                              "worse": b[m] < a[m] if m == "rps" else b[m] > a[m]}
                           for m in MEASURES}
    return dict(before=before["gitcrab"], after=after["gitcrab"], phases=evidence, metrics=metrics,
                verified=bool(clean and all(e["comparable"] for e in evidence.values()) and candidate_passed(after)
                              and all(group and not any(m["worse"] for m in group.values())
                                      for group in metrics.values())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    result = compare_runs(*(json.loads((folder/"diff.json").read_text())
                            for folder in (args.before, args.after)))
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
