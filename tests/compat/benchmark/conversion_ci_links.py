"""D05. Reconcile a fresh forward CI import and retry with round A and the target SQL rows."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import conversion_ci as ci
import conversion_copies as copies
import ledger

RECEIPTS = ("SHA256SUMS", "preflight", "first", "retry", "target")
QUEUES = ("names", "ready", "retry", "retry.raw")


def same(actual, expected):
    ledger.require(ledger.encode(actual) == ledger.encode(expected), "different CI record")


def capture(folder, name, *, required=True):
    with copies.regular(folder, name, required=required) as stream:
        data = stream.read(copies.PIPELINE_LIMIT + 1)
        ledger.require(len(data) <= copies.PIPELINE_LIMIT, "oversized CI receipt")
        return data


def receipts(folder, pin):
    # forward-ci.sh excludes the preflight, import results and target SQL from
    # its own SHA256SUMS. The caller pins these together with that manifest.
    files = {name: capture(folder, name) for name in RECEIPTS}
    listing = "".join(f"{ledger.digest(data)}  {name}\n" for name, data in files.items())
    ledger.require(ledger.digest(listing.encode()) == pin, "wrong forward CI receipts")
    data = files.pop("SHA256SUMS")
    ledger.require(data.endswith(b"\n"), "truncated CI manifest")
    entries = [line.split("  ", 1) for line in data.decode("ascii").splitlines()]
    hashes = ledger.unique((name, sha) for sha, name in entries)
    return hashes, {name: ledger.decode(raw) for name, raw in files.items()}


def staged(folder, name, sha, size=None):
    with copies.regular(folder, name, required=True) as stream:
        length = os.fstat(stream.fileno()).st_size
        ledger.require(length <= 16 * 1024 * 1024 and (size is None or length == size)
                       and hashlib.file_digest(stream, "sha256").hexdigest() == sha, "different staged CI bytes")
        return length


def lock_counts(files, index, pins, rows):
    expiring = [entry for row in rows for job in row["jobs"] for entry in job["artifacts"]
                if entry["type"] == 1 and entry["expires_at"] is not None]
    ledger.require(bool(expiring) == ("ce/artifact-locks.json" in pins), "different CE expiry")
    if not expiring:
        return {}
    raw = capture(files, "artifact-locks.json")
    ledger.require(len(raw) <= 1024 and ledger.digest(raw) == pins["ce/artifact-locks.json"], "wrong lock map")
    index["files/artifact-locks.json"] = ledger.digest(raw)
    locks = ledger.decode(raw)
    ledger.fields(locks, ("revision", "locked", "unlocked"))
    codes = locks["locked"], locks["unlocked"]
    ledger.require(locks["revision"] == ledger.CE and all(type(code) is int for code in codes)
                   and codes[0] != codes[1], "invalid lock map")
    counts = {}
    for entry in expiring:
        value = entry["locked"]
        ledger.require(type(value) is int and value in codes, "unknown retention code")
        key = "locked_artifacts" if value == codes[0] else "unlocked_artifacts"
        counts[key] = counts.get(key, 0) + 1
    return counts


def reconstruct(rows, traces, files, metadata, index, pins):
    """Build the expected stager output from verified CE jobs, never from the target."""
    counts = lock_counts(files, index, pins, rows)
    filenames = {"artifact-locks.json"} if counts else set()
    retained, summaries, target = set(), [], []
    live = 0
    for pipeline in rows:
        number = pipeline["id"]
        partition = ci.positive(pipeline["partition_id"])
        ledger.require(pipeline["tag"] is False and "parent" not in pipeline
                       and pipeline["merge_request_id"] is pipeline["trigger_id"] is None
                       and pipeline["pipeline_schedule_id"] is None, "unexpected CI parent or trigger")
        for job in pipeline["jobs"]:
            jid = job["id"]
            ledger.require(ci.positive(job["user_id"]) == pipeline["user_id"] and job["ref"] == pipeline["ref"]
                           and job["tag"] is False and "unarchived_trace" not in job, "unrelated CI job")
            kinds = {item["type"] for item in job["artifacts"]}
            digest = traces.pop(jid)
            row = dict(pipeline=number, iid=pipeline["iid"], sha=pipeline["sha"], id=jid,
                       name=job["name"], trace=digest)
            extra = dict(pending=3 not in kinds)
            for artifact in job["artifacts"]:
                aid, kind = artifact["id"], artifact["type"]
                sha = artifact["sha256"]
                if kind == 2:
                    name = f"{aid}.gz"
                    retained.add(name)
                    staged(metadata, name, sha, artifact["size"])
                    index["metadata/" + name] = sha
                    extra["metadata"] = dict(id=aid, digest=sha)
                else:
                    name = f"{aid}.bin"
                    filenames.add(name)
                    staged(files, name, sha, artifact["size"])
                    if kind == 1:
                        row["archive"] = sha
            if extra["pending"]:
                name = f"{jid}.log"
                filenames.add(name)
                size = staged(files, name, digest)
                ledger.require(size <= 8 * 1024 * 1024, "oversized live log")
                job["unarchived_trace"] = dict(project_id=pipeline["project_id"], partition_id=partition,
                                               pipeline_id=number, job_id=jid, size=size, sha256=digest)
                live += 1
            summaries.append(row | extra)
            target.append(row)
    ledger.require(not traces and set(os.listdir(files)) == filenames and set(os.listdir(metadata)) == retained,
                   "incomplete CI file mapping")
    total = len(target)
    counts.update(pipelines=len(rows), new_pipelines=len(rows), jobs=total, artifacts=2*len(rows)+total-live,
                  skipped_metadata=len(retained))
    if live:
        counts["unarchived_traces"] = live
    if live < total:
        counts["archived_traces"] = total-live
    return summaries, sorted(target, key=lambda row: row["id"]), counts


def schedule(queues, fence, total, summary, jobs, index):
    # fence.sh pins Redis ZRANGE WITHSCORES bytes. The queue summary alone
    # cannot distinguish two archive jobs referring to the same trace.
    raw = capture(queues, "schedule.raw")
    digest = ledger.digest(raw)
    index["queues/schedule.raw"] = digest
    lines = raw.split(b"\n")[:-1] if raw != b"\n" else []
    ledger.require(raw.endswith(b"\n") and type(total) is int and len(lines) == 2*total
                   and fence.splitlines()[-2:] == [f"schedule {total}".encode(), f"{digest}  -".encode()],
                   "schedule differs from fence")
    normalized = capture(queues, "schedule", required=False)
    index["queues/schedule"] = ledger.digest(normalized)
    stream = normalized.decode().strip()
    decoder = json.JSONDecoder(object_pairs_hook=ledger.unique)
    whitespace = re.compile(r"[ \t\r\n]*")
    start = 0
    pending = []
    seen = set()
    for payload, score in zip(lines[::2], lines[1::2], strict=True):
        job = ledger.decode(payload)
        row, stop = decoder.raw_decode(stream, start)
        start = whitespace.match(stream, stop).end()
        same(row["job"], job)
        due = ledger.decode(score)
        ledger.require(type(due) in (float, int) and type(row["due"]) in (float, int)
                       and due == row["due"] and isinstance(job["jid"], str) and job["jid"]
                       and job["jid"] not in seen, "wrong or repeated scheduled job")
        seen.add(job["jid"])
        if job["class"] == "Ci::ArchiveTraceWorker":
            pending.append(ci.positive(job["args"][0]))
    ledger.require(start == len(stream), "extra scheduled job")
    same(sorted(pending), sorted(job["id"] for job in jobs if job["pending"]))
    same(summary["scheduled"], total)
    same(summary["unarchived"], len(pending))
    same(summary["classes"].get("archive_trace", 0), len(pending))


def compare_imports(reports, rows, counts, target):
    same(reports["preflight"], dict(passed=True, blockers={}, examples=[], counts=counts))
    for stage, action in (("first", "imported"), ("retry", "matched")):
        results = []
        for row in sorted(rows, key=lambda p: p["iid"]):
            jobs = {str(job["id"]): job["id"] for job in row["jobs"]}
            results.append(dict(source_id=row["id"], target_id=row["id"], jobs=jobs, action=action))
        same(reports[stage], dict(pipelines=results, skipped_junit=0, skipped_metadata=counts["skipped_metadata"]))
    same(reports["target"], target)


def verify(checkpoint, forward, ci_pin, e8, source, binary, driver, attempt):
    result = copies.verify(checkpoint, e8, source, binary, driver, attempt)
    raw, dumps, _ = copies.stages.read_e8(source, binary, e8)
    pins = raw["exchange"]["checkpoint"]["sha256"]
    state = raw["rounds"]["A"]["state"]["ce"]
    out = forward.absolute()
    ledger.require(out == out.resolve(strict=True) and ".." not in out.parts and not out.is_relative_to(ledger.ROOT)
                   and not out.is_relative_to(checkpoint.absolute()) and not checkpoint.absolute().is_relative_to(out),
                   "separate private output required")
    with copies.directory(checkpoint) as root, copies.directory("ce", root) as ce:
        with copies.directory("fence", root) as folder:
            fence = copies.read(folder, "queues", small=True, required=True)
            ledger.require(ledger.digest(fence) == pins["fence/queues"], "different CE queue fence")
        api = copies.read(ce, "traces.sha256", small=True, required=True)
        ledger.require(ledger.digest(api) == pins["ce/traces.sha256"], "changed CE traces")
    with (copies.directory(out) as parent, copies.directory("ci", parent) as folder,
          copies.directory("files", folder) as files, copies.directory("metadata", folder) as metadata,
          copies.directory("queues", folder) as queues):
        ledger.require(capture(parent, "source_sha256") == (dumps["ce_to_forge"]+"\n").encode(), "wrong CE dump")
        manifest = ledger.decode(capture(parent, "manifest.json"))
        ledger.require({"origin", "projects", "pipelines", "marker", "work_item", "events"} <= manifest.keys(),
                       "missing round A identity")
        same(manifest, {k: state[k] for k in manifest})
        hashes, reports = receipts(folder, ci_pin)
        data = {k: capture(folder, k) for k in ("pipelines", "manifest", "import.ndjson", "queue.json")}
        index = {k: ledger.digest(v) for k, v in data.items()}
        ledger.require(index["pipelines"] == pins["ce/pipelines"], "different SQL export")
        index.update({"queues/"+name: copies.read(queues, name) for name in QUEUES})
        rows = [ledger.decode(line) for line in data["pipelines"].splitlines()]
        jobs, target, counts = reconstruct(rows, ci.trace_digests(api), files, metadata, index, pins)
        schedule(queues, fence, raw["exchange"]["checkpoint"]["ce"]["schedule"],
                 ledger.decode(data["queue.json"]), jobs, index)
        same(hashes, index)
        live = counts.get("unarchived_traces", 0)
        same(ledger.decode(data["manifest"]), dict(project=state["projects"]["ci"], pipelines=len(rows), jobs=jobs,
                                                  unarchived=live, supplemented=0))
        same([ledger.decode(line) for line in data["import.ndjson"].splitlines()], rows)
        compare_imports(reports, rows, counts, target)
    return dict(result, ci_receipt=ci_pin, ci_job_links=len(target), ci_indexes_retained=counts["skipped_metadata"])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("source", "binary", "driver", "attempt", "ci-sha256"):
        cli.add_argument("--"+name, required=True)
    cli.add_argument("--e8", nargs=2, metavar=("FILE", "SHA256"), required=True)
    cli.add_argument("--checkpoint", type=Path, required=True)
    cli.add_argument("--forward", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        result = verify(args.checkpoint, args.forward, args.ci_sha256, copies.stages.read(args.e8),
                        args.source, args.binary, args.driver, args.attempt)
    except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, RuntimeError, OverflowError):
        print(json.dumps(dict(invalid=True, release=False, behavioral_passes=0)))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
