"""Check which T03 root selections survive projection, variable coercion and directives offline."""
import argparse
from collections import Counter
import os
from pathlib import Path
import subprocess

import coverage_audit
import graphql_inventory as gi
import graphql_plan as plan
import ledger

CHECKER = Path(__file__).with_suffix(".cjs")
CONTROLS = {"missing", "null", "enum", "scalar", "unknown_field"}


def documents(report, queue):
    docs, blocked = {}, {}

    def add(name, row, roots, kind, query, variables, digest):
        ledger.require(name not in docs and ledger.digest(query.encode()) == digest, "changed document")
        docs[name] = dict(route=kind, query=query, declared=variables, roots=roots,
                          source=f'{row["source"]}#L{row["line"]}', blob=row["blob"], document_sha256=digest)

    for name, row in report["operations"].items():
        route = queue["operations"][name]["route"]
        if route not in ("server", "apollo_network"):
            blocked[name] = route
            continue
        ledger.require(row["source_validation"] == "valid" and row["roots"], "invalid server projection")
        add(name, row, row["roots"], route, row["projected"], row["variables"], row["projected_sha256"])
    for key, probe in queue["documents"].items():
        row = report["roots"][key]
        ledger.require(probe == plan.probe(key, row["ce"]), "changed generated probe")
        add(probe["name"], row, [key], "generated", probe["query"], probe["variables"], probe["document_sha256"])
    return docs, blocked


def inspect(args, docs):
    raw = subprocess.check_output([*gi.ce.git(args.ce_source), "cat-file", "blob", ledger.CE + ":" + gi.ce.SCHEMA])
    payload = dict(schema=gi.reference(raw), documents={name: dict(query=d["query"]) for name, d in docs.items()})
    return ledger.decode(subprocess.check_output(["node", CHECKER, args.graphql_module],
                                                input=ledger.encode(payload), timeout=180))


def reconcile(doc, proof, inputs):
    ledger.fields(proof, ("variables", "initial", "enable", "switches", "rejected", "opaque"))
    variables = proof["variables"]
    wire = ledger.unique((v["name"], v) for v in variables)
    declared = ledger.unique((v["name"], v) for v in doc["declared"])
    removed = sorted(declared.keys() - wire.keys())
    ledger.require((not removed or doc["route"] == "apollo_network")
                   and variables == [v for k, v in declared.items() if k in wire], "changed variable declaration")
    switches = proof["switches"]
    ledger.require(switches == sorted(set(switches))
                   and all(wire[k]["type"] in ("Boolean", "Boolean!") for k in switches),
                   "unbound root condition")
    enable = proof["enable"]
    ledger.require(isinstance(enable, dict) and set(enable) <= set(doc["roots"])
                   and proof["initial"] == sorted(k for k, values in enable.items() if not values),
                   "incorrect root selection")
    for patch in enable.values():
        ledger.require(isinstance(patch, dict) and set(patch) <= set(switches)
                       and all(type(value) is bool for value in patch.values()), "invalid switch values")
    ledger.require(proof["opaque"] == sorted(set(proof["opaque"])) and set(proof["rejected"]) <= CONTROLS
                   and all(type(n) is int and n > 0 for n in proof["rejected"].values()), "invalid coercion totals")
    unreachable = sorted(set(doc["roots"]) - enable.keys())
    return dict({k: v for k, v in doc.items() if k not in ("query", "declared")}, **proof,
                removed=removed, unreachable=unreachable, required_inputs=plan.requirements(variables, inputs))


def summarize(report, queue, docs, blocked, proofs):
    ledger.require(proofs.keys() == docs.keys(), "incomplete coercion batch")
    rows = {name: reconcile(doc, proofs[name], report["inputs"]) for name, doc in docs.items()}
    roots = {}
    for key, row in queue["roots"].items():
        name = row["document"]
        ledger.require(key in rows[name]["roots"], "wrong queued root")
        roots[key] = dict(document=name, regressions=row["regressions"], overrides=rows[name]["enable"].get(key))
    rejected = Counter()
    for row in rows.values():
        rejected.update(row["rejected"])
    counts = dict(documents=len(rows), routes=Counter(r["route"] for r in rows.values()),
                  blocked=Counter(blocked.values()), with_variables=sum(bool(r["variables"]) for r in rows.values()),
                  defaults=sum(v["default"] is not None for r in rows.values() for v in r["variables"]),
                  custom_scalars=sum(bool(r["opaque"]) for r in rows.values()),
                  removed_variables=sum(len(r["removed"]) for r in rows.values()),
                  empty_initial=sum(not r["initial"] for r in rows.values()),
                  root_switches=sum(bool(r["switches"]) for r in rows.values()),
                  switched_references=sum(len(r["enable"]) - len(r["initial"]) for r in rows.values()),
                  queued_overrides=sum(bool(r["overrides"]) for r in roots.values()),
                  unreachable=sum(len(r["unreachable"]) for r in rows.values()), rejected=rejected)
    return dict(version=1, mode="graphql_variable_diagnostics", ce_sha=ledger.CE,
                scope_receipt=report["scope_sha256"], plan_sha256=report["plan_sha256"],
                schema_sha256=gi.CE_SOURCE, inventory_sha256=ledger.digest(ledger.encode(report)),
                checker_sha256=ledger.digest(CHECKER.read_bytes()), graphql_js="16.11.0",
                documents=rows, blocked=blocked, roots=roots, counts=counts, paired=False,
                behavioral_passes=0, requests_executed=dict(ce=0, forge=0), blocked_legs=list(ledger.LEGS))


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source))
                   and not (args.scope / "inventory.jsonl").is_symlink(), "invalid diagnostics path")
    scope = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    report = gi.compile_report(argparse.Namespace(scope=args.scope, ce_source=args.ce_source,
                                                  graphql_module=args.graphql_module, local=False, pair=None))
    ledger.require(ledger.digest(ledger.encode(scope)) == report["scope_sha256"]
                   and report["plan_sha256"] == scope["plan_sha256"], "scope changed")
    queue = plan.schedule(report, plan.observations(report, None))
    docs, blocked = documents(report, queue)
    result = summarize(report, queue, docs, blocked, inspect(args, docs))
    raw = ledger.encode(result)
    if args.mode == "write":
        with args.out.open("xb") as target:
            target.write(raw)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == raw, "variable diagnostics changed")
    return dict(result["counts"], receipt=ledger.digest(raw))


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "ce-source", "graphql-module", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--scope-receipt", required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        counts = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, subprocess.SubprocessError):
        cli.error("blocked T03 variable diagnostics, check the scope, CE sources and GraphQL.js")
    print(ledger.encode(counts).decode().strip())
    return int(counts["unreachable"] > 0)


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
