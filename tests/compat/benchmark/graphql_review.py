"""Reproduce a private F01 mapping supplement from a completed T03 read diagnostic."""

import argparse
from collections import defaultdict
import os
from pathlib import Path
import subprocess

import graphql_reads as reads
import inventory
import ledger

ROOTS, OPS = "graphql_roots", "graphql_operations"
FIXTURE = "t03-fresh-owner-v1"


def eligible(rows, key):
    row = rows.get(key)
    ledger.require(row is not None and inventory.key(row) == key and row["suite"] == "T03"
                   and row["disposition"] == "required" and row["exclusion"] is None
                   and row["required_legs"] == list(ledger.LEGS) and row["fixture"] is None
                   and all(row[k] == [] for k in ("roles", "clients", "data_states", "scenario_ids")),
                   "missing, ineligible or already mapped GraphQL key")
    return row


def propose(report, rows, reserved):
    # reads.run has already replayed the receipt, original CE selections and all response classifications.
    ledger.require(report["paired"] is False and report["behavioral_passes"] == 0
                   and report["blocked_legs"] == list(ledger.LEGS), "invalid diagnostic scope")
    names = reads.OPERATIONS | {"T03_Query_" + field: field for field in reads.EXTRA}
    selectors = [(name, role) for name in names for role in reads.ROLES]
    ledger.require([(r["name"], r["role"]) for r in report["rows"]] == selectors, "wrong actor schedule")
    mismatches = {(d["name"], d["role"]): d["reason"] for d in report["differences"]}
    bindings, profile, attempts, roots = defaultdict(list), [], [], set()
    for entry in report["rows"]:
        name, role = entry["name"], entry["role"]
        operation = name if name in reads.OPERATIONS else None
        root = (ROOTS, "Query." + names[name])
        ledger.require(entry["operation_id"] == operation and entry["root"] == root[1], "wrong operation")
        roots.add(root)
        target = (OPS, operation) if operation else root
        owner = eligible(rows, target)["domain"]
        case = f"t03.{name}.{role}"
        ledger.require(case not in reserved, "case already in use")
        # A document and its field share a request. Cross-domain references require separate review.
        if operation:
            bindings[target].append(case)
        same_owner = eligible(rows, root)["domain"] == owner
        if same_owner:
            bindings[root].append(case)
        profile.append(dict(case_id=case, role=role, client=entry["client"], data_state=entry["data_state"],
                            config=FIXTURE, domain=owner, driver="contract", legs=list(ledger.LEGS),
                            steps=[dict(id="read", kind="read")]))
        attempts.append(dict(case_id=case, root=entry["root"], root_linked=same_owner, operation_id=operation,
                             request_sha256=entry["request_sha256"], document_sha256=entry["document_sha256"],
                             difference=mismatches.get((name, role))))
    list(ledger.plan_steps(profile))
    updates = []
    for key, cases in sorted(bindings.items()):
        patch = dict(scenario_ids=cases, roles=list(reads.ROLES), clients=["local.graphql"],
                     data_states=["fresh_owner"], fixture=FIXTURE)
        inventory.review(rows[key], patch, {})
        updates.append(dict(kind=key[0], id=key[1], **patch))
    detail = dict(attempts=attempts, unmapped_roots=sorted(name for _, name in roots - bindings.keys()),
                  approved=False, paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                  source_sha=report["source_sha"], binary_sha256=report["binary_sha256"],
                  plan_sha256=report["plan_sha256"], scope_receipt=report["scope_receipt"],
                  inventory_receipt=report["inventory_receipt"], outcomes=report["outcomes"],
                  failed_requests=report["counts"]["failed_requests"])
    return profile, updates, detail


def render(report, rows, reserved, receipt):
    profile, updates, summary = propose(report, rows, reserved)
    files = {"profile.json": ledger.encode(profile), "reviews.jsonl": b"".join(map(ledger.encode, updates))}
    summary.update(reads_receipt=receipt, cases=len(profile), bindings=len(updates),
                   files={name: ledger.digest(data) for name, data in files.items()})
    return files | {"summary.json": ledger.encode(summary)}


def publish(out, files, mode):
    if mode == "write":
        out.mkdir(mode=0o700)
        for name, data in files.items():
            with (out / name).open("xb") as stream:
                stream.write(data)
    ledger.require(not out.is_symlink() and {p.name for p in out.iterdir()} == set(files)
                   and all(ledger.read_file(out, name) == data for name, data in files.items()),
                   "changed review supplement")


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid review output")
    replay = argparse.Namespace(**(vars(args) | dict(mode="replay", out=args.reads, pair=None, binary=None)))
    report = reads.run(replay)
    scope = ledger.decode(ledger.read_file(args.scope, "scope.lock.json"))
    ledger.require(scope["approved"] is False and scope["plan_sha256"] == report["plan_sha256"]
                   and ledger.digest(ledger.encode(scope)) == report["scope_receipt"],
                   "wrong or approved scope")
    rows, reserved = {}, set()
    for row in inventory.previous(args.scope):
        if row["kind"] in (ROOTS, OPS):
            ledger.require(inventory.key(row) not in rows, "duplicate inventory row")
            rows[inventory.key(row)] = row
        reserved.update(row["scenario_ids"])
    files = render(report, rows, reserved, args.receipt)
    publish(args.out, files, args.mode)
    return ledger.decode(files["summary.json"])


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "ce-source", "graphql-module", "inventory", "reads", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "inventory-receipt", "binary-sha256", "source-sha", "receipt"):
        cli.add_argument("--" + name, required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.SubprocessError):
        cli.error("blocked GraphQL review, check pins, source and private receipts")
    print(ledger.encode({key: summary[key] for key in ("cases", "bindings", "failed_requests",
                                                        "behavioral_passes", "unmapped_roots")}).decode().strip())
    return int(summary["failed_requests"] > 0)


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
