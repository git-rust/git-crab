"""Reconcile two full benchmark outputs without accessing either server."""
import argparse
import json
import math
from pathlib import Path
import sys

from compare import PAIRS, active_record_confirmed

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


def compare_runs(before, after):
    if any(not before.get(k) or before[k] != after.get(k) for k in ("ce", "version", "image", "schemas")):
        raise ValueError("CE versions, images and schema validation modes must match")
    probes_ok = all(active_record_confirmed(d["runs"]["C"]) for d in (before, after))
    evidence = {}
    for phase in PAIRS:
        old, new = (d["pairs"][phase] for d in (before, after))
        complete = ((phase != "replay" or probes_ok)
                    and old["ready"] and new["ready"] and bool(old["cases"])
                    and old["cases"].keys() == new["cases"].keys()
                    and all(c["result"] in {"passed", "failed"} for group in (old, new)
                            for c in group["cases"].values()))
        cases = {}
        for case in sorted(old["cases"].keys() | new["cases"].keys()):
            pair = [p["cases"].get(case, {}).get("result", "missing") for p in (old, new)]
            if pair[0] != pair[1]:
                cases[case] = pair
        paths = []
        for d in (before, after):
            paths.append({(e["case"], e["path"]) for e in d["differences"] if e["phase"] == phase})
        evidence[phase] = dict(comparable=complete, changes=cases,
                               removed=sorted(paths[0]-paths[1]) if complete else [],
                               added=sorted(paths[1]-paths[0]) if complete else [])
    metrics = {}
    for target in (side for pair in PAIRS.values() for side in pair):
        a, b = [d["runs"][target].get("metrics") for d in (before, after)]
        if ((target == "C" and not probes_ok) or not valid_metrics(a) or not valid_metrics(b)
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
                verified=bool(after["passed"]
                              and all(e["comparable"] for e in evidence.values())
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
