"""Replayable samples for DB Swap's serial four-GET diagnostic, independent of capacity trials."""
import http.client
import json
import math
import statistics
import subprocess
import time


GETS = {
    "user": "/user",
    "project": "/projects/swap-lab%2Fsample",
    "issues": "/projects/swap-lab%2Fsample/issues?per_page=1",
    "branches": "/projects/swap-lab%2Fsample/repository/branches",
}
PHASE = {"ce": "seed", "rust": "seed", "B": "replay", "C": "replay"}
TIMEOUT = 30
CYCLE = len(GETS)
PROFILE = "db-swap-serial-get-v1"
PSS_SCOPE = "web process PSS, MiB (database and auxiliary services excluded)"
REQUEST = {"operation", "stage", "attempt", "scheduled_ns", "start_ns", "end_ns", "transport",
           "received_bytes", "http_status", "payload_ok", "semantic_ok"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def natural(value):
    return type(value) is int and 0 <= value < 2**63


def same(a, b):
    # JSON equality in Python would allow booleans to replace zero or one.
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def metadata(target, count):
    require(isinstance(target, str) and target in PHASE, "unknown DB Swap target")
    require(natural(count) and count > 0 and count % CYCLE == 0, "incomplete measurement plan")
    return dict(profile=PROFILE, target=target, phase=PHASE[target], count=count,
                trial=1, role="owner", client="python.http.client", connection="fresh",
                clock="perf_counter_ns", concurrency=1, socket_timeout_s=TIMEOUT, memory_scope=PSS_SCOPE)


def semantic(operation, body, project_id):
    """Minimum fixture checks, independent of the full workload's schema assertions."""
    if operation == "user":
        return (isinstance(body, dict) and natural(body.get("id")) and body["id"] > 0
                and body.get("username") == "swapowner")
    if operation == "project":
        return (isinstance(body, dict) and natural(body.get("id")) and body["id"] > 0
                and body.get("path_with_namespace") == "swap-lab/sample" and body.get("visibility") == "private")
    if not isinstance(body, list) or not body or not all(isinstance(item, dict) for item in body):
        return False
    if operation == "issues":
        return (len(body) == 1 and natural(body[0].get("iid")) and body[0]["iid"] > 0
                and natural(body[0].get("project_id")) and body[0]["project_id"] == project_id)
    return any(item.get("name") == "main" and isinstance(item.get("commit"), dict)
               and isinstance(item["commit"].get("id"), str) and item["commit"]["id"] for item in body)


def collect(target, count, fetch, memory, *, clock=time.perf_counter_ns):
    """Run one closed-loop trial. The caller supplies the existing transport and PSS probe."""
    raw = metadata(target, count)
    requests, pss = [], []
    raw.update(requests=requests, pss=pss)

    def sample(index):
        try:
            value = memory() if memory else None
        except (OSError, subprocess.SubprocessError):
            value = None
        pss.append(dict(before=index, at_ns=clock(), mib=value))

    project_id = None
    scheduled = clock()
    for i in range(-CYCLE, count):
        if i == 0:
            raw["window_start_ns"] = scheduled = clock()
        if i >= 0 and i % (count // CYCLE) == 0:
            sample(i)
        operation = tuple(GETS)[i % CYCLE]
        trace = {}
        start = clock()
        try:
            status, body = fetch(GETS[operation], trace)
            transport = "ok"
        except (OSError, http.client.HTTPException) as exc:
            transport = "timeout" if isinstance(exc, TimeoutError) else "error"
            status, body = None, None
        end = clock()
        payload_ok = status == 200 and isinstance(body, (dict, list))
        semantic_ok = payload_ok and semantic(operation, body, project_id)
        if operation == "project":
            project_id = body["id"] if semantic_ok else None
        requests.append(dict(operation=operation, stage="warmup" if i < 0 else "timed",
                             attempt=1 if i < 0 else i // CYCLE + 1,
                             scheduled_ns=scheduled, start_ns=start, end_ns=end,
                             received_bytes=trace.get("received_bytes") if transport == "ok" else 0,
                             http_status=status, transport=transport,
                             payload_ok=payload_ok, semantic_ok=semantic_ok))
        scheduled = end
    raw["window_end_ns"] = scheduled
    sample(count)
    return {"raw": raw, "summary": summarize(raw, target=target, count=count)}


def nearest(values):
    ordered = sorted(values)
    return {f"p{p}": ordered[(len(ordered) * p - 1) // 100] for p in (50, 95, 99)}


def statistics_for(rows, window_ns):
    success = [r for r in rows if r["semantic_ok"]]
    seconds = window_ns / 1e9
    return dict(attempts=len(rows), successes=len(success), failures=len(rows) - len(success),
                timeouts=sum(r["transport"] == "timeout" for r in rows),
                transport_errors=sum(r["transport"] == "error" for r in rows),
                http_errors=sum(r["transport"] == "ok" and r["http_status"] != 200 for r in rows),
                semantic_errors=sum(r["http_status"] == 200 and not r["semantic_ok"] for r in rows),
                latency_ns=nearest(r["end_ns"] - r["start_ns"] for r in rows),
                delay_ns=nearest(r["start_ns"] - r["scheduled_ns"] for r in rows),
                successful_rps=len(success) / seconds, offered_rps=len(rows) / seconds,
                successful_bytes_per_s=sum(r["received_bytes"] for r in success) / seconds)


def check_row(row, index, scheduled):
    require(isinstance(row, dict) and row.keys() == REQUEST, "invalid request fields")
    require(row["operation"] == tuple(GETS)[index % CYCLE]
            and row["stage"] == ("warmup" if index < 0 else "timed")
            and natural(row["attempt"]) and row["attempt"] == (1 if index < 0 else index // CYCLE + 1),
            "unexpected operation, stage or attempt")
    require(all(natural(row[k]) for k in ("scheduled_ns", "start_ns", "end_ns", "received_bytes"))
            and (scheduled is None or row["scheduled_ns"] == scheduled)
            and row["scheduled_ns"] <= row["start_ns"] < row["end_ns"], "invalid request clock or size")
    status = row["http_status"]
    require(type(row["payload_ok"]) is bool and type(row["semantic_ok"]) is bool
            and (not row["semantic_ok"] or row["payload_ok"]), "invalid outcome flags")
    if row["transport"] == "ok":
        require(natural(status) and 100 <= status <= 599
                and (not row["payload_ok"] or (status == 200 and row["received_bytes"] > 0)),
                "inconsistent HTTP response")
    else:
        require(row["transport"] in ("timeout", "error") and status is None
                and not row["payload_ok"] and row["received_bytes"] == 0, "inconsistent transport failure")


def check_pss(pss, timed):
    require(isinstance(pss, list) and len(pss) == CYCLE + 1, "incomplete PSS series")
    readings = []
    for row, index in zip(pss, range(0, len(timed) + 1, len(timed) // CYCLE)):
        require(isinstance(row, dict) and row.keys() == {"before", "at_ns", "mib"}
                and natural(row["before"]) and row["before"] == index and natural(row["at_ns"]),
                "invalid PSS reading")
        if index < len(timed):
            require(timed[index]["scheduled_ns"] <= row["at_ns"] <= timed[index]["start_ns"],
                    "PSS reading outside its sampling slot")
        else:
            require(row["at_ns"] >= timed[-1]["end_ns"], "early final PSS reading")
        value = row["mib"]
        if value is not None:
            require(type(value) in (int, float) and 0 < value < 2**63 and math.isfinite(value), "invalid PSS")
            readings.append(value)
    complete = len(readings) == len(pss)
    return dict(complete=complete, count=len(readings),
                mean_mib=statistics.mean(readings) if complete else None,
                peak_mib=max(readings) if complete else None)


def summarize(raw, *, target, count):
    """Rebuild from the independent expected target and planned timed count."""
    meta = metadata(target, count)
    require(isinstance(raw, dict) and raw.keys() == meta.keys() | {"requests", "pss", "window_start_ns", "window_end_ns"}
            and same({key: raw[key] for key in meta}, meta), "unexpected trial metadata")
    rows = raw["requests"]
    require(isinstance(rows, list) and len(rows) == count + CYCLE, "incomplete request series")
    start, end = raw["window_start_ns"], raw["window_end_ns"]
    require(natural(start) and natural(end) and start < end, "invalid trial window")
    previous = None
    for i, row in enumerate(rows, -CYCLE):
        if i == 0:
            require(start >= previous, "warmup overlaps measured window")
            previous = start
        check_row(row, i, previous)
        previous = row["end_ns"]
    require(previous == end, "truncated trial window")
    timed = rows[CYCLE:]
    memory = check_pss(raw["pss"], timed)
    warmup_failures = sum(not r["semantic_ok"] for r in rows[:CYCLE])
    groups = {op: statistics_for([r for r in timed if r["operation"] == op], end - start) for op in GETS}
    total = statistics_for(timed, end - start)
    return dict(window_ns=end - start, operations=groups, all=total, pss=memory,
                warmup_failures=warmup_failures,
                all_successful=memory["complete"] and warmup_failures == total["failures"] == 0)


def verify(performance, *, target, count):
    require(isinstance(performance, dict) and performance.keys() == {"raw", "summary"}, "invalid sample bundle")
    summary = summarize(performance["raw"], target=target, count=count)
    require(same(performance["summary"], summary), "summary does not match samples")
    return summary


def verify_run(run, *, target, count):
    """Reconcile a DB Swap leg with its four-GET series, including honest failures."""
    cases = run.get("cases", {})
    check = cases.get("perf.success")
    if "performance" not in run:
        require(run.get("metrics", {}) == {} and "latency_ms" not in run
                and ("perf.success" not in cases or
                     (isinstance(check, dict) and check.get("kind") == "skip" and check.get("ok") is False)),
                "performance claim without samples")
        return None
    require(run.get("started") is True and run.get("target") == target and run.get("phase") == PHASE[target],
            "measurement on the wrong DB Swap leg")
    summary = verify(run["performance"], target=target, count=count)
    require(same(check, dict(kind="check", ok=summary["all_successful"])), "incorrect perf.success")

    # The historical mixed rate counts payloads and excludes pauses. P01 uses wall time and semantic success.
    rows = run["performance"]["raw"]["requests"][CYCLE:]
    durations = [(r["end_ns"] - r["start_ns"]) / 1e6 for r in rows]
    successes = sum(r["payload_ok"] for r in rows)
    metrics = dict(samples=count, failures=count-successes, rps=round(successes*1000/sum(durations), 2))
    for rank, ns in summary["all"]["latency_ns"].items():
        metrics[rank + "_ms"] = round(ns/1e6, 3)
    pss = summary["pss"]
    if pss["complete"]:
        metrics.update(scope=PSS_SCOPE, mean_mib=round(pss["mean_mib"], 2), peak_mib=round(pss["peak_mib"], 2))
    require(same(run.get("metrics"), metrics) and same(run.get("latency_ms"), [round(d, 4) for d in durations]),
            "mixed metrics do not match samples")
    return summary
