"""R00. Compare a focused contribution with the same journey including extra observers."""
import argparse
import os
from pathlib import Path
import signal
import sys

import contributor as c
import contributor_local as lab
import contributor_publish as publish
import journey_graphql_local as gql
import ledger

PINS = ("source_sha_declared", "binary_sha256", "driver_sha", "postgres", "ce_sha",
        "client", "lfs_client", "review_sources")
COMMON = ("target_iid", "mr_iid", "attachment_sha256", "verified", "no_ci", "steps", "git")


def validate_shared(left, right):
    """The merge time and generated local IDs are not portable across fresh databases."""
    for side in (left, right):
        ledger.require(side["driver_dirty"] is False and side["with_lfs"] is True
                       and side["stage"] == "finished" and side["outcome"] == "local_match"
                       and side["paired"] is False and side["component_votes"] == 0
                       and side["behavioral_passes"] == 0, "ineligible local evidence")
        for name in ("base", "topic", "merged"):
            ledger.hexadecimal(side["commits"][name], 40)
        ledger.hexadecimal(side["attachment_sha256"])
        ledger.hexadecimal(side["graph_sha256"])
        ledger.require(bool(side["steps"]) and bool(side["git"]), "missing observations")
    for key in PINS:
        ledger.require(ledger.encode(left[key]) == ledger.encode(right[key]), "input drift")
    for name in ("base", "topic"):
        ledger.require(left["commits"][name] == right["commits"][name], "fixture revision drift")
    for key in COMMON:
        c.check(ledger.encode(left[key]) == ledger.encode(right[key]), "R00", "changed_" + key)
    c.check(right["publication"]["merge_sha"] == right["commits"]["merged"], "W09", "release_revision")
    c.check(right["publication"]["sha256"] == right["attachment_sha256"], "W08", "artifact_identity")


def compose(*observers):
    def visit(*args):
        for observe in observers:
            observe(*args)
    return visit


def checked_control(rows):
    """Only the requested fault at the requested checkpoint counts as detected."""
    gql.q.complete([row["selector"] for row in rows])
    found = [(row["selector"], row["differences"]) for row in rows if row["differences"]]
    return all(row["status"] == 200 for row in rows) and found == [
        ("reloaded.developer.R00Project", ["W04.issue"])
    ]


def experiment(args, report):
    baseline, extended = (c.start("none") for _ in range(2))
    report.update(focused=baseline, composed=extended, stage="focused")
    lab.run(args, baseline)
    report["stage"] = "composed"
    extended["publication_sources"] = publish.anchors(args.ce_source)
    queries, docs = gql.q.documents(args.scope, args.ce_source)
    docs.update(fault=args.fault, steps=[], component_votes=0)
    extended["graphql"] = docs
    lab.run(args, extended, observer=compose(publish.Observer("none"), gql.observer(queries, docs)))
    report["stage"] = "compare"
    # Equal, truncated observations are still insufficient on either side.
    for trace in (baseline, extended):
        c.finish(dict(trace))
    publish.complete(extended["publication"])
    validate_shared(baseline, extended)
    gql.finish(extended)
    if args.fault == "wrong-issue":
        report["control_matched"] = checked_control(docs["steps"])
        ledger.require(report["control_matched"], "requested fault was not isolated")
    if extended["outcome"] == "difference":
        raise c.Handoff(extended["failure"]["owner"], extended["failure"]["step"])
    extended["remaining"].remove("release")
    extended["remaining"].remove("packages")
    extended["remaining"].extend(["other_package_formats", "release_policy", "restored_publication"])
    report.update(stage="finished", outcome="local_match")


def execute(args):
    report = dict(mode="focused_vs_composed", paired=False, behavioral_passes=0,
                  component_votes=0, blocked_legs=list(ledger.LEGS), fault=args.fault,
                  stage="start", outcome="blocked")
    try:
        experiment(args, report)
    except c.Handoff as exc:
        report.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
    except lab.t05.Difference as exc:
        report.update(outcome="difference", failure=dict(owner="W03", step=str(exc)))
    except (Exception, KeyboardInterrupt) as exc:
        report["lab_error"] = type(exc).__name__
    if args.fault == "wrong-issue" and not report.get("control_matched"):
        report.update(outcome="blocked", control_matched=False)
    for key in ("focused", "composed"):
        side = report.get(key, {})
        for trace in (side, side.get("publication")):
            if trace:
                trace["requested_routes"] = sorted({row["route"] for row in trace["steps"]})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "ce-source", "binary", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--"+name, required=True)
    parser.add_argument("--fault", choices=("none", "wrong-issue"), default="none")
    args = parser.parse_args()
    args.lfs = True
    if (args.out.exists() or args.out.is_symlink() or
            any(args.out.resolve().is_relative_to(root.resolve()) for root in
                (ledger.ROOT, args.ce_source, args.scope)) or
            any(k in os.environ for k in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside the source and input trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lab.interrupt)
    with args.out.open("xb") as file:
        report = execute(args)
        file.write(ledger.encode(report))
    print("R00 comparison", report["stage"], report["outcome"])
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
