"""R01. Bind an independent P02 schedule and trial receipt to the exact HTTP run."""

import budgets
import ledger

LEGS = ("A", "B", "C")
REASONS = (
    "setup_failed",
    "transfer_failed",
    "reference_unavailable",
    "not_run",
    "missing_samples",
)
HEADERS = (
    "leg",
    "status",
    "metric",
    "baseline",
    "candidate",
    "delta",
    "change_pct",
    "delta_low95",
    "delta_high95",
    "change_low95_pct",
    "change_high95_pct",
    "worse_trials",
    "unstable",
    "blockers",
)


def pin(run, plans):
    """Retain this value outside the bundle before running any serial trial."""
    ledger.fields(plans, LEGS)
    builds = {
        "ce": run["image_sha256"],
        "rust": run["binary_sha256"],
        "B": run["binary_sha256"],
        "C": run["image_sha256"],
    }
    for leg in LEGS:
        plan = plans[leg]
        budgets.freeze(plan)
        env = plan["environment"]
        expected = dict(
            zip(budgets.SIDES, (builds[side] for side in budgets.PAIRS[leg]))
        )
        ledger.require(
            plan["comparison"] == leg and plan["builds"] == expected,
            "different build or leg",
        )
        ledger.require(
            env["fixture"] == run["fixture_sha256"]
            and env["host"] == run["machine_sha256"],
            "different fixture or host",
        )
    return ledger.digest(
        ledger.encode({"run": run, "plans": plans, "format": "serial-report-v1"})
    )


def evaluate(run, series, lock, receipt):
    ledger.fields(series, ("plans", "results", "lock"))
    ledger.require(
        ledger.digest(ledger.encode(series)) == receipt, "changed trial receipt"
    )
    plans = series["plans"]
    ledger.require(series["lock"] == lock == pin(run, plans), "wrong serial plan")
    ledger.fields(series["results"], LEGS)
    legs = {}
    for leg, plan in plans.items():
        data = series["results"][leg]
        meta = dict(
            pair=list(budgets.PAIRS[leg]),
            planned_pairs=plan["trials"],
            timed_per_side_per_pair=plan["count"],
            environment_sha256=budgets.digest(plan["environment"]),
            builds=plan["builds"],
        )
        if isinstance(data, dict):
            ledger.fields(data, ("blocked",))
            ledger.require(data["blocked"] in REASONS, "invalid blocker")
            legs[leg] = dict(
                meta,
                status="blocked",
                blockers=[data["blocked"]],
                plan_sha256=budgets.freeze(plan),
                metrics={},
            )
            continue
        result = budgets.evaluate(plan, data, precommit=budgets.freeze(plan))
        state = "met" if result["serial_budget_met"] else "not_met"
        legs[leg] = dict(meta, status=state, **result)
    return dict(
        scope=budgets.SCOPE,
        receipt=receipt,
        lock=lock,
        legs=legs,
        serial_budget_met=all(legs[key]["status"] == "met" for key in LEGS),
        capacity_verified=False,
        release=False,
    )


def rows(report):
    for leg in LEGS:
        info = report["legs"][leg]
        fixed = [leg, info["status"]]
        blockers = ",".join(info["blockers"])
        if not info["metrics"]:
            yield [*fixed, *([""] * (len(HEADERS) - 3)), blockers]
        for name, result in sorted(info["metrics"].items()):
            yield [
                *fixed,
                name,
                result["baseline"],
                result["candidate"],
                result["delta"],
                result["change_pct"],
                *result["delta_median_ci95"],
                *result["change_median_ci95_pct"],
                len(result["worse_trials"]),
                result["unstable"],
                blockers,
            ]


def markdown(report):
    lines = [
        "## Serial performance",
        "",
        "Serial GET and web PSS only. Capacity remains unverified.",
        "Latency is in nanoseconds, memory in MiB and throughput in successful requests per second.",
        "Deltas are medians of paired differences. The CSV includes 95% intervals.",
        "",
        "| Leg | Baseline → candidate | Decision | Blockers |",
        "| --- | --- | --- | --- |",
    ]
    for leg in LEGS:
        info = report["legs"][leg]
        pair = " → ".join(info["pair"])
        blockers = ", ".join(info["blockers"]) or "none"
        lines.append(f"| {leg} | {pair} | {info['status']} | {blockers} |")
    lines += [
        "",
        "| Leg | Metric | Baseline | Candidate | Delta | Change % |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for leg, _, name, *values in rows(report):
        if name:
            lines.append(
                f"| {leg} | {name} | " + " | ".join(str(x) for x in values[:4]) + " |"
            )
    lines.extend(
        [
            "",
            "Missing series stay blocked. Budget decisions never change the behavioral score.",
            "",
        ]
    )
    return "\n".join(lines).encode()
