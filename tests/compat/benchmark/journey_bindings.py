"""Propose F01 selectors for two CE documents from a verified local R00 journey."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import contributor as c
import coverage_audit
import graphql_review
import inventory
import journey_graphql as q
import ledger
import ui_bindings

CLIENT = "local.graphql"
STATE = "merged_then_revoked"
FIXTURE = "r00-private-merge-v1"
OPERATIONS = {"currentUser": ["Query.currentUser"], "mergeRequestId": ["Query.project"]}


def identity(record, args):
    for value in (args.source_sha, args.driver_sha):
        ledger.hexadecimal(value, 40)
    ledger.hexadecimal(args.binary_sha256)
    pins = dict(driver_sha=args.driver_sha, source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                mode="composed_graphql", stage="finished", outcome="local_match", with_lfs=False, fault="none",
                driver_dirty=False, ce_sha=ledger.CE, mr_iid=1, target_iid=2, paired=False,
                component_votes=0, behavioral_passes=0, blocked_legs=list(ledger.LEGS))
    ledger.require(ledger.encode({k: record[k] for k in pins}) == ledger.encode(pins), "wrong R00 capture")


def case_id(name, actor):
    return f"r00.graphql.{name}.{actor}"


def replay(docs, meta, graph):
    # Recreate all payloads, including the join which has no CE operation ID.
    fixture = SimpleNamespace(issue={"iid": 2}, mr={"iid": 1})
    expected, links = [], []
    for selector in q.selectors():
        stage, actor, name = selector.split(".")
        variables = q.variables(name, fixture, stage, actor, "none")
        payload = ledger.encode(dict(operationName=name, query=docs[name], variables=variables))
        digest = ledger.digest(payload)
        expected.append(dict(selector=selector, role=actor, operation=name, status=200, differences=[],
                             supplemental=name not in OPERATIONS, request_sha256=digest,
                             roots=OPERATIONS.get(name, ["Query.currentUser", "Query.project"])))
        if name in OPERATIONS:
            links.append(dict(case_id=case_id(name, actor), step=stage, selector=selector, request_sha256=digest))
    rebuilt = dict(meta, fault="none", steps=expected, observed=len(expected), different=[], component_votes=0)
    ledger.require(ledger.encode(rebuilt) == ledger.encode(graph), "changed document, request or outcome")
    return links


def bind(rows, operations):
    cases, patches = [], []
    for name in OPERATIONS:
        source = operations[name]
        key = (graphql_review.OPS, name)
        row = graphql_review.eligible({key: rows[name]}, key)
        ledger.require(row["domain"] == source["domain"] and row["ce_blob"] == source["blob"]
                       and row["ce_source"] == f"{source['source']}#L{source['line']}"
                       and source["document_mentions_client"] is False, "wrong CE document")
        actors = [c.OWNER, c.DEV]
        ids = [case_id(name, actor) for actor in actors]
        patch = dict(roles=actors, clients=[CLIENT], scenario_ids=ids, data_states=[STATE], fixture=FIXTURE)
        inventory.review(row, patch, {})
        patches.append(dict(kind=key[0], id=name, **patch))
        for actor, case in zip(actors, ids, strict=True):
            cases.append(dict(case_id=case, domain=row["domain"], role=actor, data_state=STATE, config=FIXTURE,
                              client=CLIENT, driver="contract", legs=list(ledger.LEGS),
                              steps=[dict(id=label, kind="read") for label in q.LABELS]))
    return cases, patches


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "private output")
    lock = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    ledger.require(lock["approved"] is False and ledger.encode(lock["behavioral_passes"]) == ledger.encode(0)
                   and not (args.scope / "inventory.jsonl").is_symlink(), "unexpected source inventory")
    for name in ("inventory.py", "ce_sources.py", "owners.py"):
        path = "tests/compat/benchmark/" + name
        ledger.require(ledger.digest(ledger.read_file(ledger.ROOT, path)) == lock["inputs"][path],
                       "different scope compiler")
    prior = coverage_audit.pinned(args.profile.parent, args.profile.name, args.profile_receipt)
    reviews = ledger.read_file(args.reviews.parent, args.reviews.name)
    ledger.require(ledger.digest(reviews) == lock["inputs"]["reviews.jsonl"], "wrong prior reviews")
    journey = coverage_audit.pinned(args.journey.parent, args.journey.name, args.receipt)
    identity(journey, args)
    c.finish(journey.copy())
    docs, meta = q.documents(args.scope, args.ce_source)
    ledger.require(meta["plan_sha256"] == lock["plan_sha256"], "different source plan")
    links = replay(docs, meta, journey["graphql"])
    rows = {}

    def records():
        for row in inventory.previous(args.scope):
            key = row["id"]
            if row["kind"] == graphql_review.OPS and key in OPERATIONS:
                ledger.require(key not in rows, "duplicate CE operation")
                rows[key] = row
            yield row

    ui_bindings.previous(records(), prior)
    cases, patches = bind(rows, meta["operations"])
    profile = prior + cases
    list(ledger.plan_steps(profile))
    files = {"profile.json": ledger.encode(profile), "reviews.jsonl": ui_bindings.append(reviews, patches),
             "selectors.jsonl": b"".join(map(ledger.encode, links))}
    summary = dict(source_sha=args.source_sha, driver_sha=args.driver_sha, binary_sha256=args.binary_sha256,
                   scope_receipt=args.scope_receipt, profile_receipt=args.profile_receipt, capture=args.receipt,
                   ce_sha=ledger.CE, operations=list(OPERATIONS), cases=len(profile), new_cases=len(cases),
                   linked_steps=len(links), paired=False, approved=False, behavioral_passes=0,
                   component_votes=0, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(data) for name, data in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for key in ("scope", "ce-source", "journey", "reviews", "profile", "out"):
        cli.add_argument("--" + key, type=Path, required=True)
    for key in ("source-sha", "driver-sha", "binary-sha256", "receipt", "scope-receipt", "profile-receipt"):
        cli.add_argument("--" + key, required=True)
    args = cli.parse_args()
    try:
        summary = run(args)
        print(ledger.encode(summary).decode().strip())
    except (c.Handoff, KeyError, OSError, TypeError, ValueError, AttributeError, IndexError, subprocess.SubprocessError):
        print("Invalid R00 evidence, source plan or review package", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
