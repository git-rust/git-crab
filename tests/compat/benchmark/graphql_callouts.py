"""Replay T03 reads, then check user callout writes and isolated readbacks on a fresh GitCrab."""
import argparse
from datetime import datetime
import http.client
import os
from pathlib import Path
import re
import subprocess
from typing import NamedTuple

import admin_local
import coverage_audit
import fixtures_local
import graphql_plan
import graphql_reads as reads
import ledger

DISMISS = "dismissUserCallout"
DELETE = "deleteUserCallout"
NOTICE = "DismissPipelineGraphCallout"
READ = "getUser"
OPERATIONS = {DISMISS: "Mutation.userCalloutCreate", DELETE: "Mutation.userCalloutDelete",
              NOTICE: "Mutation.userCalloutCreate", READ: "Query.currentUser"}
INLINE = "inline_blame_popover"
PIPELINE = "pipeline_needs_hover_tip"
UNKNOWN = "unknown_feature"
USERS = {"owner": "tester", "peer": "peer"}


class Step(NamedTuple):
    label: str
    name: str
    role: str
    feature: str | None
    expect: str


def schedule():
    # Keep both users' expected readbacks explicit, including after denied and failed requests.
    for role in USERS:
        yield Step("initial." + role, READ, role, None, "read")
    for label, name, role, feature, expect, owner, peer in (
        ("anon-create", DISMISS, "anonymous", INLINE, "denied", None, None),
        ("seed", DISMISS, "peer", INLINE, "created", None, INLINE),
        ("create", DISMISS, "owner", INLINE, "created", INLINE, INLINE),
        ("repeat", DISMISS, "owner", INLINE, "created", INLINE, INLINE),
        ("anon-delete", DELETE, "anonymous", INLINE, "denied", INLINE, INLINE),
        ("unknown", DELETE, "owner", UNKNOWN, "absent", INLINE, INLINE),
        ("delete", DELETE, "owner", INLINE, "removed", None, INLINE),
        ("again", DELETE, "owner", INLINE, "absent", None, INLINE),
        ("cleanup", DELETE, "peer", INLINE, "removed", None, None),
        ("anon-notice", NOTICE, "anonymous", PIPELINE, "denied", None, None),
        ("pipeline", NOTICE, "owner", PIPELINE, "ack", PIPELINE, None),
        ("undo", DELETE, "owner", PIPELINE, "removed", None, None),
    ):
        yield Step(label, name, role, feature, expect)
        yield Step(label + ".owner", READ, "owner", owner, "read")
        yield Step(label + ".peer", READ, "peer", peer, "read")


def features(inputs):
    entry = inputs.get("UserCalloutFeatureNameEnum", {})
    return {row["name"] for row in entry.get("members", [])} if entry.get("kind") == "ENUM" else set()


def documents(report):
    known = features(report["inputs"])
    ledger.require({INLINE.upper(), PIPELINE.upper()} <= known and UNKNOWN.upper() not in known,
                   "changed CE callout enum")
    docs = {}
    for name, key in OPERATIONS.items():
        row = report["operations"][name]
        kind = key.split(".")[0].lower()
        query = row["projected"]
        ledger.require(row["selection"] == "server" and row["kind"] == kind and row["source_validation"] == "valid"
                       and row["roots"] == [key] and row["projected_sha256"] == ledger.digest(query.encode())
                       and query.startswith(f"{kind} {name}(" if kind == "mutation" else f"query {name} {{")
                       and "@client" not in query, "unexpected callout projection")
        docs[name] = query
    return docs


def payload(step, query):
    variables = {}
    if step.name != READ:
        values = dict(featureName=step.feature)
        variables = values if step.name == NOTICE else dict(input=values)
    return ledger.encode(dict(operationName=step.name, query=query, variables=variables))


def validate(args, docs):
    # The probe validator accepts one document per root. Both create documents share a root.
    for names in ((DISMISS, DELETE, READ), (NOTICE,)):
        probes = {}
        for name in names:
            examples = [ledger.decode(payload(step, docs[name]))["variables"] for step in schedule() if step.name == name]
            probes[OPERATIONS[name]] = dict(name=name, query=docs[name], examples=examples)
        graphql_plan.validate_documents(args, probes)


def valid_time(value):
    pattern = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:[0-5]\d)"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def observe(step, status, media, body, actor):
    field = OPERATIONS[step.name].split(".")[1]
    if step.name == DISMISS and isinstance(body, dict) and isinstance(body.get("data"), dict):
        value = body["data"].get(field)
        item = value.get("userCallout") if isinstance(value, dict) else None
        if isinstance(item, dict) and "dismissedAt" in item:
            item = dict(item, dismissedAt=valid_time(item["dismissedAt"]))
            body = dict(body, data=body["data"] | {field: dict(value, userCallout=item)})
    seen = reads.observe(field, status, media, body, actor)
    if isinstance(body, dict) and isinstance(body.get("errors"), list):
        for error, item in zip(body["errors"], seen["errors"]):
            if isinstance(error, dict) and error.get("message") == "Invalid callout feature name":
                item["kind"] = "invalid_feature"
    return seen


def expected(step):
    if step.expect == "denied":
        field = OPERATIONS[step.name].split(".")[1]
        return dict(http=200, json=True, data="null", value_sha256=None, errors=[dict(kind="denied", path=[field])])
    if step.expect == "read":
        nodes = [] if step.feature is None else [dict(featureName=step.feature.upper())]
        # reads.value_hash uses "owner" for the current authenticated user's exact global ID.
        value = dict(id="owner", callouts=dict(nodes=nodes))
    else:
        value = dict(errors=[])
        if step.expect == "created":
            value["userCallout"] = dict(featureName=step.feature.upper(), dismissedAt=True)
        elif step.expect == "removed":
            value["userCallout"] = dict(featureName=step.feature.upper())
        elif step.expect == "absent":
            value["userCallout"] = None
        else:
            ledger.require(step.expect == "ack", "unknown callout response")
    return dict(http=200, json=True, data="present", value_sha256=ledger.digest(ledger.encode(value)), errors=[])


def read_state(step, seen):
    if step.name != READ or seen["data"] != "present":
        return None
    for feature in (None, INLINE, PIPELINE):
        if seen["value_sha256"] == expected(step._replace(feature=feature))["value_sha256"]:
            return feature or "empty"
    return "unexpected"


def record(step, query, seen):
    ledger.fields(seen, ("http", "json", "data", "value_sha256", "errors"))
    ledger.require(type(seen["http"]) is int and 100 <= seen["http"] <= 599 and type(seen["json"]) is bool
                   and seen["data"] in ("absent", "null", "present", "invalid") and isinstance(seen["errors"], list),
                   "invalid callout response")
    if seen["data"] == "present":
        ledger.hexadecimal(seen["value_sha256"])
    else:
        ledger.require(seen["value_sha256"] is None, "unexpected callout value")
    for item in seen["errors"]:
        ledger.fields(item, ("kind", "path"))
        ledger.require(item["kind"] in ("denied", "invalid_feature", "unknown_field", "other") and (
            item["path"] is None or isinstance(item["path"], list)
            and set(item["path"]) <= {OPERATIONS[step.name].split(".")[1], "*"}), "unexpected callout error")
    return dict(label=step.label, operation_id=step.name, root=OPERATIONS[step.name], phase="A",
                client="local.graphql", role=step.role, data_state="two_users." + step.label,
                feature=step.feature if step.name != READ else None, expect=step.expect,
                document_sha256=ledger.digest(query.encode()), request_sha256=ledger.digest(payload(step, query)),
                read_state=read_state(step, seen), observation=seen)


def summarize(report, base, docs, rows):
    steps = list(schedule())
    ledger.require(isinstance(rows, list) and len(rows) == len(steps), "incomplete T03 writes")
    differences = []
    for step, row in zip(steps, rows, strict=True):
        seen = row["observation"]
        ledger.require(row == record(step, docs[step.name], seen), "wrong T03 callout selector")
        if ledger.encode(seen) != ledger.encode(expected(step)):
            differences.append(step.label)
    operations = set(docs) - {READ}
    roots = {OPERATIONS[name] for name in operations}
    pending = {}
    for family, ids in (("graphql_operations", operations), ("graphql_roots", roots)):
        names = base["pending"][family]
        ledger.require(ids <= set(names), "overlapping or unknown callout contracts")
        pending[family] = [name for name in names if name not in ids]
    counts = dict(new_operations=len(operations), new_roots=len(roots), writes=sum(s.name != READ for s in steps),
                  denials=sum(s.expect == "denied" and s.label not in differences for s in steps),
                  failed_requests=base["counts"]["failed_requests"] + len(differences),
                  operations_without_requests=len(pending["graphql_operations"]),
                  roots_without_requests=len(pending["graphql_roots"]))
    schema = dict(validation={k: report["operations"][k]["candidate_validation"] for k in docs},
                  roots={k: dict(status=report["roots"][k]["status"], differences=report["roots"][k].get("differences", []))
                         for k in roots},
                  missing_features=[f for f in (INLINE, PIPELINE) if f.upper() not in features(report["candidate_inputs"])])
    pins = {k: base[k] for k in ("source_sha", "binary_sha256", "schema_sha256", "plan_sha256",
                                 "scope_receipt", "inventory_receipt")}
    return dict(pins, version=1, mode="local_graphql_callouts", ce_sha=ledger.CE, schema=schema,
                reads_receipt=ledger.digest(ledger.encode(base)), driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                requests_executed=dict(ce=0, forge=base["requests_executed"]["forge"] + len(rows)),
                rows=rows, counts=counts, differences=differences, pending=pending,
                outcome="difference" if counts["failed_requests"] else "local_match", behavioral_passes=0,
                paired=False, blocked_legs=list(ledger.LEGS))


def collect(origin, tokens, docs, report):
    # Reuse the T03 owner identity and fresh schema checks without repeating its reads.
    reads.collect(origin, tokens["owner"], {}, report)
    ids = {}
    for role, name in USERS.items():
        user = reads.lab.api(origin, tokens[role], "/user")
        uid = user["id"]
        ledger.require(type(uid) is int and uid > 0 and uid not in ids.values() and user["username"] == name
                       and user.get("is_admin", False) is False, "wrong callout actor")
        ids[role] = uid
    rows = []
    for step in schedule():
        token = "" if step.role == "anonymous" else tokens[step.role]
        query = docs[step.name]
        reply = reads.post(origin, token, payload(step, query))
        rows.append(record(step, query, observe(step, *reply, ids.get(step.role))))
    return rows


def capture(binary, expected_binary, docs, report):
    ledger.require(not any(os.environ.get(key) for key in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    ledger.require(reads.projects.binary_digest(binary) == expected_binary, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in USERS.items()}
        ledger.require(all(t and t.isprintable() for t in tokens.values()) and len(set(tokens.values())) == len(USERS),
                       "invalid local credentials")
        with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
            ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == expected_binary, "unexpected process")
            return collect(reads.lab.Local(base, child), tokens, docs, report)


def run(args):
    live = args.mode == "capture"
    ledger.require(not args.out.is_symlink() and (not live or not args.out.exists()) and not any(
        args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source)),
        "use a fresh private output")
    ledger.require((args.binary is not None) == live and (args.receipt is None) == live, "inconsistent run mode")
    replay = argparse.Namespace(**(vars(args) | dict(mode="replay", out=args.reads, receipt=args.reads_receipt,
                                                    pair=None, binary=None)))
    base = reads.run(replay)
    report = coverage_audit.pinned(args.inventory.parent, args.inventory.name, args.inventory_receipt)
    docs = documents(report)
    validate(args, docs)
    if live:
        rows = capture(args.binary, args.binary_sha256, docs, report)
    else:
        rows = coverage_audit.pinned(args.out.parent, args.out.name, args.receipt)["rows"]
    result = summarize(report, base, docs, rows)
    raw = ledger.encode(result)
    if live:
        with args.out.open("xb") as target:
            target.write(raw)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == raw, "replay differs")
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("capture", "replay"))
    for name in ("scope", "ce-source", "graphql-module", "inventory", "reads", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "inventory-receipt", "binary-sha256", "source-sha", "reads-receipt"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--binary", type=Path)
    cli.add_argument("--receipt")
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.SubprocessError, http.client.HTTPException):
        cli.error("blocked T03 callouts, check receipts, source, build and private fixture")
    print(ledger.encode(dict(result["counts"], differences=result["differences"],
                             receipt=ledger.digest(ledger.encode(result)))).decode().strip())
    return int(result["outcome"] == "difference")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
