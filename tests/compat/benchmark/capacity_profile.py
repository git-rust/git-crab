"""Offline cross-check of E8 v1 client order, API wall times and evaluator summaries."""
import argparse
from fractions import Fraction
from itertools import groupby
import math
import os
from pathlib import Path
import sys

import budgets
import ledger
import samples

sys.path.insert(0, str(ledger.ROOT / "tools/e8"))
import capacity

PROFILE_SHA = "1168934de61679f0e608d3adb5b2d0dec0518fc849ee2fadfcf07672e5ab5026"
STAGES = ("warm", "load")
SCOPE = "E8 v1 client sequence and API timing consistency only"


def schedules(stage):
    ledger.require(capacity.PROFILE_SHA == PROFILE_SHA and stage in STAGES, "unknown profile")
    counts = capacity.counts(stage)
    result = {}
    for family, ops in capacity.PROFILE["operations"].items():
        if family == "api":
            # examples/e7/api.rs joins c1 before launching c4.
            result[family] = [op for op in ops for _ in range(counts[op])]
        else:
            # tools/e7/registry.sh pushes the OCI image before pulling it.
            sequence = ops if family != "registry" else [ops[0], ops[1], ops[3], ops[2]]
            result[family] = sequence * counts[ops[0]]
    return result


def group(raw, stage):
    expected = schedules(stage)
    family = {op: key for key, names in expected.items() for op in names}
    rows = {op: [] for op in family}
    ledger.require(isinstance(raw, list) and len(raw) == sum(map(len, expected.values())),
                   "incomplete workload")
    for row in raw:
        ledger.require(isinstance(row, dict) and isinstance(row.get("op"), str) and row["op"] in rows,
                       "unknown operation")
        ledger.require(row.get("ok") is True and row.get("timeout", False) is False
                       and capacity.number(row["ms"]) > 0, "failed measurement")
        rows[row["op"]].append(row)
    # exchange.sh concatenates whole per-family files. Shell glob order is not a timeline.
    for name, entries in groupby(raw, key=lambda row: family[row["op"]]):
        ledger.require([row["op"] for row in entries] == expected.pop(name, None), "changed client order")
    ledger.require(not expected, "missing client family")
    return rows


def nanoseconds(value):
    """E7 API converts Rust Instant durations to f64 milliseconds before JSON encoding."""
    ms = capacity.number(value)
    ledger.require(0 < ms < 2**52 / 1_000_000, "unsupported API duration")
    ns = round(ms * 1_000_000)
    ledger.require(ns > 0 and abs(ns / 1_000_000 - ms) <= 3 * math.ulp(ms),
                   "API duration does not resolve to nanoseconds")
    return ns


def api_series(rows, clients, reported):
    ledger.require(type(clients) is int and clients in (1, 4)
                   and rows and len(rows) % clients == 0, "missing API client samples")
    for row in rows:
        ledger.fields(row, ("op", "ok", "ms", "wall_ms"))
        ledger.require(row["op"] == f"api.history.c{clients}" and row["ok"] is True,
                       "unexpected API sample")
    wall = nanoseconds(rows[0]["wall_ms"])
    ledger.require(all(nanoseconds(r["wall_ms"]) == wall for r in rows), "mixed client windows")
    durations = [nanoseconds(r["ms"]) for r in rows]
    n = len(rows)
    width = n // clients
    spans = [sum(durations[i:i+width]) for i in range(0, n, width)]
    ledger.require(max(spans) <= wall, "a serial client exceeded the wall clock")
    latency = samples.nearest(durations)
    ledger.require(nanoseconds(reported["active_ms"]) == wall and all(
        nanoseconds(reported[key + "_ms"]) == value for key, value in latency.items()
    ), "changed API duration or percentile")
    # Allow binary64 representation drift only when checking the imported display value.
    displayed = capacity.number(reported["ops_per_second"])
    exact = Fraction(n * 10**9, wall)
    ledger.require(abs(displayed - float(exact)) <= 5 * math.ulp(float(exact)),
                   "changed successful API rate")
    return dict(n=n, wall_ns=wall, latency_ns=latency, successful_rps_ratio=str(exact),
                serial_busy_ns=spans, minimum_overlap=(sum(spans) + wall - 1) // wall)


def stage_metrics(raw, stage, report):
    groups = group(raw, stage)
    result = {}
    for clients in (1, 4):
        op = f"api.history.c{clients}"
        result[op] = api_series(groups[op], clients, report[op])
    return result


def deltas(pair):
    result = {}
    for op in capacity.PROFILE["operations"]["api"]:
        baseline, candidate = [pair[side][op] for side in capacity.SIDES]
        a, b = [v["latency_ns"]["p95"] for v in (baseline, candidate)]
        x, y = [Fraction(v["successful_rps_ratio"]) for v in (baseline, candidate)]
        result[op] = dict(p95_ns=b-a, p95_relative=str(Fraction(b-a, a)),
                          successful_rps=str(y-x), successful_rps_relative=str((y-x)/x))
    return result


def pressure(resources, record):
    """Keep simultaneous signals and distinguish shared counters from per-database evidence."""
    events = []
    for window in resources:
        label, name = window["round"], window["window"]
        offsets = record["rounds"][label][name]["first_ms"]
        current = []
        for signal, resource in (("cpu_throttled", "cpu"), ("memory_high", "memory"),
                                 ("io_full_us", "io"), ("oom", "memory"), ("oom_kill", "memory")):
            value = window["cgroup"][signal]
            if value:
                current.append(dict(scope="shared", resource=resource, signal=signal, value=value,
                                    offset_ms=offsets.get(signal)))
        for side in capacity.SIDES:
            database = window[side]["database"]
            if database["peak_active"] == database["max_connections"]:
                current.append(dict(scope=side, resource="database_connections", signal="db_full",
                                    value=database["peak_active"], max_connections=database["max_connections"],
                                    includes_observer=window["database_includes_observer"],
                                    offset_ms=offsets[f"{side}.db_full"]))
            if database["deadlocks"]:
                current.append(dict(scope=side, resource="database_locks", signal="deadlocks",
                                    value=database["deadlocks"], offset_ms=None))
        current.sort(key=lambda r: (r["offset_ms"] is None, r["offset_ms"], r["scope"], r["signal"]))
        events.extend(dict(event, round=label, window=name) for event in current)
    return events


def analysis(report, record, checked, rounds):
    checkpoint = report["exchange"]["checkpoint"]
    recovery = dict(checked["recovery"], dump_and_direct_ms=checkpoint["dump_and_direct_ms"],
                    conversion_ms=checkpoint["conversion_ms"],
                    conversion_and_restart_ms=report["exchange"]["resume"]["conversion_and_restart_ms"])
    # Only the four sequential phases in E8's check_checkpoint can be added.
    recovery["transfer_lower_bound_ms"] = sum(recovery[key] for key in (
        "freeze_and_storage_ms", "dump_and_direct_ms", "conversion_ms", "conversion_and_restart_ms"))
    writes = recovery["fence_to_writes_ms"]
    target = recovery["target_ms"]
    recovery["reads_to_writes_ms"] = writes - recovery["fence_to_reads_ms"]
    recovery["target_margin_ms"] = None if target is None else target - writes
    overlap = {label: {side: {op: data["minimum_overlap"] for op, data in values.items()}
                       for side, values in row["load"].items()} for label, row in rounds.items()}
    return dict(limiting_resource=None, limits=checked["limits"], pressure=pressure(checked["resources"], record),
                api_minimum_overlap=overlap, recovery=recovery)


def review(source, report, record, *, mode, source_sha):
    ledger.require(mode in ("converted", "direct"), "unknown transfer")
    for key in ("run_id", "environment", "exchange", "error"):
        ledger.require(samples.same(source[key], report[key]), "mismatched E8 report")
    env = source["environment"]
    for client in ("curl", "ssh"):
        capacity.text(env["clients"].get(client))
    ledger.fields(env["profile"], [*capacity.PROFILE["environment"], "ui_clients"])
    for document in (source, report):
        ledger.fields(document["rounds"], "AB")
    checked = capacity.assess_input(source, report, record, source_sha, direct=mode == "direct")
    misses, rounds = set(checked["misses"]), {}
    if checked["first_saturation"] is not None:
        misses.add("saturation_observed")
    if checked["recovery"]["target_ms"] is None:
        misses.add("missing_recovery_target")
    for label in "AB":
        observed = report["rounds"][label]
        raw = source["rounds"][label]["raw"]
        ledger.fields(raw, capacity.SIDES)
        for side in capacity.SIDES:
            ledger.fields(raw[side], STAGES)
        current = rounds[label] = {}
        for stage in STAGES:
            ledger.fields(observed[stage], capacity.SIDES)
            current[stage] = {side: stage_metrics(raw[side][stage], stage, observed[stage][side])
                              for side in capacity.SIDES}
        current["delta"] = deltas(current["load"])
        for op, delta in current["delta"].items():
            if delta["p95_ns"] > 0:
                misses.add(f"{label}.{op}.p95_ms")
            if Fraction(delta["successful_rps"]) < 0:
                misses.add(f"{label}.{op}.ops_per_second")
    sparse = {op: [key for key, minimum in budgets.REQUIREMENTS.items() if count < minimum]
              for op, count in capacity.counts("load").items()}
    return dict(scope=SCOPE, profile_sha256=PROFILE_SHA, ce_sha=capacity.CE,
                gitcrab_sha=env["forge"]["revision"], binary_sha256=env["forge"]["sha256"],
                input_sha256=source_sha, transfer=mode, rounds=rounds, sparse=sparse,
                misses=sorted(misses), e8_report_passed=report["passed"],
                first_saturation=checked["first_saturation"], analysis=analysis(report, record, checked, rounds),
                client_identity_verified=False,
                paired=False, behavioral_passes=0,
                capacity_verified=False, performance_approved=False)


def evaluate(source, report, observations, *, report_sha, observations_sha, mode):
    ledger.require(ledger.digest(report) == report_sha and ledger.digest(observations) == observations_sha,
                   "changed observations or evaluator report")
    result = review(ledger.decode(source), ledger.decode(report), ledger.decode(observations),
                    mode=mode, source_sha=ledger.digest(source))
    return dict(result, report_sha256=report_sha, observations_sha256=observations_sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for field in ("input", "report", "observations", "out"):
        parser.add_argument("--"+field, type=Path, required=True)
    parser.add_argument("--report-sha256", required=True)
    parser.add_argument("--observations-sha256", required=True)
    parser.add_argument("--mode", choices=("converted", "direct"), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        for path in (args.input, args.report, args.observations, args.out):
            ledger.require(not path.is_symlink() and not path.resolve().is_relative_to(ledger.ROOT),
                           "use private files outside the checkout")
        result = evaluate(args.input.read_bytes(), args.report.read_bytes(),
                          args.observations.read_bytes(), report_sha=args.report_sha256,
                          observations_sha=args.observations_sha256, mode=args.mode)
        with args.out.open("xb") as stream:
            stream.write(ledger.encode(result))
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError, RecursionError):
        parser.error("unavailable or inconsistent private E8 evidence")
    print(SCOPE, "misses", len(result["misses"]), "capacity unverified")
    return int(bool(result["misses"]) or not result["e8_report_passed"])


if __name__ == "__main__":
    sys.exit(main())
