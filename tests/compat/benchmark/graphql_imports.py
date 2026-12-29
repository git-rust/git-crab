"""Reproduce F01 source links for CE frontend operations importing server fragments."""

import argparse
from collections import Counter, defaultdict
import os
from pathlib import Path
import re
import subprocess

import ce_sources
import graphql_inventory
import inventory
import ledger
import ui_bindings

OPS = "graphql_operations"
FRONTEND = "ce_frontend"
SKIPS = {"unsupported_directive", "invalid_document", "unresolved_import", "projection_changed",
         "not_sole_operation", "not_fragment", "standalone"}


def queue(sources, targets, operations, reviewed):
    ledger.require(targets.keys() == operations.keys(), "operation inventory changed")
    by_file = defaultdict(list)
    for name, entry in operations.items():
        path = entry["source"]
        row = targets[name]
        ledger.require(path in sources and inventory.key(row) == (OPS, name) and row["suite"] == "T03"
                       and row["disposition"] == "required" and row["exclusion"] is None
                       and row["required_legs"] == entry["required_legs"] == list(ledger.LEGS)
                       and row["ce_blob"] == entry["blob"] == sources[path]["ce_blob"]
                       and row["ce_source"] == f'{path}#L{entry["line"]}' and row["domain"] == entry["domain"]
                       and row["document_mentions_client"] is entry["document_mentions_client"]
                       and row["scenario_ids"] == entry["scenario_ids"], "changed operation anchor")
        by_file[path].append(name)
    selected, skipped = {}, Counter()
    for path, row in sorted(sources.items()):
        frontend = path.startswith("app/assets/javascripts/")
        ledger.require(inventory.key(row) == (FRONTEND if frontend else "ce_graphql", path)
                       and row["ce_source"] == path + "#L1" and row["suite"] == ("T04" if frontend else "T03"),
                       "changed source anchor")
        if not frontend:
            continue
        if row["disposition"] != "needs_review" or inventory.key(row) in reviewed:
            skipped["previous_review"] += 1
        elif row["exclusion"] is not None or row["scenario_ids"] or row["routing_hint"] == "unclassified":
            skipped["unavailable"] += 1
        elif len(by_file[path]) != 1:
            skipped["no_unique_operation"] += 1
        else:
            name = by_file[path][0]
            entry = operations[name]
            if entry["domain"] != row["domain"]:
                skipped["different_owner"] += 1
            elif entry["document_mentions_client"] is not False:
                skipped["local_marker"] += 1
            else:
                selected[name] = entry
    return selected, skipped


def propose(sources, selected, proofs):
    ledger.require(selected.keys() == proofs.keys(), "incomplete parser result")
    patches, anchors = [], []
    for name, entry in sorted(selected.items()):
        result = proofs[name]
        if result["status"] in SKIPS:
            ledger.fields(result, ("status",))
            continue
        ledger.fields(result, ("status", "name", "source", "line", "kind", "projected_sha256", "fragments"))
        path = entry["source"]
        ledger.require(result["status"] == "verified" and result["kind"] in ("query", "mutation", "subscription")
                       and result["name"] == name and result["source"] == path and type(result["line"]) is int
                       and result["line"] == entry["line"] and isinstance(result["fragments"], list)
                       and result["fragments"], "invalid operation proof")
        ledger.hexadecimal(result["projected_sha256"])
        fragments, seen = [], set()
        for fragment in result["fragments"]:
            ledger.fields(fragment, ("source", "name", "line"))
            source, symbol, line = fragment["source"], fragment["name"], fragment["line"]
            ledger.require(source != path and source in sources and type(line) is int and line > 0
                           and re.fullmatch(r"[_a-zA-Z][_a-zA-Z0-9]*", symbol) and symbol not in seen,
                           "missing or ambiguous fragment")
            seen.add(symbol)
            fragments.append(dict(name=symbol, ce_source=f"{source}#L{line}", ce_blob=sources[source]["ce_blob"]))
        update = dict(disposition="linked", target=[OPS, name])
        inventory.review(sources[path], update, {})
        patches.append(dict(kind=FRONTEND, id=path, **update))
        anchors.append(dict(patches[-1], source_only=True, domain=entry["domain"], ce_blob=entry["blob"],
                            ce_source=f'{path}#L{entry["line"]}', fragments=fragments,
                            operation=result["kind"], projected_sha256=result["projected_sha256"]))
    return patches, anchors


def collect(directory, repo, files, profile):
    tree = ce_sources.tree(repo)
    sources, targets = {}, {}

    def records():
        for row in inventory.previous(directory):
            kind, key = inventory.key(row)
            if kind in (FRONTEND, "ce_graphql") and key in files:
                ledger.require(key not in sources and row["ce_blob"] == tree[key], "changed CE blob")
                sources[key] = row
            elif kind == OPS:
                ledger.require(key not in targets, "duplicate operation")
                targets[key] = row
            yield row

    ui_bindings.previous(records(), profile)
    ledger.require(sources.keys() == files.keys(), "missing GraphQL files")
    return sources, targets


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source, args.graphql_module)),
                   "invalid output")
    raw = ledger.read_file(args.scope, "scope.lock.json")
    ledger.require(ledger.digest(raw) == args.scope_receipt and not args.scope.is_symlink()
                   and not (args.scope / "inventory.jsonl").is_symlink(), "wrong scope receipt")
    reviews = ledger.read_file(args.reviews.parent, args.reviews.name)
    prior = ledger.read_file(args.profile.parent, args.profile.name)
    lock = ledger.decode(raw)
    ledger.require(lock["approved"] is False and ledger.encode(lock["behavioral_passes"]) == ledger.encode(0)
                   and ledger.digest(prior) == args.profile_receipt
                   and ledger.digest(reviews) == lock["inputs"]["reviews.jsonl"], "wrong prior review")
    for name in ("inventory.py", "ce_sources.py", "owners.py"):
        path = "tests/compat/benchmark/" + name
        ledger.require(ledger.digest(ledger.read_file(ledger.ROOT, path)) == lock["inputs"][path],
                       "different scope compiler")

    scope, _, payload = graphql_inventory.read_plan(args.scope, args.ce_source)
    ledger.require(raw == ledger.encode(scope), "scope changed during replay")
    profile = ledger.decode(prior)
    sources, targets = collect(args.scope, args.ce_source, payload["files"], profile)
    reviewed = {inventory.key(ledger.decode(line)) for line in reviews.splitlines()}
    selected, skipped = queue(sources, targets, payload["operations"], reviewed)
    payload["operations"] = selected
    result = subprocess.run(["node", Path(__file__).with_suffix(".cjs"), args.graphql_module.resolve()],
                            input=ledger.encode(payload), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=240, check=True)
    parsed = ledger.decode(result.stdout)
    patches, anchors = propose(sources, selected, parsed)
    skipped.update(v["status"] for v in parsed.values() if v["status"] != "verified")
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": prior,
             "source-links.jsonl": b"".join(map(ledger.encode, anchors))}
    summary = dict(ce_sha=ledger.CE, schema_sha256=graphql_inventory.CE_SOURCE, graphql="16.11.0",
                   scope_receipt=args.scope_receipt, plan_sha256=lock["plan_sha256"],
                   prior_reviews=ledger.digest(reviews), prior_profile=args.profile_receipt, cases=len(profile),
                   new_links=len(patches), skipped=skipped, operations=Counter(a["operation"] for a in anchors),
                   imported_files=len({f["ce_source"].split("#")[0] for a in anchors for f in a["fragments"]}),
                   requests_executed=0, approved=False, behavioral_passes=0, component_votes=0,
                   blocked_legs=list(ledger.LEGS), files={name: ledger.digest(data) for name, data in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "reviews", "profile", "graphql-module", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--scope-receipt", required=True)
    cli.add_argument("--profile-receipt", required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.SubprocessError):
        cli.error("blocked GraphQL source review, check pins, profile, source objects and parser")
    keys = ("new_links", "operations", "imported_files", "skipped", "cases", "behavioral_passes", "component_votes")
    print(ledger.encode({key: summary[key] for key in keys}).decode().strip())


if __name__ == "__main__":
    os.umask(0o077)
    main()
