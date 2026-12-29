"""Render independently replayed E8 measurements without exporting private host or client metadata."""

import ledger
import publication


def attempt_rows(trials):
    for slot, trial in enumerate(trials, 1):
        analysis = trial["analysis"]
        recovery = analysis["recovery"] if analysis is not None else {}
        yield (slot, trial["pair"], trial["build"], trial["elapsed_us"],
               recovery.get("fence_to_reads_ms"), recovery.get("fence_to_writes_ms"),
               recovery.get("target_ms"), recovery.get("downtime"), recovery.get("rollback_ms"),
               ",".join(trial["blockers"]))


def metric_rows(comparisons):
    for view, metrics in sorted(comparisons.items()):
        for metric, row in sorted(metrics.items()):
            yield (view, metric, row["baseline"], row["candidate"], row["delta"], row["change_pct"],
                   len(row["worse_trials"]), row["unstable"], row["inconclusive"])


def pair_rows(comparisons):
    for view, metrics in sorted(comparisons.items()):
        for metric, row in sorted(metrics.items()):
            worse = set(row["worse_trials"])
            for pair, (baseline, candidate) in enumerate(row["pairs"], 1):
                yield (view, metric, pair, baseline, candidate, pair in worse)


def rebuild(args):
    inputs = (args.capacity_plan, args.capacity_lock, args.capacity_series, args.capacity_receipt)
    if all(value is None for value in inputs):
        return None
    ledger.require(all(value is not None for value in inputs), "incomplete capacity inputs")

    import capacity_pairs

    path = capacity_pairs.private(args.capacity_plan)
    plan = ledger.decode(ledger.read_file(path.parent, path.name))
    ledger.require(plan["after"] == dict(revision=args.source, sha256=args.binary)
                   and capacity_pairs.E8.CE == ledger.CE, "different capacity target")
    ledger.require(not args.out.resolve().is_relative_to(args.capacity_series.resolve()),
                   "report within capacity series")
    result = capacity_pairs.replay(plan, args.capacity_series, lock=args.capacity_lock,
                                   receipt=args.capacity_receipt)
    trials = result["trials"]
    views = result["comparisons"]
    summary = {k: result[k] for k in (
        "version", "plan", "lock", "receipt", "status", "blockers", "sparse", "pressure_slots",
        "recovery_bounds_ms", "usable_api_concurrency", "maximum_api_concurrency",
        "behavioral_passes", "recovery_verified", "capacity_verified", "performance_approved", "release"
    )}
    summary["ce_sha"] = capacity_pairs.E8.CE
    summary["image_id"] = capacity_pairs.E8.IMAGE
    summary["completed"] = sum(t["analysis"] is not None for t in trials)
    tables = {
        "attempts.csv": publication.table(
            ("slot", "pair", "build", "elapsed_us", "fence_to_reads_ms", "fence_to_writes_ms",
             "target_ms", "downtime", "rollback_ms", "blockers"), attempt_rows(trials)),
        "metrics.csv": publication.table(
            ("comparison", "metric", "baseline", "candidate", "delta", "change_pct", "worse_trials",
             "unstable", "inconclusive"), metric_rows(views)),
        "pairs.csv": publication.table(
            ("comparison", "metric", "pair", "baseline", "candidate", "worse"), pair_rows(views)),
    }
    return summary, tables


def markdown(data):
    plan = data["plan"]
    return [
        "", "## E8 v1 workload", "",
        f"Transfer mode {plan['mode']}. Completed {data['completed']} of {2 * plan['pairs']} exchanges.",
        f"Repeated comparisons — {data['status']}.",
        "See [attempts and fence intervals](capacity/attempts.csv), [metric deltas](capacity/metrics.csv)",
        "and [individual pairs](capacity/pairs.csv).",
        "A missing measurement suppresses series statistics. These runs cannot establish application capacity,",
        "replace the serial budget or provide HTTP, DB Swap or D07 evidence.",
    ]
