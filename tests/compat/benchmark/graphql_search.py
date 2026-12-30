"""Verify group and project queries before and after an inherited grant changes."""
import argparse
import http.client
import os
from pathlib import Path
import subprocess

import admin_local
import coverage_audit
import fixtures_local
import graphql_reads as reads
import graphql_review as review
import ledger
import ruby_sources
import ui_bindings

NAMES = (("amberlane", "springleaf"), ("tealport", "coppermark"))
ACTORS = {"owner": "tester", "reporter": "reader", "outsider": "outside"}
QUERIES = {
    "getGroup": "group",
    "groupsAutocomplete": "groups",
    "getGroupNamesByIds": "groups",
    "getAnalyticsDashboardDuoAgentPlatformGroupsCE": "groups",
    "projectsAutocomplete": "projects",
    "searchTodosProjects": "projects",
    "searchUserProjectsToMove": "projects",
    "searchUserProjectsWithIssuesEnabled": "projects",
    "searchUserProjectsWithMergeRequestsEnabled": "projects",
}
ROOTS = {"groupsAutocomplete": "Query.groups", "projectsAutocomplete": "Query.projects"}
PHASES = ("fresh", "granted", "restart", "revoked", "final", "decoy")
FIXTURE = "t03-search-v1"
STATE = "private_directory"


def variables(name):
    if name == "getGroup":
        return [dict(name="fullPath", type="ID!", default=None)]
    if name in ("getGroupNamesByIds", "getAnalyticsDashboardDuoAgentPlatformGroupsCE"):
        return [dict(name="ids", type="[ID!]", default=None)]
    names = ("search", "sort") if name == "searchUserProjectsToMove" else ("search",)
    return [dict(name=key, type="String", default=None) for key in names]


def documents(report):
    docs = {}
    for name, field in QUERIES.items():
        row = report["operations"][name]
        query = row["projected"]
        ledger.require(row["kind"] == "query" and row["selection"] == "server"
                       and row["source_validation"] == "valid" and row["variables"] == variables(name)
                       and row["roots"] == ["Query."+field] and query.startswith("query "+name+"(")
                       and "@client" not in query and ledger.digest(query.encode()) == row["projected_sha256"],
                       "different server document")
        docs[name] = dict(name=name, field=field, query=query)
    return docs


def payload(doc, phase, ids):
    index = int(phase == "decoy")
    group, project = NAMES[index]
    key = variables(doc["name"])[0]["name"]
    inputs = {"fullPath": group, "ids": [f"gid://gitlab/Group/{ids[index][0]}"],
              "search": project if doc["field"] == "projects" else group}
    # Preserve the original omitted optional sort variable.
    return ledger.encode(dict(operationName=doc["name"], query=doc["query"], variables={key: inputs[key]}))


def visible(role, phase, index):
    return role == "owner" or (role == "reporter" and index == 0 and phase in ("granted", "restart"))


def expected(name, role, phase, ids):
    index = int(phase == "decoy")
    if not visible(role, phase, index):
        return None if name == "getGroup" else dict(nodes=[])
    group, project = NAMES[index]
    gid, pid = ids[index]
    group_id = f"gid://gitlab/Group/{gid}"
    path = f"{group}/{project}"
    info = dict(id=f"gid://gitlab/Project/{pid}", name=project, fullPath=path)
    qualified = dict(info, nameWithNamespace=group+" / "+project)
    if name == "getGroup":
        return dict(id=group_id, name=group, fullPath=group, visibility="private", webUrl="/groups/"+group,
                    parent=None)
    values = {
        "groupsAutocomplete": dict(id=group_id, name=group, fullPath=group, fullName=group, avatarUrl=None),
        "getGroupNamesByIds": dict(id=group_id, fullName=group),
        "getAnalyticsDashboardDuoAgentPlatformGroupsCE": dict(id=group_id),
        "projectsAutocomplete": dict(info, avatarUrl=None),
        "searchTodosProjects": info,
        "searchUserProjectsToMove": qualified,
        "searchUserProjectsWithIssuesEnabled": dict(qualified, webUrl="/"+path),
        "searchUserProjectsWithMergeRequestsEnabled": dict(id=info["id"], name=project, webUrl="/"+path,
                                                           nameWithNamespace=qualified["nameWithNamespace"]),
    }
    return dict(nodes=[values[name]])


def relative(value, base):
    if not isinstance(value, dict) or "webUrl" not in value:
        return value
    url = value["webUrl"]
    path = url[len(base):] if isinstance(url, str) and url.startswith(base+"/") else None
    return dict(value, webUrl=path)


def observe(field, base, status, media, body):
    if isinstance(body, dict) and isinstance(body.get("data"), dict) and body["data"].keys() == {field}:
        value = body["data"][field]
        if field == "group":
            value = relative(value, base)
        elif isinstance(value, dict) and isinstance(value.get("nodes"), list):
            value = dict(value, nodes=[relative(item, base) for item in value["nodes"]])
        body = dict(body, data={field: value})
    return reads.observe(field, status, media, body, None)


def schedule():
    return [(phase, name, role) for phase in PHASES for name in QUERIES for role in ACTORS]


def record(doc, phase, role, ids, observation):
    return dict(phase=phase, role=role, name=doc["name"], request_sha256=ledger.digest(payload(doc, phase, ids)),
                observation=observation)


def check_ids(ids):
    ledger.require(isinstance(ids, list) and len(ids) == 2 and all(
        isinstance(pair, list) and len(pair) == 2 and all(type(n) is int and n > 0 for n in pair) for pair in ids)
        and all(a != b for a, b in zip(*ids, strict=True)), "invalid project or group identities")


def identities(origin, tokens):
    users = {}
    for role, name in ACTORS.items():
        user = reads.lab.api(origin, tokens[role], "/user")
        ledger.require(type(user["id"]) is int and user["id"] > 0 and user["id"] not in users.values()
                       and user["username"] == name and user.get("is_admin", False) is False, "different search actor")
        users[role] = user["id"]
    return users


def create(origin, owner):
    ids = []
    for group, project in NAMES:
        g = reads.lab.api(origin, owner, "/groups", dict(name=group, path=group, visibility="private"))
        p = reads.lab.api(origin, owner, "/projects", dict(name=project, path=project, visibility="private",
                           namespace_id=g["id"], auto_devops_enabled=False))
        ids.append([g["id"], p["id"]])
    check_ids(ids)
    return ids


def check_access(origin, tokens, ids, phase):
    """Verify both endpoints for both namespaces, even when GraphQL returns a plausible empty connection."""
    for index, (gid, pid) in enumerate(ids):
        group, project = NAMES[index]
        for resource, key, path, uid in (("groups", "full_path", group, gid),
                                        ("projects", "path_with_namespace", group+"/"+project, pid)):
            for role, token in tokens.items():
                code, _, raw = reads.client.resource_exchange(origin, token, "GET", f"/api/v4/{resource}/{uid}", None)
                allowed = visible(role, phase, index)
                ledger.require(code == (200 if allowed else 404), "unexpected visibility")
                if allowed:
                    item = ledger.decode(raw)
                    ledger.require(item["id"] == uid and item["visibility"] == "private" and item[key] == path,
                                   "unexpected directory identity")


def change(origin, owner, gid, user, phase):
    path = f"/groups/{gid}/members"
    if phase == "granted":
        member = reads.lab.api(origin, owner, path, dict(user_id=user, access_level=20))
        ledger.require(member["id"] == user and member["access_level"] == 20, "wrong group grant")
    elif phase == "revoked":
        code, _, _ = reads.client.resource_exchange(origin, owner, "DELETE", f"/api/v4{path}/{user}", None)
        ledger.require(code == 204, "cannot remove reporter")


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    expected_binary = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == expected_binary, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid local accounts")
        owner, rows, pids = tokens["owner"], [], set()
        for phases in (("fresh", "granted"), ("restart", "revoked"), ("final", "decoy")):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == expected_binary
                               and child.pid not in pids, "different server or missing restart")
                reads.collect(origin, owner, {}, report)
                if not pids:
                    users = identities(origin, tokens)
                    ids = create(origin, owner)
                else:
                    ledger.require(identities(origin, tokens) == users, "changed actor identities")
                pids.add(child.pid)
                for phase in phases:
                    change(origin, owner, ids[0][0], users["reporter"], phase)
                    check_access(origin, tokens, ids, phase)
                    for moment, name, role in schedule():
                        if moment == phase:
                            doc = docs[name]
                            reply = reads.post(origin, tokens[role], payload(doc, phase, ids))
                            seen = observe(doc["field"], base, *reply)
                            rows.append(record(doc, phase, role, ids, seen))
            ledger.require(child.poll() is not None, "child still running")
    return ids, rows


def validate(seen, field):
    ledger.fields(seen, ("http", "json", "data", "value_sha256", "errors"))
    ledger.require(type(seen["http"]) is int and 100 <= seen["http"] <= 599 and type(seen["json"]) is bool
                   and isinstance(seen["errors"], list) and seen["data"] in ("present", "null", "absent", "invalid"),
                   "invalid search response")
    if seen["data"] == "present":
        ledger.hexadecimal(seen["value_sha256"])
    else:
        ledger.require(seen["value_sha256"] is None, "unexpected value")
    for error in seen["errors"]:
        ledger.fields(error, ("kind", "path"))
        ledger.require(error["kind"] in ("denied", "unknown_field", "other") and (error["path"] is None or
                       isinstance(error["path"], list) and all(item in (field, "*") for item in error["path"])),
                       "invalid search error")


def summarize(report, args, docs, ids, rows):
    check_ids(ids)
    ledger.require(isinstance(rows, list), "invalid observation stream")
    differences = []
    for (phase, name, role), row in zip(schedule(), rows, strict=True):
        seen = row["observation"]
        validate(seen, docs[name]["field"])
        ledger.require(ledger.encode(row) == ledger.encode(record(docs[name], phase, role, ids, seen)),
                       "wrong query or actor order")
        wanted = ledger.digest(ledger.encode(expected(name, role, phase, ids)))
        if seen != dict(http=200, json=True, data="present", errors=[], value_sha256=wanted):
            differences.append(dict(name=name, phase=phase, role=role))
    return dict(mode="local_graphql_search", ce_sha=ledger.CE, source_sha=args.source_sha,
                scope_receipt=args.scope_receipt, plan_sha256=report["plan_sha256"], inventory_receipt=args.inventory_receipt,
                schema_sha256=report["local"]["schema_sha256"], binary_sha256=args.binary_sha256,
                driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                client_sha256=ledger.digest(Path(reads.__file__).read_bytes()), ids=ids, rows=rows,
                requests_executed=dict(ce=0, forge=len(rows)), differences=differences,
                outcome="difference" if differences else "local_match", blocked_legs=list(ledger.LEGS),
                paired=False, behavioral_passes=0)


def anchor(report, rows, kind, key):
    row = review.eligible(rows, (kind, key))
    ref = report["operations" if kind == review.OPS else "roots"][key]
    ledger.require(row["ce_blob"] == ref["blob"] and row["ce_source"] == f'{ref["source"]}#L{ref["line"]}'
                   and ref["domain"] == row["domain"], "unverified search source")
    if row.get("e8_assignment"):
        required = {role.lower().strip() for role in row["e8_assignment"]["roles"].split(",")}
        ledger.require(required and required <= ACTORS.keys(), "unhandled search role")
    return row


def steps(name, role):
    result = []
    for phase in PHASES:
        if name == "groupsAutocomplete" and role == "owner" and phase in ("granted", "revoked"):
            result.append(dict(id="grant" if phase == "granted" else "revoke", kind="write"))
        result.append(dict(id=phase, kind="read" if phase in ("fresh", "decoy") else "readback"))
    return result


def propose(report, rows):
    cases, patches = [], []
    for name in QUERIES:
        row = anchor(report, rows, review.OPS, name)
        names = []
        for role in ACTORS:
            key = f"t03.search.{name}.{role}"
            names.append(key)
            cases.append(dict(case_id=key, role=role, driver="contract", domain=row["domain"], client="local.graphql",
                              config=FIXTURE, data_state=STATE, legs=list(ledger.LEGS), steps=steps(name, role)))
        patch = dict(fixture=FIXTURE, clients=["local.graphql"], data_states=[STATE], roles=list(ACTORS),
                     scenario_ids=names)
        patches.append(ui_bindings.proposal(row, **patch))
        if name in ROOTS:
            root = anchor(report, rows, review.ROOTS, ROOTS[name])
            ledger.require(root["domain"] == row["domain"] and ROOTS[name] == "Query."+QUERIES[name],
                           "unrelated root")
            patches.append(ui_bindings.proposal(root, **patch))
    return patches, cases


def run(args):
    return sequence(args, queries=QUERIES, roots=ROOTS, prepare=documents, collect=capture, replay=summarize,
                    bind=propose, receipt_key="search_receipt")


def sequence(args, *, queries, roots, prepare, collect, replay, bind, receipt_key):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    live = args.mode == "capture"
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid output")
    report, queue = reads.plan.rebuild(args)
    ledger.require(report["scope_approved"] is False and report["local"]["binary_sha256"] == args.binary_sha256
                   and queue["requests_executed"] == dict(ce=0, forge=2)
                   and set(queries) <= set(queue["pending"][review.OPS])
                   and set(roots.values()) <= set(queue["pending"][review.ROOTS]), "wrong initial GraphQL scope")
    docs = prepare(report)
    if live:
        ids, rows = collect(args.binary, report, docs)
    else:
        saved = coverage_audit.pinned(args.capture.parent, args.capture.name, args.receipt)
        ids, rows = saved["ids"], saved["rows"]
    result = replay(report, args, docs, ids, rows)
    if live:
        with args.out.open("xb") as target:
            target.write(ledger.encode(result))
        return result
    ledger.require(ledger.digest(ledger.encode(result)) == args.receipt, "different GraphQL evidence")
    lock, prior, reviews, _, families = ruby_sources.draft(args, (review.OPS, review.ROOTS))
    ledger.require(lock["plan_sha256"] == result["plan_sha256"], "different draft")
    patches, cases = bind(report, {(k, name): row for k, items in families.items() for name, row in items.items()})
    profile = ledger.decode(prior) + cases
    list(ledger.plan_steps(profile))
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": ledger.encode(profile)}
    summary = dict(scope_receipt=args.scope_receipt, prior_profile=args.profile_receipt,
                   cases=len(profile), new_cases=len(cases), new_steps=len(list(ledger.plan_steps(cases))),
                   operations=len(queries), new_roots=len(roots), differences=result["differences"], approved=False,
                   behavioral_passes=0, paired=False, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(raw) for name, raw in files.items()})
    summary[receipt_key] = args.receipt
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return result


def main(description=__doc__, driver=run):
    cli = argparse.ArgumentParser(description=description, allow_abbrev=False)
    modes = cli.add_subparsers(dest="mode", required=True)
    for mode in ("capture", "write", "verify"):
        parser = modes.add_parser(mode, allow_abbrev=False)
        parser.set_defaults(pair=None)
        for name in ("scope", "ce-source", "graphql-module", "inventory", "out"):
            parser.add_argument("--"+name, type=Path, required=True)
        for name in ("source-sha", "binary-sha256", "scope-receipt", "inventory-receipt"):
            parser.add_argument("--"+name, required=True)
        if mode == "capture":
            parser.add_argument("--binary", type=Path, required=True)
        else:
            for name in ("profile", "reviews", "e8", "capture"):
                parser.add_argument("--"+name, type=Path, required=True)
            parser.add_argument("--profile-receipt", required=True)
            parser.add_argument("--receipt", required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = driver(args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            http.client.HTTPException, subprocess.SubprocessError):
        cli.error("invalid GraphQL fixture, inventory or binding")
    print(ledger.encode(dict(receipt=ledger.digest(ledger.encode(result)), requests=result["requests_executed"],
                             differences=len(result["differences"]), behavioral_passes=0)).decode().strip())
    return int(result["outcome"] == "difference")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
