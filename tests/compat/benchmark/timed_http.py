"""Collect an isolated GitCrab P02 HTTP workload and verify its private evidence."""
import argparse
import http.client
from pathlib import Path
import signal
import subprocess
import sys
import time

import budgets
import graphql_reads
import ledger
import memory_trace
import rest_client
import rest_local
import samples
import samples_local
import timed_wiki
import workload_profiles

ISSUES = "issue-write-v1"
GRAPHQL = "graphql-metadata-v1"
WIKI = timed_wiki.PROFILE
PROFILES = (ISSUES, GRAPHQL, WIKI)
WARMUP = 8
COUNT = 80
SLOTS = range(WARMUP, WARMUP + COUNT + 1, COUNT // 4)


def plan(name):
    ledger.require(name in PROFILES, "unsupported profile")
    spec = workload_profiles.load(name)
    ledger.require((spec["clients"], spec["warmup"], spec["timed"]) == (1, WARMUP, COUNT),
                   "unsupported window")
    workload = workload_profiles.workload(spec)
    rows = [dict(row, stage=stage) for stage in ("warmup", "timed") for row in workload[stage][0]]
    if name == WIKI:
        for row in rows:
            row.update(body_sha256=ledger.digest(b""), expected=timed_wiki.expected())
    return rows


def positive(value):
    return samples.natural(value) and value > 0


def issue(serial, actor, project, status, media, body):
    """Keep only an opaque ID and the result of the synthetic fixture checks."""
    obj = body if isinstance(body, dict) else {}
    author = obj.get("author")
    iid = obj.get("iid")
    key = obj.get("id")
    valid = (positive(key) and positive(iid) and iid == serial and isinstance(author, dict)
             and positive(author.get("id")) and author["id"] == actor
             and positive(obj.get("project_id")) and obj["project_id"] == project
             and obj.get("title") == f"P02-{serial:04d}" and obj.get("state") == "opened")
    return dict(status=status, json=media, projection=valid, iid=iid if positive(iid) else None,
                identity=ledger.digest(ledger.encode(key)) if positive(key) else None)


def observation(record, serial, previous):
    start, end = record["start_ns"], record["end_ns"]
    ledger.require(samples.natural(start) and samples.natural(end) and previous <= start < end
                   and positive(record["serial"]) and record["serial"] == serial, "invalid serial or clock")
    seen = record["observed"]
    ledger.require(isinstance(seen, dict) and samples.natural(seen.get("status"))
                   and 100 <= seen["status"] <= 599 and type(seen.get("json")) is bool,
                   "invalid HTTP observation")
    return seen


def valid_issue(seen, serial, status):
    ledger.fields(seen, ("status", "json", "identity", "iid", "projection"))
    if seen["identity"] is not None:
        ledger.hexadecimal(seen["identity"])
    ledger.require(type(seen["projection"]) is bool and (seen["iid"] is None or positive(seen["iid"])),
                   "invalid issue fields")
    return (seen["status"] == status and seen["json"] and seen["projection"]
            and seen["iid"] == serial and seen["identity"] is not None)


def valid_read(name, seen, expected):
    keys = ("status", "json", "projection")
    ledger.fields(seen, (*keys, "errors") if name == GRAPHQL else keys)
    if seen["projection"] is not None:
        ledger.hexadecimal(seen["projection"])
    errors = seen.get("errors", 0)
    ledger.require(samples.natural(errors), "invalid error count")
    return (seen["status"] == 200 and seen["json"] and errors == 0
            and seen["projection"] == expected)


def assess(name, rows, checks, memory):
    specs = plan(name)
    ledger.require(isinstance(rows, list) and len(rows) == len(specs) and isinstance(checks, list)
                   and len(checks) == (len(rows) if name == ISSUES else 0), "incomplete window")
    summary = memory_trace.summarize(memory, **samples_local.PLAN)
    probes = dict(zip(SLOTS, memory["frames"], strict=True))
    previous = persisted = successful = 0
    differences, times = [], []
    identities = set()
    accepted = {}
    for i, (row, spec) in enumerate(zip(rows, specs, strict=True)):
        ledger.fields(row, ("serial", "stage", "request", "start_ns", "end_ns", "observed"))
        serial = spec["serial"]
        ledger.require(row["stage"] == spec["stage"] and row["request"] == spec["body_sha256"],
                       "request differs from profile")
        if i in probes:
            probe = probes[i]["members"]["app"]
            ledger.require(previous <= probe["start_ns"], "early process sample")
            previous = probe["end_ns"]
        seen = observation(row, serial, previous)
        previous = row["end_ns"]
        if name == ISSUES:
            ok = valid_issue(seen, serial, 201)
            if not ok:
                differences.append(f"{serial}.write")
            if seen["identity"] is not None:
                if seen["identity"] in identities:
                    differences.append(f"{serial}.duplicate")
                    ok = False
                identities.add(seen["identity"])
            if ok:
                accepted[serial] = seen["identity"]
        else:
            ok = valid_read(name, seen, spec["expected"])
            if not ok:
                label = "graphql" if name == GRAPHQL else "wiki"
                differences.append(f"{serial}.{label}")
        if spec["stage"] == "timed":
            successful += int(ok)
            times.append(row["end_ns"] - row["start_ns"])
    last = probes[len(rows)]["members"]["app"]
    ledger.require(previous <= last["start_ns"], "missing final process sample")
    previous = last["end_ns"]
    for serial, check in enumerate(checks, 1):
        ledger.fields(check, ("serial", "start_ns", "end_ns", "observed"))
        seen = observation(check, serial, previous)
        previous = check["end_ns"]
        if valid_issue(seen, serial, 200) and seen["identity"] == accepted.get(serial):
            persisted += 1
        else:
            differences.append(f"{serial}.readback")
    ordered = sorted(times)
    ranks = {f"p{q}": ordered[(len(ordered) * q + 99)//100 - 1] for q in (50, 95, 99)}
    return dict(warmup=WARMUP, attempts=len(times), successful=successful, persisted=persisted,
                elapsed_ns=rows[-1]["end_ns"] - rows[WARMUP]["start_ns"], latency_ns=ranks,
                sparse=[k for k, n in budgets.REQUIREMENTS.items() if len(times) < n],
                differences=differences, memory=summary, performance_approved=False)


def issue_requests(proc, port, token, origin):
    actor, project = samples_local.project_fixture(proc, port, token)
    ledger.require(samples.semantic("user", actor, None) and actor.get("is_admin", False) is False,
                   "unexpected owner")
    path = f"/api/v4/projects/{project['id']}/issues"
    initial = rest_client.exchange(origin, token, path)
    ledger.require(initial["status"] == 200 and initial["body"] == [], "nonempty fixture")

    def exchange(spec, *, read=False):
        serial = spec["serial"]
        payload = None if read else dict(title=f"P02-{serial:04d}")
        target = path + f"/{spec['iid']}" if read else path
        if not read:
            ledger.require(ledger.digest(ledger.encode(payload)) == spec["body_sha256"], "wrong issue request")
        start = time.perf_counter_ns()
        reply = rest_client.exchange(origin, token, target, payload)
        end = time.perf_counter_ns()
        media = reply["headers"].get("content-type")
        json = isinstance(media, str) and media.partition(";")[0].strip().lower() == "application/json"
        observed = issue(serial, actor["id"], project["id"], reply["status"], json, reply["body"])
        return dict(serial=serial, start_ns=start, end_ns=end, observed=observed)

    return exchange


def metadata_requests(proc, port, token, origin):
    owner = samples_local.local.api(proc, port, token, "/user")
    ledger.require(samples.semantic("user", owner, None) and owner.get("is_admin", False) is False,
                   "unexpected owner")
    query = "query T03_Query_metadata { metadata { version revision enterprise plan } }"
    payload = graphql_reads.payload(dict(name="T03_Query_metadata", query=query))

    def exchange(spec):
        ledger.require(ledger.digest(payload) == spec["body_sha256"], "wrong metadata request")
        start = time.perf_counter_ns()
        status, media, body = graphql_reads.post(origin, token, payload)
        end = time.perf_counter_ns()
        seen = graphql_reads.observe("metadata", status, media, body, owner["id"])
        observed = dict(status=status, json=seen["json"], errors=len(seen["errors"]),
                        projection=seen["value_sha256"])
        return dict(serial=spec["serial"], start_ns=start, end_ns=end, observed=observed)

    return exchange


def wiki_requests(proc, port, token, origin):
    read = timed_wiki.setup(proc, port, token)

    def exchange(spec):
        start = time.perf_counter_ns()
        observed = read()
        end = time.perf_counter_ns()
        return dict(serial=spec["serial"], start_ns=start, end_ns=end, observed=observed)

    return exchange


def collect(proc, port, token, record, **_):
    name = record["profile"]
    specs = plan(name)
    record["stage"] = "fixture"
    origin = rest_local.Local(f"http://127.0.0.1:{port}", proc)
    setup = {ISSUES: issue_requests, GRAPHQL: metadata_requests, WIKI: wiki_requests}[name]
    request = setup(proc, port, token, origin)
    probe = memory_trace.Probe(proc)
    record.update(rows=[], checks=[], memory=probe.raw)
    for i, spec in enumerate(specs):
        record["stage"] = spec["stage"]
        if i in SLOTS:
            probe()
        row = request(spec)
        record["rows"].append(dict(row, stage=spec["stage"], request=spec["body_sha256"]))
    probe()
    if name == ISSUES:
        record["stage"] = "persistence"
        for spec in specs:
            record["checks"].append(request(spec, read=True))
    record["summary"] = assess(name, record["rows"], record["checks"], probe.raw)


def verify(record, args):
    ledger.fields(record, ("profile", "profile_sha256", "binary_sha256", "source_sha_declared", "postgres",
                           "driver_sha", "driver_dirty", "stage", "no_ci", "rows", "checks", "memory", "summary"))
    ledger.hexadecimal(record["driver_sha"], 40)
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.require(record["profile"] == args.profile
                   and record["profile_sha256"] == workload_profiles.PINS[args.profile]
                   and record["binary_sha256"] == args.binary_sha256
                   and record["source_sha_declared"] == args.source_sha
                   and record["no_ci"] is True and record["driver_dirty"] is False
                   and samples.natural(record["postgres"]) and 170000 <= record["postgres"] < 180000
                   and record["stage"] == "finished", "wrong or incomplete local trial")
    summary = assess(args.profile, record["rows"], record["checks"], record["memory"])
    ledger.require(samples.same(record["summary"], summary), "summary mismatch")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--source-sha", required=True)
    args = parser.parse_args()
    if bool(args.out) != bool(args.binary) or bool(args.verify) != bool(args.sha256):
        parser.error("use --out with --binary, or --verify with --sha256")
    signal.signal(signal.SIGTERM, samples_local.interrupt)
    record = dict(profile=args.profile, profile_sha256=workload_profiles.PINS[args.profile], stage="preflight")
    try:
        if args.out:
            ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT), "keep trial outside checkout")
            with open(args.out, "xb", opener=memory_trace.private_open) as output:
                try:
                    samples_local.isolated(args, record, collect)
                    verify(record, args)
                except (Exception, KeyboardInterrupt):
                    record["blocked_at"] = record["stage"]
                    record["stage"] = "blocked"
                    raise
                finally:
                    data = ledger.encode(record)
                    output.write(data)
        else:
            data = args.verify.read_bytes()
            ledger.require(ledger.digest(data) == args.sha256, "digest mismatch")
        summary = verify(ledger.decode(data), args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException,
            KeyboardInterrupt) as error:
        print("local trial blocked", record.get("blocked_at", "verification"), type(error).__name__, file=sys.stderr)
        return 2
    print(f"GitCrab {args.profile} {summary['successful']}/{COUNT} timed, "
          f"{len(summary['differences'])} differences, sha256={ledger.digest(data)}")
    return int(bool(summary["differences"]))


if __name__ == "__main__":
    raise SystemExit(main())
