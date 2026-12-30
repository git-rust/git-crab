"""Propose three F01 cases from two independently pinned local webhook exercises."""
import argparse
import os
from pathlib import Path
import re
import subprocess

import coverage_audit
import ledger
import qa_review
import rspec_webhooks as hooks
import ruby_sources
import ui_bindings

STEPS = {
    "tag_push": (("tag", "write"), ("tag_delivery", "effect")),
    "release": (("release", "write"), ("release_delivery", "effect")),
    "deployment": (("environment", "write"), ("start", "write"), ("running_delivery", "effect"),
                   ("succeed", "write"), ("success_delivery", "effect")),
}
FIELDS = {"tag_push": (), "release": ("created_at", "released_at", "commit.timestamp"),
          "deployment": ("status_changed_at",)}


def validate(runs, pins):
    ledger.require(len(runs) == 2, "two independent runs required")
    seen = set()
    outcomes = []
    for run in runs:
        observations, deltas = {}, {}
        for kind, fields in FIELDS.items():
            row = run["initial"][kind]
            digest = row["journal"]
            ledger.hexadecimal(digest)
            ledger.require(digest not in seen, "journal reused across projects or runs")
            seen.add(digest)
            gaps = [name for name in fields if name in row["differences"]]
            if gaps:
                deltas[kind] = gaps
            observations[kind] = dict(deliveries=2 if kind == "deployment" else 1, journal=digest, differences=gaps)
        expected = dict(pins, initial=observations, restart=observations,
                        outcome="difference" if deltas else "local_match")
        ledger.require(ledger.encode(run) == ledger.encode(expected), "inconsistent webhook report")
        outcomes.append(deltas)
    ledger.require(outcomes[0] == outcomes[1], "unstable callback results")
    return outcomes[0]


def propose(qa, anchors):
    patches, cases = [], []
    for kind, actions in STEPS.items():
        row = qa[anchors[kind]["id"]]
        qa_review.unbound(row)
        steps = (("register", "write"), ("push", "write"), *actions,
                 ("journal", "readback"), ("restart", "readback"))
        case = dict(case_id="qa.hooks."+kind, driver="qa", domain="W10", role="owner",
                    data_state="private-project", client="translated.git.http", config="qa-hooks-v1",
                    legs=list(ledger.LEGS), steps=[dict(id=name, kind=action) for name, action in steps])
        cases.append(case)
        patches.append(ui_bindings.proposal(row, scenario_ids=[case["case_id"]], fixture=case["config"],
                                            roles=[case["role"]], data_states=[case["data_state"]],
                                            clients=[case["client"]]))
    return patches, cases


def run(args):
    runs = [coverage_audit.pinned(path.parent, path.name, receipt)
            for path, receipt in zip(args.capture, args.receipt, strict=True)]
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    postgres = runs[0]["postgres"]
    ledger.require(re.fullmatch(r"17\.[0-9]+", postgres), "expected PostgreSQL 17")
    lock, prior, reviews, _, rows = ruby_sources.draft(args, ("qa",))
    anchors = hooks.anchors(args.ce_source, rows["qa"])
    pins = dict(stage="done", mode="translated_webhooks", cases=anchors, postgres=postgres,
                driver_sha256=ledger.digest(Path(hooks.__file__).read_bytes()),
                receiver_sha256=ledger.digest(Path(hooks.effects_receiver.__file__).read_bytes()),
                ce_sha=ledger.CE, source_blob=hooks.BLOB, source_sha=args.source_sha,
                binary_sha256=args.binary_sha256, scope_gitcrab_sha=lock["gitcrab_sha"],
                scope_approved=False, plan_sha256=lock["plan_sha256"], scope_receipt=args.scope_receipt,
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS), unchanged=True)
    differences = validate(runs, pins)
    patches, cases = propose(rows["qa"], anchors)
    profile = ledger.decode(prior) + cases
    for _ in ledger.plan_steps(profile):
        pass
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": ledger.encode(profile)}
    links = [dict(anchors[kind], kind=kind, case_id=case["case_id"], ce_blob=hooks.BLOB,
                  differences=differences.get(kind, []),
                  journals=[row["initial"][kind]["journal"] for row in runs])
             for kind, case in zip(STEPS, cases, strict=True)]
    files["bindings.jsonl"] = b"".join(map(ledger.encode, links))
    summary = dict(provenance=pins, receipts=args.receipt, prior_reviews=ledger.digest(reviews),
                   prior_profile=args.profile_receipt, differences=differences, new_cases=len(cases),
                   cases=len(profile), new_steps=len(list(ledger.plan_steps(cases))), approved=False,
                   behavioral_passes=0, component_votes=0, paired=False, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(raw) for name, raw in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "e8", "reviews", "profile", "out"):
        cli.add_argument("--"+name, type=Path, required=True)
    for name in ("scope-receipt", "profile-receipt", "source-sha", "binary-sha256"):
        cli.add_argument("--"+name, required=True)
    cli.add_argument("--capture", nargs=2, type=Path, required=True)
    cli.add_argument("--receipt", nargs=2, required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        cli.error("inconsistent webhook evidence, pins or prior draft")
    print(ledger.encode({k: summary[k] for k in ("new_cases", "new_steps", "differences", "behavioral_passes")})
          .decode().strip())


if __name__ == "__main__":
    os.umask(0o077)
    main()
