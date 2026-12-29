"""Measure a cold GitCrab process through the first authenticated owner request."""

import time

import budgets
import clients_git as local
import ledger
import samples
import samples_local
import workload_profiles

PROFILE = "cold-app-v1"


def assess(record):
    spec = workload_profiles.load(PROFILE)
    ledger.require((spec["clients"], spec["warmup"], spec["timed"]) == (1, 0, 1)
                   and spec["fixture"]["username"] == samples_local.OWNER, "unexpected cold workload")
    launch, request = record["launch"], record["request"]
    ledger.fields(launch, ("start_ns", "listeners_ns", "verified_ns"))
    ledger.fields(request, ("start_ns", "end_ns", "status", "json", "owner", "received_bytes"))
    start, ready, verified = (launch[k] for k in ("start_ns", "listeners_ns", "verified_ns"))
    sent, done = request["start_ns"], request["end_ns"]
    ledger.require(all(samples.natural(n) for n in (start, ready, verified, sent, done))
                   and start < ready <= verified <= sent < done, "invalid launch clock")
    ledger.require(samples.natural(request["status"]) and 100 <= request["status"] <= 599
                   and samples.natural(request["received_bytes"])
                   and type(request["json"]) is bool and type(request["owner"]) is bool, "invalid owner receipt")
    ok = request["status"] == 200 and request["json"] and request["owner"] and request["received_bytes"] > 0
    return dict(attempts=1, successful=int(ok), elapsed_ns=done-start, listeners_ns=ready-start,
                verification_ns=verified-ready, request_ns=done-sent, dispatch_ns=sent-verified,
                sparse=[k for k, minimum in budgets.REQUIREMENTS.items() if minimum > 1],
                paired=False, behavioral_passes=0, performance_approved=False)


def first(proc, port, token, record, **_):
    """The launcher checked the listener log and binary without issuing HTTP."""
    record["stage"] = "first_user"
    trace = {}
    start = time.perf_counter_ns()
    status, headers, body = local.client.request(f"http://127.0.0.1:{port}", token, "GET", "/user",
                                                 timeout=samples.TIMEOUT, trace=trace)
    end = time.perf_counter_ns()
    owner = samples.semantic("user", body, None) and body.get("is_admin", False) is False
    record["request"] = dict(start_ns=start, end_ns=end, status=status, received_bytes=trace["received_bytes"],
                             json=headers["Content-Type"].strip().lower() == "application/json", owner=owner)


def verify(record, *, binary_sha256, source_sha):
    ledger.fields(record, ("profile", "profile_sha256", "binary_sha256", "source_sha_declared", "driver_sha",
                           "driver_dirty", "postgres", "stage", "no_ci", "launch", "request", "summary"))
    ledger.hexadecimal(record["driver_sha"], 40)
    ledger.hexadecimal(binary_sha256)
    ledger.hexadecimal(source_sha, 40)
    ledger.require(record["profile"] == PROFILE and record["profile_sha256"] == workload_profiles.PINS[PROFILE]
                   and record["binary_sha256"] == binary_sha256 and record["source_sha_declared"] == source_sha
                   and record["stage"] == "finished" and record["no_ci"] is True and record["driver_dirty"] is False
                   and samples.natural(record["postgres"]) and 170000 <= record["postgres"] < 180000,
                   "inconsistent run identity")
    summary = assess(record)
    ledger.require(samples.same(record["summary"], summary), "summary mismatch")
    return summary


def run(args, record):
    record.update(profile=PROFILE, profile_sha256=workload_profiles.PINS[PROFILE], launch={})
    workload_profiles.load(PROFILE)
    samples_local.isolated(args, record, first, launch=record["launch"])
    record["summary"] = assess(record)
    verify(record, binary_sha256=args.binary_sha256, source_sha=args.source_sha)


def report(summary, digest):
    print(f"GitCrab {PROFILE} {summary['successful']}/1 first requests, sparse, sha256={digest}")
    return int(summary["successful"] != 1)


if __name__ == "__main__":
    raise SystemExit(samples_local.trial_cli(__doc__, run, verify, report))
