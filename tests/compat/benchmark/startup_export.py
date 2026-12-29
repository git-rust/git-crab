"""Publish only the replayed D02/D03 empty-schema startup intervals."""
import argparse
import subprocess

import ledger
import publication
import schema_receiver
import snapshot


def interval(record):
    elapsed, read = record["startup_ns"], record["first_read_ns"]
    ledger.require(type(elapsed) is int and 0 < elapsed < 2**63, "invalid monotonic interval")
    if record["state"] == "ready_empty_list":
        ledger.require("exit" not in record and "failure" not in record
                       and type(read) is int and 0 < read <= elapsed, "inconsistent read interval")
    else:
        ledger.require(record["state"] == "exited" and read is None, "unexpected read")
    return dict(target=record["target"], state=record["state"], startup_ns=elapsed, empty_list_read_ns=read)


def rebuild(args):
    inputs = (args.startup_ce_source, args.startup_d02, args.startup_d03, args.startup_receipt)
    if all(value is None for value in inputs):
        return None
    ledger.require(all(inputs), "incomplete startup evidence")
    pins = argparse.Namespace(ce_source=args.startup_ce_source, d02=args.startup_d02, d03=args.startup_d03,
                              receipt=args.startup_receipt, candidate=args.source, binary_sha256=args.binary)
    try:
        checked = schema_receiver.check(pins)
    except (snapshot.CheckpointError, subprocess.SubprocessError) as error:
        raise ValueError("unavailable pinned sources") from error
    # The verifier omits timings. Bind the second read to the same five-file receipt.
    raw = schema_receiver.evidence(pins.d02, pins.d03, pins.receipt)
    report = ledger.decode(raw["direct_b.json"])
    attempts = [interval(item) for item in (report["control"], *report["attempts"])]
    fields = ("receipt", "outcome", "sqlx_rows", "project_id_guard_refusal", "phase_b", "behavioral_passes")
    return dict({key: checked[key] for key in fields}, profile=report["profile"], driver=report["metadata"]["driver"],
                attempts=attempts, blocked=len(report["blocked"]), ready=checked["exit"] == 0)


def table(summary):
    headers = ("target", "state", "startup_ns", "empty_list_read_ns", "first_write_ns", "downtime_ns")
    rows = [[item["target"], item["state"], item["startup_ns"], item["empty_list_read_ns"] or "unverified",
             "unverified", "unverified"] for item in summary["attempts"]]
    return publication.table(headers, rows)


def markdown(summary):
    return ["", "## Empty-schema startup", "",
            f"D02/D03 outcome — {summary['outcome']}. Verified SQLx rows — {summary['sqlx_rows']}.",
            "See the [native control and both CE schema copies](startup.csv).",
            "The measured reads returned an empty project list. A refusal has only an elapsed startup interval.",
            f"All {summary['blocked']} populated checks remain blocked. No direct read, write or downtime is verified."]
