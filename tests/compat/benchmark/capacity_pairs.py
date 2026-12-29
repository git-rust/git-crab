"""P02 offline replay of alternating before/after builds. Each E8 v1 exchange runs CE and Forge together."""
import argparse
from fractions import Fraction
import math
import os
from pathlib import Path
from statistics import median
import sys

import budgets
import capacity_profile as profile
import ledger
import samples


E8 = profile.capacity
BUILDS = ("before", "after")
FILES = ("input.json", "report.json", "observations.json")
FAILURES = ("startup_refused", "timeout", "aborted", "client_failed", "incomplete")
RESOURCES = ("cpu_ms", "mean_pss_bytes", "peak_pss_bytes")
VERSION = "e8-v1-pairs-v1"


def context(report, observations):
    """Fingerprint the expected environment without either candidate's changing build ID."""
    environment = dict(report["environment"])
    ledger.hexadecimal(environment["driver_revision"], 40)
    forge = dict(environment["forge"])
    E8.text(forge["postgres"])
    del forge["revision"], forge["sha256"]
    environment["forge"] = forge
    windows = []
    for label in "AB":
        for name in E8.WINDOWS:
            observation = observations["rounds"][label][name]
            for side in E8.SIDES:
                resources = report["rounds"][label]["resources"][name][side]
                windows.append([label, name, side, sorted(resources["services"]),
                                resources["clock_ticks_per_second"],
                                observation["database_includes_observer"],
                                observation["database"][side]["max_connections"]])
    return ledger.digest(ledger.encode([environment, observations["host"], observations.get("target_ms"), windows]))


def order(pair):
    return BUILDS if pair % 2 else BUILDS[::-1]


def freeze(plan):
    ledger.fields(plan, ("profile_sha256", "mode", "pairs", "noise_ppm", "context_sha256", *BUILDS))
    ledger.require(plan["profile_sha256"] == profile.PROFILE_SHA == E8.PROFILE_SHA
                   and plan["mode"] in ("direct", "converted"), "unsupported E8 workload")
    ledger.require(type(plan["pairs"]) is int and 6 <= plan["pairs"] <= 100 and not plan["pairs"] % 2
                   and type(plan["noise_ppm"]) is int and 0 <= plan["noise_ppm"] <= 1_000_000,
                   "invalid schedule or noise budget")
    ledger.hexadecimal(plan["context_sha256"])
    for build in BUILDS:
        ledger.fields(plan[build], ("revision", "sha256"))
        ledger.hexadecimal(plan[build]["revision"], 40)
        ledger.hexadecimal(plan[build]["sha256"])
    ledger.require(all(plan["before"][k] != plan["after"][k] for k in ("revision", "sha256")),
                   "need distinct sources and binaries")
    policy = dict(version=VERSION, plan=plan, warm=E8.counts("warm"), load=E8.counts("load"),
                  minimum=budgets.REQUIREMENTS, stop="all_slots_once", rounds=["A", "B"],
                  regression_tolerance=0, confidence_pct=95,
                  schedule=[order(i) for i in range(1, plan["pairs"] + 1)],
                  budget=["p95_ms", "ops_per_second", "queue_p95_ms", *RESOURCES])
    return ledger.digest(ledger.encode(policy))


def relative_range(values):
    width = max(values) - min(values)
    middle = median(values)
    if middle:
        return width / middle
    return None if width else 0


def metric(pairs, noise_ppm, *, rate):
    """Keep exact inputs and signs. Queue and CPU can legitimately start at zero."""
    before, after = zip(*pairs, strict=True)
    deltas = [b - a for a, b in pairs]
    changes = [100 * d / a for d, a in zip(deltas, before, strict=True)] if all(before) else None
    ranges = [relative_range(values) for values in (before, after)]
    unstable = any(x is None or x * 1_000_000 > noise_ppm for x in ranges)
    worse = [i for i, d in enumerate(deltas, 1) if (d < 0 if rate else d > 0)]
    return dict(pairs=[[str(a), str(b)] for a, b in pairs],
                baseline=str(median(before)), candidate=str(median(after)), delta=str(median(deltas)),
                change_pct=str(median(changes)) if changes else None,
                delta_median_ci95=budgets.interval(deltas),
                change_median_ci95_pct=budgets.interval(changes) if changes else None,
                relative_ranges=[str(x) if x is not None else None for x in ranges],
                worse_trials=worse, unstable=unstable)


def timings(rows, summary):
    """E7 sums non-API durations sequentially in binary64. Compare exact decimal inputs separately."""
    values = [Fraction(str(row["ms"])) for row in rows]
    ranks = samples.nearest(values)
    elapsed = 0.0
    for row in rows:
        elapsed += row["ms"]
    ledger.require(math.isfinite(elapsed), "invalid elapsed time")
    displayed = len(rows) * 1000 / elapsed
    # E7 JSON parsing and summation can differ by a few binary64 units.
    ledger.require(all(abs(summary[p + "_ms"] - float(value)) <= 3 * math.ulp(float(value))
                       for p, value in ranks.items())
                   and abs(E8.number(summary["active_ms"]) - elapsed) <= len(rows) * math.ulp(elapsed)
                   and abs(summary["ops_per_second"] - displayed) <= (len(rows) + 2) * math.ulp(displayed),
                   "inconsistent non-API measurements")
    return ranks, Fraction(len(rows) * 1000, sum(values))


def check_clock(source, record, start, end, fence_to_writes_ms):
    # The fence starts after A load and writes are verified before B warm-up.
    elapsed = fence_to_writes_ms
    for label in "AB":
        windows = record["rounds"][label]
        elapsed += sum(windows[w]["elapsed_ms"] for w in E8.WINDOWS)
        spans = {}
        for stage in profile.STAGES:
            rows = [r for side in E8.SIDES for r in source["rounds"][label]["raw"][side][stage]
                    if r["op"].startswith("registry.")]
            spans[stage] = (min(r["start_us"] for r in rows),
                            max(r["start_us"] + E8.micros(r["ms"]) for r in rows))
        ledger.require(start <= spans["warm"][0] and spans["load"][1] <= end,
                       "registry clock outside trial")
        ledger.require(spans["load"][0] - spans["warm"][1] >= 1000 * windows["idle"]["elapsed_ms"],
                       "registry clock omits idle window")
    ledger.require(end - start >= elapsed * 1000, "short exchange")


def measurements(source, report, checked):
    result = {side: {} for side in E8.SIDES}
    for label in "AB":
        data = report["rounds"][label]
        for side, values in result.items():
            for window in E8.WINDOWS:
                total = data["resources"][window][side]["total"]
                for key in RESOURCES:
                    values[f"{label}.{window}.{key}"] = Fraction(total[key])
            for stage in profile.STAGES:
                raw = source["rounds"][label]["raw"][side][stage]
                groups = profile.group(raw, stage)
                for op, rows in groups.items():
                    summary = data[stage][side][op]
                    if op in E8.PROFILE["operations"]["api"]:
                        api = checked["rounds"][label][stage][side][op]
                        ranks = {p: Fraction(n, 10**6) for p, n in api["latency_ns"].items()}
                        rate = Fraction(api["successful_rps_ratio"])
                    else:
                        ranks, rate = timings(rows, summary)
                    if stage == "load":
                        for percentile, value in ranks.items():
                            values[f"{label}.{op}.{percentile}_ms"] = value
                        values[f"{label}.{op}.ops_per_second"] = rate
                        if op == "ci.pipeline":
                            values[f"{label}.ci.queue.p95_ms"] = Fraction(str(summary["queue_ms"]["p95_ms"]))
    return result


def read_slot(folder, trial, plan, seen):
    hashes = trial["files"]
    failed = "failure.json" in hashes
    names = ("failure.json", "attempt.bin") if failed else FILES
    ledger.fields(hashes, names)
    ledger.require(not folder.is_symlink() and {p.name for p in folder.iterdir()} == set(names),
                   "missing or unexpected trial files")
    documents = []
    for name in names:
        raw = ledger.read_file(folder, name)
        ledger.require(ledger.digest(raw) == hashes[name], "receipt mismatch")
        if name == "attempt.bin":
            ledger.require(raw and hashes[name] not in seen, "empty or reused attempt record")
            seen.add(hashes[name])
        else:
            documents.append(ledger.decode(raw))
    build = plan[trial["build"]]
    if failed:
        failure = documents[0]
        ledger.fields(failure, ("reason", "revision", "sha256"))
        ledger.require(failure["reason"] in FAILURES and all(failure[k] == build[k] for k in build),
                       "invalid failure")
        return [failure["reason"]], None, None
    source, report, record = documents
    checked = profile.review(source, report, record, mode=plan["mode"], source_sha=hashes["input.json"])
    ledger.require(checked["gitcrab_sha"] == build["revision"] and checked["binary_sha256"] == build["sha256"]
                   and context(report, record) == plan["context_sha256"], "changed build or environment")
    for value in (report["run_id"], report["exchange"]["checkpoint"]["attempt"]):
        ledger.require(value not in seen, "reused run or checkpoint")
        seen.add(value)
    check_clock(source, record, trial["start_us"], trial["end_us"],
                checked["analysis"]["recovery"]["fence_to_writes_ms"])
    misses = list(checked["misses"])
    if not checked["e8_report_passed"]:
        misses.append("e8_failed")
    return misses, measurements(source, report, checked), checked["analysis"]


def compare(trials, noise, sparse, blockers):
    tail = {f"{label}.{op}.{p}_ms" for label in "AB" for op, ranks in sparse.items() for p in ranks}
    views = {"ce_before": (("before", "ce"), ("before", "forge")),
             "ce_after": (("after", "ce"), ("after", "forge")),
             "before_after": (("before", "forge"), ("after", "forge"))}
    comparisons = {view: {} for view in views}
    bad_trial = bool(blockers)
    for key in sorted(trials[0]["before"]["ce"]):
        required = not key.endswith((".p50_ms", ".p99_ms"))
        # Two individually stable groups can still hide a shift in the common CE reference.
        spread = relative_range([t[b]["ce"][key] for t in trials for b in BUILDS])
        drift = spread is None or spread * 1_000_000 > noise
        if required and drift:
            blockers.append(f"inconclusive.reference.{key}")
        for view, (left, right) in views.items():
            pairs = [(t[left[0]][left[1]][key], t[right[0]][right[1]][key]) for t in trials]
            row = comparisons[view][key] = metric(pairs, noise, rate=key.endswith(".ops_per_second"))
            row["reference_relative_range"] = str(spread) if spread is not None else None
            row["inconclusive"] = bad_trial or drift or row["unstable"] or key in tail
            if required and (row["unstable"] or key in tail):
                blockers.append(f"inconclusive.{view}.{key}")
            if required and row["worse_trials"]:
                blockers.append(f"miss.{view}.{key}")
    return comparisons


def recovery_bounds(attempts):
    if any(trial["analysis"] is None for trial in attempts):
        return None
    bounds = {}
    for build in BUILDS:
        rows = [trial["analysis"]["recovery"] for trial in attempts if trial["build"] == build]
        bounds[build] = {}
        for key in ("initial_copy", "freeze_and_storage", "dump_and_direct", "conversion",
                    "conversion_and_restart", "transfer_lower_bound", "fence_to_reads",
                    "reads_to_writes", "fence_to_writes", "rollback"):
            values = [row[key + "_ms"] for row in rows]
            bounds[build][key] = [min(values), max(values)]
    return bounds


def usable_api_concurrency(attempts, blockers):
    """Only tested levels with demonstrated client overlap throughout a consistent series."""
    if blockers:
        return None
    return [clients for clients in E8.PROFILE["environment"]["concurrency"]["api"]
            if all(trial["analysis"]["api_minimum_overlap"][label][side][f"api.history.c{clients}"] == clients
                   for trial in attempts for label in "AB" for side in E8.SIDES)]


def replay(plan, series, *, lock, receipt):
    ledger.require(freeze(plan) == lock, "changed precommitment")
    ledger.require(not series.is_symlink() and not series.resolve().is_relative_to(ledger.ROOT),
                   "use private evidence")
    raw = ledger.read_file(series, "index.json")
    ledger.require(ledger.digest(raw) == receipt, "changed index")
    index = ledger.decode(raw)
    ledger.fields(index, ("lock", "trials"))
    entries = index["trials"]
    count = 2 * plan["pairs"]
    ledger.require(index["lock"] == lock and isinstance(entries, list) and len(entries) == count,
                   "incomplete schedule")
    expected = {"index.json", *(f"{i:03}" for i in range(1, count + 1))}
    ledger.require({p.name for p in series.iterdir()} == expected, "missing or extra trial")
    seen, attempts, blockers, trials = set(), [], [], []
    last = 0
    for i, trial in enumerate(entries, 1):
        pair = (i + 1) // 2
        build = order(pair)[(i - 1) % 2]
        ledger.fields(trial, ("pair", "build", "start_us", "end_us", "files"))
        ledger.require(type(trial["pair"]) is int and trial["pair"] == pair and trial["build"] == build
                       and samples.natural(trial["start_us"]) and samples.natural(trial["end_us"])
                       and last < trial["start_us"] < trial["end_us"], "wrong slot or clock order")
        last = trial["end_us"]
        issues, values, analysis = read_slot(series / f"{i:03}", trial, plan, seen)
        attempts.append(dict(pair=pair, build=build, files=trial["files"], blockers=issues,
                             elapsed_us=last - trial["start_us"], analysis=analysis))
        blockers.extend(f"slot.{i}.{reason}" for reason in issues)
        if i % 2:
            trials.append({})
        trials[-1][build] = values
    sparse = {op: [p for p, minimum in budgets.REQUIREMENTS.items() if n < minimum]
              for op, n in E8.counts("load").items()}
    comparisons = {}
    if all(all(t.values()) for t in trials):
        comparisons = compare(trials, plan["noise_ppm"], sparse, blockers)
    status = "consistent"
    if blockers:
        status = "regressed" if all(k.startswith("miss.") for k in blockers) else "inconclusive"
    return dict(version=VERSION, plan=plan, lock=lock, receipt=receipt, trials=attempts, sparse=sparse,
                comparisons=comparisons, blockers=blockers, status=status, behavioral_passes=0,
                usable_api_concurrency=usable_api_concurrency(attempts, blockers), maximum_api_concurrency=None,
                limiting_resource=None, pressure_slots=[i for i, t in enumerate(attempts, 1)
                                                        if t["analysis"] and t["analysis"]["pressure"]],
                recovery_bounds_ms=recovery_bounds(attempts), recovery_verified=False,
                client_identity_verified=False, capacity_verified=False, performance_approved=False, release=False)


def private(path):
    ledger.require(not path.is_symlink() and not path.resolve().is_relative_to(ledger.ROOT),
                   "use private files")
    return path


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = cli.add_subparsers(dest="action", required=True)
    manifest = commands.add_parser("context", allow_abbrev=False)
    manifest.add_argument("--report", type=Path, required=True)
    manifest.add_argument("--observations", type=Path, required=True)
    for action in ("freeze", "review"):
        command = commands.add_parser(action, allow_abbrev=False)
        command.add_argument("--plan", type=Path, required=True)
        if action == "review":
            for key in ("series", "out"):
                command.add_argument("--" + key, type=Path, required=True)
            for key in ("lock", "receipt"):
                command.add_argument("--" + key, required=True)
    args = cli.parse_args(argv)
    try:
        if args.action == "context":
            print(context(ledger.decode(private(args.report).read_bytes()),
                          ledger.decode(private(args.observations).read_bytes())))
            return 0
        plan = ledger.decode(private(args.plan).read_bytes())
        if args.action == "freeze":
            print(freeze(plan))
            return 0
        ledger.require(not private(args.out).resolve().is_relative_to(args.series.resolve()),
                       "output within evidence")
        result = replay(plan, args.series, lock=args.lock, receipt=args.receipt)
        with open(args.out, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            stream.write(ledger.encode(result))
        print("E8 paired diagnostic", result["status"], "capacity unverified")
        return int(bool(result["blockers"]))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError, IndexError, RuntimeError):
        print("Invalid or unavailable E8 series, plan or destination", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
