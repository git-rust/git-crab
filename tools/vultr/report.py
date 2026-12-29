"""Publish only named observations, never a lab document, exception or log."""
import json
import os
from pathlib import Path
import sys

from lab import PLAN, REGION

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e8"))
import capacity

OPERATIONS = capacity.counts("load")
COUNTS = ("n", "errors", "timeouts")
PERCENTILES = ("p50_ms", "p95_ms", "p99_ms")
TIMES = (*PERCENTILES, "ops_per_second", "active_ms")


def numbers(row, keys, *, fractional=False):
    allowed = (int, float) if fractional else (int,)
    return {key: row[key] for key in keys if type(row.get(key)) in allowed and 0 <= row[key] < 2**53}


def metrics(op, row):
    result = numbers(row, COUNTS) | numbers(row, TIMES, fractional=True)
    if op == "ci.pipeline" and isinstance(row.get("queue_ms"), dict):
        result["queue_ms"] = numbers(row["queue_ms"], PERCENTILES, fractional=True)
    return result


def budget_status(budget):
    if capacity.round_skipped(budget):
        return "skipped"
    return "passed" if budget.get("passed") is True and budget.get("misses") == [] else "failed"


def observations(source):
    result = {}
    for key in ("passed", "direct_passed"):
        if type(source.get(key)) is bool:
            result[key] = source[key]
    recovery = source.get("recovery", {}).get("interval") or {}
    result["interval"] = numbers(recovery, ("fence_to_reads_ms", "fence_to_writes_ms"))
    if "budgets" in source:
        result["budgets"] = {name: budget_status(source["budgets"][name])
                             for name in "AB" if name in source["budgets"]}
    if "transfer_modes" in source:
        modes = source["transfer_modes"]
        result["transfer_modes"] = {key: modes[key] for key in capacity.DIRECTIONS
                                    if modes.get(key) in ("direct", "converted", "blocked")}
    for name in ("A", "B"):
        data = source.get("rounds", {}).get(name)
        if not data:
            continue
        result[name] = {}
        for side in capacity.SIDES:
            rows = data.get("load", {}).get(side, {})
            result[name][side] = {op: metrics(op, rows[op]) for op in OPERATIONS if op in rows}
        if "resources" in data:
            windows = result[name]["resources"] = {}
            for window in capacity.WINDOWS:
                pair = data["resources"].get(window, {})
                windows[window] = {side: numbers(pair[side]["total"], capacity.COUNTERS)
                                   for side in capacity.SIDES if side in pair and "total" in pair[side]}
    return result


def check_pair(source, public):
    """Zero exit alone cannot establish that the transferred report is complete."""
    try:
        if (public["passed"] is not True or source["failures"] != [] or source["error"] != ""
                or public["budgets"] != {"A": "passed", "B": "passed"}):
            raise ValueError("Unsuccessful E8 report")
        modes = [public["transfer_modes"][name] for name in capacity.DIRECTIONS]
        if "blocked" in modes or public["direct_passed"] != all(mode == "direct" for mode in modes):
            raise ValueError("Incomplete E8 transfer")
        capacity.check_checkpoint(source)
        capacity.check_host_clock(source["rounds"])
        interval = public["interval"]
        if not 0 < interval["fence_to_reads_ms"] < interval["fence_to_writes_ms"]:
            raise ValueError("Inconsistent recovery clocks")
        misses = set()
        for label in "AB":
            data = source["rounds"][label]
            capacity.operations(data, label, misses)
            for side in capacity.SIDES:
                for op in OPERATIONS:
                    row = public[label][side][op]
                    if not set(TIMES) <= row.keys() or row["active_ms"] <= 0:
                        raise ValueError("Missing operation timing")
                queue = public[label][side]["ci.pipeline"]["queue_ms"]
                if not queue["p50_ms"] <= queue["p95_ms"] <= queue["p99_ms"]:
                    raise ValueError("Inconsistent CI queue timing")
                for window in capacity.WINDOWS:
                    totals = capacity.service_totals(data["resources"][window][side], side)
                    if totals != public[label]["resources"][window][side]:
                        raise ValueError("Incomplete process totals")
            for window in capacity.WINDOWS:
                pair = public[label]["resources"][window]
                if any(pair["forge"][key] > pair["ce"][key] for key in ("cpu_ms", "mean_pss_bytes", "peak_pss_bytes")):
                    raise ValueError("Process budget missed")
        if misses:
            raise ValueError("Operation budget missed")
    except (AttributeError, KeyError, TypeError, OverflowError) as error:
        raise ValueError("Incomplete E8 report") from error


def observer_windows(source, record):
    rounds = record["rounds"]
    forge = source["environment"]["forge"]
    expected = {"run_id": source["run_id"], "revision": forge["revision"], "binary_sha256": forge["sha256"]}
    if (record["candidate"] != expected or record["profile_sha256"] != capacity.PROFILE_SHA
            or record["windows_sha256"] != capacity.windows_digest(capacity.digest(record["input_sha256"]), rounds)):
        raise ValueError("Unmatched capacity record")
    result = []
    misses = set()
    for label in "AB":
        for name in capacity.WINDOWS:
            item = rounds[label][name]
            if item.get("round") != label or item.get("window") != name:
                raise ValueError("Unmatched observation")
            data = capacity.resources(source["rounds"][label]["resources"][name], item, label, name,
                                      source["environment"]["limits"], misses)
            result.append({"round": label, "window": name, "samples": data["samples"],
                           "elapsed_ms": data["elapsed_ms"], "cgroup": data["cgroup"],
                           "database": {side: data[side]["database"] for side in capacity.SIDES}})
        capacity.check_database_limits(rounds[label])
    return {"windows": result, "misses": sorted(misses)}


def summarize(mode, stages, failed, raw, *, build=None, windows=None):
    if mode not in ("smoke", "performance", "compatibility", "full"):
        raise ValueError("Unexpected workload")
    sequence = ["cgroup", "clients", "smoke"]
    if mode in ("compatibility", "full"):
        sequence += ["build", "import", "reviews", "history", "rollback"]
    if mode in ("performance", "full"):
        sequence.append("paired")
    sequence.append("completed")
    if not stages or stages != sequence[:len(stages)] or (not failed and stages != sequence):
        raise ValueError("Missing or unexpected workload stages")
    report = {"mode": mode, "last_stage": stages[-1], "workload_passed": not failed}
    checks = report["checks"] = dict.fromkeys(sequence[:-1], "skipped")
    for stage in stages:
        if stage in checks:
            checks[stage] = "failed" if failed and stage == stages[-1] else "passed"
    if "paired" in stages:
        source = json.loads(raw, object_pairs_hook=capacity.unique) if raw else {}
        if source and build:
            env = source["environment"]
            if (env["driver_revision"] != build["revision"] or env["forge"]["revision"] != build["server_revision"]
                    or env["forge"]["sha256"] != build["server_sha256"]):
                raise ValueError("Unexpected E8 build")
        report["e8"] = observations(source)
        if windows:
            report["observer"] = observer_windows(source, json.loads(windows, object_pairs_hook=capacity.unique))
        if not failed:
            check_pair(source, report["e8"])
            if build and (not windows or report["observer"]["misses"]):
                raise ValueError("Missing or failed capacity observations")
    return report


def main():
    directory = Path(os.environ["RUNNER_TEMP"])
    base = directory / "vultr"
    stages = (base / "stages").read_text().splitlines()
    raw = base / "results"
    windows = base / "windows"
    build = {"revision": capacity.digest(os.environ["GITHUB_SHA"], 40)}
    if sys.argv[2] != "none":
        build["server_sha256"] = capacity.digest(sys.argv[2])
        build["server_revision"] = capacity.digest(os.environ["CANDIDATE_SHA"], 40)
    report = summarize(os.environ["MODE"], stages, int(sys.argv[1]) != 0,
                       raw.read_bytes() if raw.exists() else None, build=build,
                       windows=windows.read_bytes() if windows.exists() else None)
    report.update(build, provider="vultr", plan=PLAN, region=REGION)
    (directory / "benchmark.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    summary = f"Workload passed = {report['workload_passed']}. Last stage = {report['last_stage']}."
    print(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        print(f"### Vultr {report['mode']} on `{PLAN}` in `{REGION}`\n\n{summary}", file=out)
        print(f"\nDriver revision `{report['revision']}`", file=out)
        if "server_revision" in report:
            print(f"\nServer revision `{report['server_revision']}`", file=out)
        print("\nCheck the cleanup step to confirm the Vultr instance was removed.", file=out)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError, OSError):
        sys.exit("Invalid or unavailable lab report")
