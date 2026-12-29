"""Periodic Linux stack measurements for P01. CLI runs a disposable process-only control."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from ledger import ROOT, decode, digest, encode, fields, hexadecimal, require
import memory_trace as meter
from samples import natural, same
import stack_linux as linux

STACK = "linux-isolated-stack-v1"
CONTROL = "linux-tree-control-v1"
DATABASE = ("max_connections", "active", "blocked", "temp_bytes", "deadlocks", "queue_depth")
NET = ("rx_bytes", "tx_bytes")

# Match GitCrab's pending CI predicate in src/health/workers.sql, without the dashboard cap.
GITCRAB_SQL = """
SELECT json_build_object(
 'max_connections',current_setting('max_connections')::integer,
 'active',a.active,'blocked',a.blocked,'temp_bytes',d.temp_bytes,'deadlocks',d.deadlocks,
 'backend_pid',pg_backend_pid(),'epoch',json_build_array(d.datid::bigint,pg_postmaster_start_time(),d.stats_reset),
 'queue_depth',(SELECT count(*) FROM ci_jobs
                 WHERE status='pending' AND bridge_includes IS NULL AND NOT retried))
FROM pg_stat_database d CROSS JOIN (
 SELECT count(*) FILTER (WHERE state='active') AS active,
        count(*) FILTER (WHERE state='active' AND cardinality(pg_blocking_pids(pid))>0) AS blocked
 FROM pg_stat_activity WHERE backend_type='client backend'
) a WHERE d.datname=current_database() AND current_setting('track_counts')='on'
    AND current_setting('track_activities')='on';
"""


def schedule(plan):
    fields(plan, ("start_ns", "end_ns", "interval_ns", "max_lag_ns", "hz", "counts"))
    fields(plan["counts"], linux.ROLES)
    require(all(natural(n) and 0 < n <= 1024 for n in plan["counts"].values())
            and all(natural(plan[k]) and plan[k] > 0 for k in plan if k != "counts"), "invalid plan")
    start, end, step = plan["start_ns"], plan["end_ns"], plan["interval_ns"]
    require(plan["max_lag_ns"] < step and 2 <= (end-start)//step <= 10000 and (end-start) % step == 0,
            "incomplete window")
    return range(start, end+1, step)


def pressure(observed, stack):
    """The persistent observer must be a backend inside the measured database tree."""
    fields(observed, (*DATABASE, "epoch", "backend_pid"))
    pid = observed["backend_pid"]
    observers = [name for name, member in stack.members.items()
                 if name.startswith("database.") and name != "database.0" and member[0] == pid]
    require(natural(pid) and len(observers) == 1, "wrong observer backend")
    epoch = observed["epoch"]
    require(isinstance(epoch, list) and len(epoch) == 3 and natural(epoch[0]) and epoch[0] > 0
            and isinstance(epoch[1], str) and epoch[1]
            and (epoch[2] is None or isinstance(epoch[2], str) and epoch[2]), "missing database epoch")
    return dict(epoch_sha256=digest(encode(epoch)), observer=stack.aliases[observers[0]],
                **{key: observed[key] for key in DATABASE})


def delta(rows, key):
    values = [row[key] for row in rows]
    require(all(a <= b for a, b in zip(values, values[1:])), "counter reset")
    return values[-1] - values[0]


def resources(frames, backends):
    db, cg, devices = [], [], {}
    for i, frame in enumerate(frames):
        row = frame["resources"]
        fields(row, ("boundary", "database", "network", "cgroup", "start_ns", "query_ns", "end_ns"))
        require(all(natural(row[k]) for k in ("start_ns", "query_ns", "end_ns"))
                and max(m["end_ns"] for m in frame["members"].values()) <= row["start_ns"]
                < row["query_ns"] < row["end_ns"] <= frame["end_ns"], "resource clock mismatch")
        hexadecimal(row["boundary"], 32)
        require(row["boundary"] == frames[0]["resources"]["boundary"], "accounting boundary changed")
        group, database, net = row["cgroup"], row["database"], row["network"]
        fields(group, (*linux.CUMULATIVE, *linux.GAUGES))
        require(all(natural(n) for n in group.values())
                and 0 < group["memory_bytes"] <= group["peak_bytes"], "invalid cgroup")
        cg.append(group)
        fields(database, ("epoch_sha256", "observer", *DATABASE))
        hexadecimal(database["observer"], 32)
        require(database["observer"] in backends, "observer absent from database tree")
        hexadecimal(database["epoch_sha256"])
        require(all(natural(database[k]) for k in DATABASE)
                and database["blocked"] < database["active"] <= database["max_connections"],
                "invalid database counters")
        require(not i or all(database[k] == db[0][k] for k in ("epoch_sha256", "max_connections", "observer")),
                "database changed")
        db.append(database)
        require(isinstance(net, dict) and net and (not i or net.keys() == devices.keys()), "network devices changed")
        for name, point in net.items():
            hexadecimal(name, 32)
            fields(point, NET)
            require(all(natural(n) for n in point.values()), "invalid network sample")
            devices.setdefault(name, []).append(point)

    totals = {k: delta(cg, k) for k in linux.CUMULATIVE}
    require(totals["usage_us"] > 0, "inactive stack")
    totals["reported_peak_bytes"] = cg[-1]["peak_bytes"]
    totals["peak_growth_bytes"] = totals.pop("peak_bytes")
    for key in linux.GAUGES:
        totals["mean_" + key] = sum(g[key] for g in cg) // len(cg)
        totals["sampled_peak_" + key] = max(g[key] for g in cg)
    return dict(cgroup=totals,
                network={k: sum(delta(series, k) for series in devices.values()) for k in NET},
                database=dict(max_connections=db[0]["max_connections"],
                              peak_active=max(r["active"] for r in db),
                              peak_blocked=max(r["blocked"] for r in db),
                              peak_queue_depth=max(r["queue_depth"] for r in db),
                              temp_bytes=delta(db, "temp_bytes"), deadlocks=delta(db, "deadlocks")))


def summarize(raw, *, plan, profile=STACK):
    due = schedule(plan)
    fields(raw, ("plan", "profile", "clock", "frames"))
    require(profile in (STACK, CONTROL) and raw["profile"] == profile and raw["clock"] == "perf_counter_ns"
            and same(raw["plan"], plan), "wrong sampling plan or profile")
    frames = raw["frames"]
    require(isinstance(frames, list) and len(frames) == len(due), "incomplete frames")
    roles = [f"{role}.{i}" for role in linux.ROLES for i in range(plan["counts"][role])]
    samples, lag = [], []
    for frame, deadline in zip(frames, due):
        fields(frame, ("slot", "due_ns", "start_ns", "end_ns", "members", "resources"))
        fields(frame["members"], roles)
        require(all(natural(frame[k]) for k in ("due_ns", "start_ns", "end_ns"))
                and frame["due_ns"] == deadline
                and deadline <= frame["start_ns"] < frame["end_ns"] <= deadline + plan["max_lag_ns"],
                "missed sampling deadline")
        samples.append(dict(slot=frame["slot"], members=frame["members"]))
        lag.append(frame["end_ns"] - deadline)
    series = meter.process_summary(samples, roles, plan["hz"], plan["interval_ns"] + plan["max_lag_ns"])
    for frame in frames:
        members = frame["members"]
        require(frame["start_ns"] <= members[roles[0]]["start_ns"]
                and members[roles[-1]]["end_ns"] <= frame["end_ns"], "scan outside sampling slot")
    services = {}
    for role in linux.ROLES:
        names = [name for name in roles if name.startswith(role + ".")]
        totals = [{k: sum(frame["members"][name][k] for name in names) for k in meter.MEMORY + meter.COUNTERS}
                  for frame in frames]
        services[role] = meter.metrics(totals, plan["hz"])
    if profile == CONTROL:
        require(all(frame["resources"] is None for frame in frames), "unexpected control scope")
        signals = None
    else:
        backends = {row["member"] for name, row in frames[0]["members"].items()
                    if name.startswith("database.") and name != "database.0"}
        signals = resources(frames, backends)
    return dict(samples=len(frames), max_completion_lag_ns=max(lag), max_gap_ns=series["max_gap_ns"],
                max_scan_ns=max(f["end_ns"]-f["start_ns"] for f in frames),
                services=services, process_sum=series["children_sum"], resources=signals,
                capacity_verified=False)


def verify(bundle, *, plan, profile=STACK):
    fields(bundle, ("raw", "summary"))
    expected = summarize(bundle["raw"], plan=plan, profile=profile)
    require(same(bundle["summary"], expected), "stack summary differs")
    return expected


def collect(children, *, plan, observe):
    """Caller owns the isolated stack and the read-only, time-bounded database callback."""
    require(callable(observe), "missing pressure probe")
    return _record(children, plan, STACK, observe)


def _record(children, plan, profile, observe):
    plan = decode(encode(plan))
    due = schedule(plan)
    require(plan["hz"] == os.sysconf("SC_CLK_TCK"), "wrong tick rate")
    stack = linux.Stack(children, plan["counts"], isolated=profile == STACK)
    raw = dict(plan=plan, profile=profile, clock="perf_counter_ns", frames=[])
    for slot, deadline in enumerate(due):
        wait = deadline - time.perf_counter_ns()
        if wait > 0:
            time.sleep(wait / 1e9)
        start = time.perf_counter_ns()
        require(start < deadline + plan["max_lag_ns"], "missed sampling start")
        stack.check()
        if profile == CONTROL:
            observe(slot)
        members = stack.snapshot()
        signals = None
        if profile == STACK:
            signals = dict(start_ns=time.perf_counter_ns(), **stack.resources())
            signals["query_ns"] = time.perf_counter_ns()
            signals["database"] = pressure(observe(), stack)
            signals["end_ns"] = time.perf_counter_ns()
        stack.check()
        end = time.perf_counter_ns()
        require(end <= deadline + plan["max_lag_ns"], "missed sampling deadline")
        raw["frames"].append(dict(slot=slot, due_ns=deadline, start_ns=start, end_ns=end,
                                  members=members, resources=signals))
    return dict(raw=raw, summary=summarize(raw, plan=plan, profile=profile))


def control_plan(start, hz):
    return dict(start_ns=start, end_ns=start+1_000_000_000, interval_ns=250_000_000,
                max_lag_ns=200_000_000, hz=hz, counts=dict.fromkeys(linux.ROLES, 1))


def control():
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT))
    with ExitStack() as context:
        children = {role: context.enter_context(meter.child()) for role in linux.ROLES}

        def allocate(slot):
            for peak, process in enumerate(children.values(), 1):
                process.stdin.write(b"1\n" if slot == peak else b"0\n")
                process.stdin.flush()
                require(select.select([process.stdout], [], [], 1)[0]
                        and process.stdout.readline() == b"ok\n", "meter child unavailable")

        allocate(0)
        plan = control_plan(time.perf_counter_ns(), os.sysconf("SC_CLK_TCK"))
        trace = _record(children, plan, CONTROL, allocate)
    return dict(driver_sha=revision, driver_dirty=dirty, start_ns=plan["start_ns"], hz=plan["hz"], trace=trace)


def check_control(record):
    fields(record, ("driver_sha", "driver_dirty", "start_ns", "hz", "trace"))
    hexadecimal(record["driver_sha"], 40)
    require(type(record["driver_dirty"]) is bool and natural(record["start_ns"]), "invalid control metadata")
    trace = record["trace"]
    summary = verify(trace, plan=control_plan(record["start_ns"], record["hz"]), profile=CONTROL)
    for slot, role in enumerate(linux.ROLES, 1):
        pss = [f["members"][role + ".0"]["pss_bytes"] for f in trace["raw"]["frames"]]
        require(pss[slot] >= max(v for i, v in enumerate(pss) if i != slot) + meter.MIB, "missing allocation")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if bool(args.verify) != bool(args.sha256):
        parser.error("--verify requires --sha256, --out computes it")
    try:
        if args.verify:
            data = args.verify.read_bytes()
            require(digest(data) == args.sha256, "digest mismatch")
        else:
            require(not args.out.resolve().is_relative_to(ROOT), "keep traces outside the checkout")
            data = encode(control())
        summary = check_control(decode(data))
        if args.out:
            with open(args.out, "xb", opener=meter.private_open) as output:
                output.write(data)
        print(f"process control only, {summary['samples']} frames, sha256={digest(data)}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("stack control blocked", type(error).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
