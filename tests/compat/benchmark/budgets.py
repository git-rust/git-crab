"""Recompute paired serial DB Swap budgets from predeclared, alternating trials."""

from fractions import Fraction
import hashlib
import json
from math import comb
import re
from statistics import median

import samples

PAIRS = {"A": ("ce", "rust"), "B": ("ce", "B"), "C": ("rust", "C"),
         "before_after_A": ("rust", "rust"), "before_after_B": ("B", "B"),
         "before_after_C": ("C", "C")}
SIDES = ("baseline", "candidate")
ENVIRONMENT = {"host", "limits", "topology", "fixture", "payloads", "client", "cache", "services"}
REQUIREMENTS = {"p50": 2, "p95": 20, "p99": 100}
SCOPE = "serial GET and web PSS only"
VERSION = "paired-serial-v1"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def pins(value, expected):
    return (isinstance(value, dict) and value.keys() == expected
            and all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in value.values()))


def freeze(plan):
    """Keep the returned hash with the reviewer before running any trial."""
    require(isinstance(plan, dict) and plan.keys() == {
        "version", "comparison", "profile", "environment", "builds", "trials", "count", "noise_ppm",
    }, "wrong plan fields")
    require(plan["version"] == VERSION and plan["profile"] == samples.PROFILE
            and isinstance(plan["comparison"], str) and plan["comparison"] in PAIRS,
            "unsupported comparison")
    require(pins(plan["environment"], ENVIRONMENT) and pins(plan["builds"], set(SIDES)),
            "missing environment or build pin")
    require(samples.natural(plan["trials"]) and 6 <= plan["trials"] <= 100 and plan["trials"] % 2 == 0,
            "need 6 to 100 alternating paired trials")
    require(samples.natural(plan["noise_ppm"]) and plan["noise_ppm"] <= 1_000_000, "invalid dispersion limit")
    samples.metadata("ce", plan["count"])
    return digest(plan)


def values(summary, raw):
    # Rebuild rates from counts and elapsed nanoseconds. Compare before display rounding.
    result = {"rps": Fraction(10**9 * summary["all"]["successes"], summary["window_ns"])}
    readings = [Fraction(str(row["mib"])) for row in raw["pss"]]
    result.update(mean_mib=sum(readings) / len(readings), peak_mib=max(readings))
    for op, group in {"all": summary["all"], **summary["operations"]}.items():
        for key, value in group["latency_ns"].items():
            result[f"{op}.{key}_ns"] = Fraction(value)
    return result


def interval(numbers):
    """Two-sided distribution-free 95% CI for a population median of independent pairs."""
    n = len(numbers)
    tail = 0
    trim = 0
    for i in range(n // 2):
        tail += comb(n, i)
        if 40 * tail > 2**n:
            break
        trim = i
    ordered = sorted(numbers)
    return [float(ordered[trim]), float(ordered[n - 1 - trim])]


def metric(key, pairs, noise_ppm):
    before, after = zip(*pairs)
    differences = [b - a for a, b in pairs]
    changes = [100 * d / a for d, (a, _) in zip(differences, pairs)]
    spread = [(max(series) - min(series)) / median(series) for series in (before, after)]
    misses = [i + 1 for i, d in enumerate(differences) if (d < 0 if key == "rps" else d > 0)]
    unstable = max(spread) * 1_000_000 > noise_ppm
    return dict(baseline=float(median(before)), candidate=float(median(after)),
                delta=float(median(differences)), change_pct=float(median(changes)),
                delta_median_ci95=interval(differences), change_median_ci95_pct=interval(changes),
                relative_ranges=list(map(float, spread)), unstable=unstable, worse_trials=misses,
                pairs=[[str(a), str(b)] for a, b in pairs])


def read_trial(plan, row, side, index, precommit, last, blockers):
    require(isinstance(row, dict) and row.keys() == {
        "plan_sha256", "trial", "side", "environment", "build", "release", "saturated", "performance",
    }, "wrong trial fields")
    require(row["plan_sha256"] == precommit and row["side"] == side
            and type(row["trial"]) is int and row["trial"] == index + 1, "wrong trial order or plan")
    require(samples.same(row["environment"], plan["environment"])
            and row["build"] == plan["builds"][side] and row["release"] is True,
            "incomparable environment or build")
    target = PAIRS[plan["comparison"]][SIDES.index(side)]
    performance = row["performance"]
    summary = samples.verify(performance, target=target, count=plan["count"])
    raw = performance["raw"]
    require(raw["requests"][0]["scheduled_ns"] > last, "overlap, duplicate or unaligned trial clocks")
    if row["saturated"] is not False:
        blockers.add(f"{index + 1}.{side}.saturation_unresolved")
    if not summary["all_successful"]:
        blockers.add(f"{index + 1}.{side}.failed_or_incomplete")
        return raw["pss"][-1]["at_ns"], None
    return raw["pss"][-1]["at_ns"], values(summary, raw)


def evaluate(plan, trials, *, precommit):
    """Fail closed on mismatched inputs and keep missing or failed trials out of a positive verdict."""
    require(freeze(plan) == precommit, "changed plan")
    require(isinstance(trials, list) and len(trials) == 2 * plan["trials"], "incomplete trial schedule")
    blockers, collected, metrics = set(), [], {}
    for percentile, minimum in REQUIREMENTS.items():
        if plan["count"] // samples.CYCLE < minimum:
            blockers.add(f"sparse.{percentile}")
    last = -1
    for i in range(plan["trials"]):
        pair = {}
        for j, side in enumerate(reversed(SIDES) if i % 2 else SIDES):
            last, pair[side] = read_trial(plan, trials[2 * i + j], side, i, precommit, last, blockers)
        collected.append(pair)
    if all(all(pair.values()) for pair in collected):
        for key in collected[0]["baseline"]:
            pairs = [(r["baseline"][key], r["candidate"][key]) for r in collected]
            metrics[key] = result = metric(key, pairs, plan["noise_ppm"])
            if result["unstable"]:
                blockers.add(f"unstable.{key}")
            if result["worse_trials"]:
                blockers.add(f"miss.{key}")
    return dict(version=VERSION, plan_sha256=precommit, trials_sha256=digest(trials),
                comparison=plan["comparison"], scope=SCOPE, metrics=metrics, blockers=sorted(blockers),
                serial_budget_met=not blockers and bool(metrics), capacity_verified=False)
