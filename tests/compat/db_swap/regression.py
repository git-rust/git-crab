"""Reconcile two full benchmark outputs without accessing either server."""
import argparse
import json
from pathlib import Path

from compare import PAIRS

MEASURES = ("p50_ms", "p95_ms", "p99_ms", "rps", "mean_mib", "peak_mib")


def compare_runs(before, after):
    if any(not before.get(k) or before[k] != after.get(k) for k in ("ce", "version", "image", "schemas")):
        raise ValueError("CE versions, images and schema validation modes must match")
    evidence = {}
    for phase in PAIRS:
        old, new = (d["pairs"][phase] for d in (before, after))
        complete = (old["ready"] and new["ready"] and bool(old["cases"])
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
        a, b = [d["runs"][target]["metrics"] for d in (before, after)]
        if (not a.get("samples") or a.get("samples") != b.get("samples") or
                a.get("scope") != b.get("scope") or not a.get("scope")
                or a.get("failures") != 0 or b.get("failures") != 0
                or any(not a.get(m) or not b.get(m) for m in MEASURES)):
            metrics[target] = None
        else:
            metrics[target] = {m: {"before": a[m], "after": b[m],
                                  "change_pct": round((b[m]/a[m]-1)*100, 2),
                                  "worse": b[m] < a[m] if m == "rps" else b[m] > a[m]}
                               for m in MEASURES}
    return dict(before=before["gitcrab"], after=after["gitcrab"], phases=evidence, metrics=metrics,
                verified=bool(after["passed"] and all(e["comparable"] for e in evidence.values())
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
