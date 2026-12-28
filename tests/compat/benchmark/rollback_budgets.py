#!/usr/bin/env python3
"""D07. Check predeclared limits on a disposable rollback and replay its private receipt."""
import argparse
from pathlib import Path
import signal
import subprocess
import sys

import ledger
import migration
import rollback
import snapshot

STAGES = ("started", "checkpoint", "receiver", "write-3", "write-4", "write-5", "interrupted",
          "frozen", "recovered", "stopped", "restored", "applied", "read", "write", "verified",
          "refenced", "finished")
LIMITS = ("rpo", "rto", "downtime")


def source(module):
    return ledger.digest(Path(module.__file__).read_bytes())


def plan(targets):
    ledger.fields(targets, LIMITS)
    ledger.require(all(v is None or type(v) is int and v >= 0 for v in targets.values()), "invalid target")
    sources = {mod.__name__: source(mod) for mod in (rollback, snapshot, ledger, migration)}
    sources["rollback_budgets"] = ledger.digest(Path(__file__).read_bytes())
    return dict(version=1, sources=sources, targets_ns=targets.copy())


def check_recovery(trial):
    ledger.fields(trial, ("profile", "live_ce", "execution", "accepted", "recovered", "rolled_back",
                          "client_sha256", "client_events", "implementation_sha256", "delta", "postgres",
                          "checkpoint", "explicit_acknowledgements", "confirmed_by_read", "independent_clusters",
                          "measured_ns", "readiness", "post_write", "write_probe"))
    ledger.require(trial["profile"] == "synthetic-pg-bare-git" and trial["live_ce"] == "not_run"
                   and trial["execution"] == dict.fromkeys(rollback.PHASES, "not_run")
                   and trial["readiness"] == "unresolved" and trial["implementation_sha256"] == source(rollback),
                   "unexpected driver or scope")
    ledger.require(isinstance(trial["postgres"], str) and trial["postgres"].isdigit(), "missing PostgreSQL version")
    probe = trial["write_probe"]
    ledger.fields(probe, ("returned_xmin", "observed_xmin"))
    xid = probe["returned_xmin"]
    ledger.require(isinstance(xid, str) and xid.isascii() and xid.isdigit() and xid == probe["observed_xmin"],
                   "unconfirmed writer transaction")
    ledger.hexadecimal(trial["checkpoint"])
    delta = trial["delta"]
    ledger.fields(delta, ("bundle", "database", "deleted_refs"))
    ledger.hexadecimal(delta["database"])
    ledger.fields(delta["bundle"], ("bytes", "sha256"))
    ledger.hexadecimal(delta["bundle"]["sha256"])
    ledger.require(type(delta["bundle"]["bytes"]) is int and delta["bundle"]["bytes"] > 0
                   and delta["deleted_refs"] == ["refs/heads/topic"], "missing delta")
    for field, expected in (("independent_clusters", 3), ("explicit_acknowledgements", 2), ("confirmed_by_read", 1)):
        ledger.require(type(trial[field]) is int and trial[field] == expected, "incomplete trial")
    events = trial["client_events"]
    ledger.require(isinstance(events, list), "missing journal")
    for event in events:
        ledger.fields(event, ("status", "value"))
    ledger.require(ledger.digest(b"".join(map(ledger.encode, events))) == trial["client_sha256"], "journal changed")
    try:
        entries = rollback.accepted_events(events)
    except snapshot.CheckpointError as error:
        raise ValueError("unsettled operations") from error
    for i, entry in zip(rollback.IDS, entries, strict=True):
        size = len(entry["head"])
        ledger.require(size in (40, 64), "invalid object length")
        ledger.hexadecimal(entry["head"], size)
        ledger.hexadecimal(entry["parent"], size)
        expected = dict(operation=f"write-{i}", project=i, receipt=i+11, pending=True, head=entry["head"],
                        parent=entry["parent"], payload_sha256=ledger.digest(bytes([i])*4096))
        ledger.require(ledger.encode(expected) == ledger.encode(entry), "wrong operation")
    ledger.require([e["parent"] for e in entries[1:]] == [e["head"] for e in entries[:-1]]
                   and len({e["head"] for e in entries}) == len(entries), "wrong history")
    expected = rollback.compare(entries, entries, "accepted")
    for leg in ("accepted", "recovered", "rolled_back", "post_write"):
        ledger.require(trial[leg] == expected, "unreconciled operations")
    return entries[-1]["operation"]


def assess(targets, timeline, trial, failure):
    completed = STAGES[:len(timeline)]
    ledger.require(set(timeline) == set(completed) and completed, "non-contiguous evidence")
    stamps = [timeline[key] for key in completed]
    ledger.require(all(type(s) is int and s >= 0 for s in stamps)
                   and all(a < b for a, b in zip(stamps, stamps[1:])), "invalid monotonic interval")
    if failure is not None:
        ledger.require(trial is None and len(completed) < len(STAGES), "wrong failure evidence")
        stage = STAGES[len(completed)]
        if failure != "unavailable":
            ledger.fields(failure, ("leg", "discrepancies"))
            ledger.require(failure["discrepancies"] and
                           (stage == "recovered" and failure["leg"] == "recovered"
                            or stage in ("read", "verified") and failure["leg"] == "rolled_back"),
                           "misplaced mismatch")
        return dict(status="blocked", failed_at=stage, blocked=list(STAGES[len(completed)+1:]),
                    actual_ns=None, recovery_point=None, checks=dict.fromkeys(LIMITS, "blocked"),
                    readiness="unresolved")
    ledger.require(completed == STAGES and isinstance(trial, dict), "unfinished trial")
    point = check_recovery(trial)
    times = trial["measured_ns"]
    ledger.fields(times, ("source_freeze", "initial_copy", "receiver_fence", "rollback_to_read",
                          "rollback_to_write", "rollback_verified"))
    start = timeline["interrupted"]
    for field, stage in (("receiver_fence", "frozen"), ("rollback_to_read", "read"),
                         ("rollback_to_write", "write"), ("rollback_verified", "verified")):
        ledger.require(type(times[field]) is int and times[field] == timeline[stage]-start, "interval changed")
    ledger.require(all(type(times[k]) is int and times[k] > 0 for k in ("source_freeze", "initial_copy"))
                   and times["source_freeze"]+times["initial_copy"] <= timeline["checkpoint"]-timeline["started"],
                   "invalid checkpoint timing")
    # A quiet gap before fencing is not data loss. Every submitted operation was settled and matched.
    actual = dict(rpo=0, rto=times["rollback_verified"], downtime=times["rollback_to_write"])
    checks = {key: "unset" if target is None else "met" if actual[key] <= target else "exceeded"
              for key, target in targets.items()}
    status = "exceeded" if "exceeded" in checks.values() else "unresolved" if "unset" in checks.values() else "met"
    return dict(status=status, checks=checks, actual_ns=actual, recovery_point=point,
                response_age_ns=start-timeline[point], readiness="unresolved")


def run(targets):
    header = plan(targets)
    timeline = {}
    trial = failure = None
    try:
        trial = rollback.exercise(timeline)
        # Only the pre-run plan owns targets. The standalone driver carries legacy unset markers.
        del trial["rpo_target"], trial["rto_target"]
    except rollback.Mismatch as error:
        failure = dict(leg=error.leg, discrepancies=error.discrepancies)
    except (snapshot.CheckpointError, OSError, subprocess.SubprocessError):
        failure = "unavailable"
    return dict(**header, timeline_ns=timeline, trial=trial, failure=failure,
                assessment=assess(header["targets_ns"], timeline, trial, failure))


def verify(raw, receipt, targets):
    ledger.require(ledger.digest(raw) == receipt, "receipt mismatch")
    record = ledger.decode(raw)
    header = plan(targets)
    ledger.fields(record, (*header, "assessment", "timeline_ns", "trial", "failure"))
    ledger.require(ledger.encode({key: record[key] for key in header}) == ledger.encode(header), "plan changed")
    result = assess(targets, record["timeline_ns"], record["trial"], record["failure"])
    ledger.require(ledger.encode(result) == ledger.encode(record["assessment"]), "assessment changed")
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--synthetic", action="store_true")
    mode.add_argument("--verify", type=Path)
    cli.add_argument("--sha256")
    for key in LIMITS:
        cli.add_argument("--"+key+"-ns", type=int, dest=key, help="inclusive maximum, omitted means unresolved")
    args = cli.parse_args()
    if (args.verify is None) != (args.sha256 is None):
        cli.error("--verify needs --sha256 and vice versa")
    targets = {key: getattr(args, key) for key in LIMITS}
    try:
        if args.synthetic:
            report = run(targets)
            result = report["assessment"]
        else:
            report = result = verify(args.verify.read_bytes(), args.sha256, targets)
        print(ledger.encode(report).decode().strip())
        return 0 if result["status"] == "met" else 1
    except (ValueError, KeyError, TypeError, IndexError, OSError, snapshot.CheckpointError):
        print("Invalid D07 plan or evidence", file=sys.stderr)
        return 2


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
