"""Reproduce the T03 source inventory and queue every GraphQL contract offline."""
import argparse
from collections import Counter, defaultdict
import os
from pathlib import Path
import subprocess

import coverage_audit
import graphql_inventory as gi
import ledger

ROUTES = {"local_only": "apollo_local", "mixed": "apollo_network",
          "unresolved_ee_import": "review_import", "server": "server"}
ANCHOR = ("source", "line", "blob", "domain", "required_legs")


def check_candidate(report):
    """Check the recorded candidate diagnostics without inferring any execution from them."""
    validation, statuses = Counter(), Counter()
    for row in report["operations"].values():
        status = row.get("candidate_validation")
        projected = row.get("selection") in ("server", "mixed")
        ledger.require(status in ("valid", "invalid", "missing_root") if projected else status == "not_applicable",
                "invalid candidate validation")
        validation[status] += 1
    for row in report["roots"].values():
        status = row["status"]
        if row["ce"] is None:
            ledger.require(status == "additional" and isinstance(row["forge"], dict), "invalid extra candidate root")
        elif row["forge"] is None:
            ledger.require(status == "missing" and "differences" not in row, "invalid missing candidate root")
        else:
            ledger.require(isinstance(row["forge"], dict) and isinstance(row.get("differences"), list)
                    and status == ("changed" if row["differences"] else "match"), "inconsistent root comparison")
        statuses[status] += 1
    ledger.require(ledger.encode(validation) == ledger.encode(report["candidate_validation"])
            and ledger.encode(statuses) == ledger.encode(report["root_status"]), "inconsistent candidate totals")


def source_view(report):
    """Remove candidate-only schema observations before comparing with the rebuilt source."""
    def source_operation(row):
        validation = "unobserved" if row["selection"] in ("server", "mixed") else "not_applicable"
        return dict(row, candidate_validation=validation)

    roots = {k: {field: value for field, value in row.items() if field not in ("differences", "forge")}
             | dict(status="unobserved") for k, row in report["roots"].items() if row["ce"] is not None}
    operations = {key: source_operation(row) for key, row in report["operations"].items()}
    return dict(report, candidate_inputs=None, local=None, requests_executed=dict(ce=0, forge=0),
                roots=roots, operations=operations, root_status=dict(unobserved=len(roots)),
                candidate_validation=dict(Counter(row["candidate_validation"] for row in operations.values())))


def local_attempts(report, binary):
    local = report["local"]
    ledger.hexadecimal(binary)
    ledger.hexadecimal(local["schema_sha256"])
    doc = report["operations"]["currentUser"]
    rows = local["results"]
    ledger.require(doc.get("selection") == "server" and doc.get("roots") == ["Query.currentUser"]
            and local == dict(name="currentUser", query_sha256=doc["projected_sha256"], binary_sha256=binary,
                              schema_sha256=local["schema_sha256"], phase="A", client="local.graphql",
                              data_state="fresh_owner", results=rows)
            and isinstance(rows, list) and len(rows) == 2, "wrong local probe or build")
    for role, row in zip(("owner", "anonymous"), rows, strict=True):
        ledger.fields(row, ("role", "http", "present", "status", "shape", "error_paths"))
        shape = row["shape"]
        paths = row["error_paths"]
        ledger.require(row["role"] == role and type(row["http"]) is int and type(row["present"]) is bool
                and row["status"] in ("observed", "unexpected")
                and (shape is None or (isinstance(shape, dict) and shape.keys() <= gi.USER_FIELDS
                     and set(shape.values()) <= {"str", "null", "bool", "int", "float", "dict", "list"}))
                and isinstance(paths, list) and all(path is None or (
                    isinstance(path, list) and set(path) <= gi.USER_FIELDS | {"currentUser", "*"}) for path in paths),
                "invalid or unredacted currentUser result")
        if row["status"] == "observed":
            valid = (isinstance(shape, dict) and shape.keys() == gi.USER_FIELDS
                     and shape["id"] == shape["username"] == "str" and set(shape.values()) <= {"null", "str"})
            ledger.require(row["http"] == 200 and row["present"] and not paths
                    and (valid if role == "owner" else shape is None), "invalid currentUser success")
    return {"currentUser": [dict(row, phase="A", client=local["client"], data_state=local["data_state"])
                            for row in rows]}


def observations(report, binary):
    ledger.require(ledger.encode(report["behavioral_passes"]) == ledger.encode(0), "unexpected credit")
    browser = report["browser"]
    if browser is not None:
        # The complete #42 comparison is reproduced from its two inputs in run().
        ledger.require(report["local"] is None and binary is None, "mixed evidence")
        calls = defaultdict(list)
        queries = gi.CONTROL["browser"]["observed_operations"]
        expected_roles = [("mergeRequestSetSubscription", role) for role in ("reporter",) * 3 + ("revoked",)]
        expected_roles.extend((doc["name"], role) for doc in queries for role in ("owner", "revoked"))
        rows = browser["rows"]
        ledger.require([(row["name"], row["role"]) for row in rows] == expected_roles
                and browser["differences"] == sum(row["status"] == "different" for row in rows),
                "incomplete browser comparison")
        for row in rows:
            calls[row["name"]].append(dict(role=row["role"], status=row["status"], client="browser"))
        expected = dict(ce=len(rows), forge=len(rows))
    elif report["local"] is not None:
        calls = local_attempts(report, binary)
        expected = dict(ce=0, forge=2)
    else:
        ledger.require(binary is None, "unexpected local build")
        calls, expected = {}, dict(ce=0, forge=0)
    ledger.require(ledger.encode(report["requests_executed"]) == ledger.encode(expected), "unbound requests")
    return calls


def type_name(ref):
    if ref["kind"] == "NON_NULL":
        return type_name(ref["ofType"]) + "!"
    if ref["kind"] == "LIST":
        return "[" + type_name(ref["ofType"]) + "]"
    return ref["name"]


def requirements(variables, inputs):
    """Expand mandatory fields per supplied list element. An empty list need not have an element."""
    result = {}

    def add(path, signature, default, stack):
        if not signature.endswith("!") or default is not None:
            return
        result[path] = signature
        name = signature.strip("[]!")
        entry = inputs.get(name)
        if entry and entry["kind"] == "INPUT_OBJECT":
            ledger.require(name not in stack, "recursive required input")
            prefix = path + "[]" * signature.count("[")
            for field in entry["members"]:
                add(prefix + "." + field["name"], type_name(field["type"]), field["defaultValue"], stack | {name})

    for variable in variables:
        add(variable["name"], variable["type"], variable["default"], set())
    return result


def probe(key, field):
    kind, name = key.split(".")
    alias = "T03_" + kind + "_" + name
    variables = [dict(name=k, type=v["type"], default=None) for k, v in sorted(field["arguments"].items())
                 if v["type"].endswith("!") and v["default"] is None]
    definitions = ", ".join("$" + v["name"] + ": " + v["type"] for v in variables)
    arguments = ", ".join(v["name"] + ": $" + v["name"] for v in variables)
    query = kind.lower() + " " + alias + ("(" + definitions + ")" if variables else "")
    query += " { " + name + ("(" + arguments + ")" if variables else "")
    query += " }" if field["kind"] in ("SCALAR", "ENUM") else " { __typename } }"
    return dict(name=alias, variables=variables, query=query, document_sha256=ledger.digest(query.encode()))


def needs(kind, page=False):
    items = ["role_fixture", "response_shape", "partial_data", "error_paths"]
    if kind == "mutation":
        items.extend(["opposite_origin_write", "fresh_read"])
    elif kind == "subscription":
        items.extend(["subscribe", "event", "unsubscribe"])
    if page:
        items.append("cursor_followup")
    return items


def anchor(row):
    ledger.require(row["required_legs"] == list(ledger.LEGS), "missing required legs")
    return {key: row[key] for key in ANCHOR}


def schedule(report, calls):
    operations, roots, documents = {}, {}, {}
    links = defaultdict(list)
    for name, row in sorted(report["operations"].items()):
        route = ROUTES[row["selection"]]
        ledger.require(bool(row["roots"]) == (route in ("server", "apollo_network")), "unexpected server projection")
        tasks = needs(row["kind"], row.get("page_info", False))
        if route == "apollo_local":
            tasks = ["browser_action", "local_resolver", "state_readback"]
        elif route == "apollo_network":
            tasks.extend(["apollo_state", "capture_network_selection"])
        elif route == "review_import":
            tasks = ["review_ee_fragment"]
        elif row["source_validation"] != "valid":
            route = "review_validation"
        task = operations[name] = dict(anchor(row), kind=row["kind"], route=route, needs=tasks,
                                       source_validation=row["source_validation"],
                                       candidate_validation=row["candidate_validation"],
                                       required_inputs=requirements(row["variables"], report["inputs"]),
                                       roots=row["roots"], attempts=calls.get(name, []))
        if row["roots"]:
            task["document_sha256"] = row["projected_sha256"]
            for key in row["roots"]:
                links[key].append(name)
    for key, row in sorted(report["roots"].items()):
        if row["ce"] is None:
            continue
        selected = links[key]
        ledger.require(selected == sorted(row["selected_by"]), "inconsistent operation links")
        choices = [name for name in selected if operations[name]["route"] == "server"]
        attempted = [name for name in selected if name in calls]
        kind = key.split(".")[0].lower()
        field = row["ce"]
        tasks = needs(kind, field["type"].rstrip("!").endswith("Connection"))
        if choices:
            name = min(choices, key=lambda n: (len(operations[n]["required_inputs"]), n))
            required = operations[name]["required_inputs"]
        else:
            doc = documents[key] = probe(key, field)
            name = doc["name"]
            ledger.require(name not in operations, "generated operation collision")
            required = requirements(doc["variables"], report["inputs"])
            tasks.append("review_selection")
        roots[key] = dict(anchor(row), schema=row["status"], regressions=row["regressions"],
                          document=name, referenced_by_requests=attempted,
                          required_inputs=required, needs=tasks)
    ledger.require(links.keys() <= roots.keys() and calls.keys() <= operations.keys(), "unknown contract")
    pending = dict(graphql_operations=sorted(operations.keys() - calls.keys()),
                   graphql_roots=sorted((key for key, row in roots.items() if not row["referenced_by_requests"]),
                                        key=lambda key: (not roots[key]["regressions"], key)))
    counts = dict(operations_without_requests=len(pending["graphql_operations"]),
                  roots_without_requests=len(pending["graphql_roots"]),
                  roots_without_selection=sum(not links[key] for key in roots), generated_documents=len(documents),
                  failed_requests=sum(r["status"] in ("different", "unexpected") for rows in calls.values() for r in rows),
                  routes=dict(Counter(row["route"] for row in operations.values())))
    return dict(version=1, roots=roots, operations=operations, documents=documents, counts=counts, pending=pending,
                schema=report["root_status"], source_validation=report["source_validation"],
                candidate_validation=report["candidate_validation"], requests_executed=report["requests_executed"],
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS))


def validate_documents(args, documents):
    raw = subprocess.check_output([*gi.ce.git(args.ce_source), "cat-file", "blob", ledger.CE + ":" + gi.ce.SCHEMA])
    payload = dict(schema=gi.reference(raw), documents=documents)
    subprocess.run(["node", Path(__file__).with_name("graphql_probes.cjs"), args.graphql_module],
                   input=ledger.encode(payload), check=True, timeout=120)


def rebuild(args):
    scope = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    report = coverage_audit.pinned(args.inventory.parent, args.inventory.name, args.inventory_receipt)
    ledger.require(report["scope_sha256"] == ledger.digest(ledger.encode(scope))
            and report["plan_sha256"] == scope["plan_sha256"] and not (args.scope / "inventory.jsonl").is_symlink()
            and bool(args.pair) == (report["browser"] is not None), "wrong scope or missing pair inputs")
    if report["local"] is not None:
        check_candidate(report)
    calls = observations(report, args.binary_sha256)
    rebuilt = gi.compile_report(argparse.Namespace(**(vars(args) | {"local": False})))
    source = source_view(report) if report["local"] is not None else report
    ledger.require(ledger.encode(rebuilt) == ledger.encode(source), "GraphQL source or paired evidence drift")
    queue = schedule(report, calls)
    validate_documents(args, queue["documents"])
    queue.update(ce_sha=ledger.CE, inventory_receipt=args.inventory_receipt, scope_receipt=args.scope_receipt,
                 binary_sha256=args.pair[-1] if args.pair else args.binary_sha256,
                 browser_run=args.pair[-2] if args.pair else None, plan_sha256=scope["plan_sha256"])
    return report, queue


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
            and not any(args.out.resolve().is_relative_to(root.resolve())
                        for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid output")
    _, queue = rebuild(args)
    output = ledger.encode(queue)
    if args.mode == "write":
        with args.out.open("xb") as target:
            target.write(output)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == output, "queue does not reproduce")
    return queue["counts"]


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "ce-source", "graphql-module", "inventory", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "inventory-receipt"):
        cli.add_argument("--" + name, required=True)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--binary-sha256")
    mode.add_argument("--pair", nargs=4, metavar=("CE_JSON", "FORGE_JSON", "RUN_ID", "BINARY_SHA256"))
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        counts = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, subprocess.SubprocessError):
        cli.error("cannot reproduce T03 queue, check the reports, source, schema and receipts")
    print(ledger.encode(counts).decode().strip())
    return int(counts["failed_requests"] > 0)


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
