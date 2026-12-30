"""Bind CE viewer or project documents across a private REST edit and restart."""
import argparse
import http.client
import os
from pathlib import Path
import subprocess

import admin_local
import coverage_audit
import fixtures_local
import graphql_project as projects
import graphql_reads as reads
import graphql_review as review
import ledger
import ruby_sources
import ui_bindings

BUSY = dict(emoji="tada", message="Review in progress", availability="busy")
OPERATIONS = (
    "AutoCommitMessagePreference", "HomepageMergeRequestsWidget", "UserStatus", "currentUserNamespace",
    "getCurrentUserMergeRequestDashboardPreferences", "getSavedReplies", "getUserGitpodInfo",
    "getUserGroupCallouts", "recentlyViewedWorkItems",
)
PHASES = ("fresh", "edited", "restart")
ROOT = "Query.currentUser"


def documents(report):
    result = {}
    for name in OPERATIONS:
        row = report["operations"][name]
        query = row["projected"]
        ledger.require(row["kind"] == "query" and row["selection"] == "server" and row["variables"] == []
                       and row["source_validation"] == "valid" and row["roots"] == [ROOT]
                       and query.startswith("query " + name + " {") and "@client" not in query
                       and ledger.digest(query.encode()) == row["projected_sha256"], "wrong viewer document")
        result[name] = dict(name=name, field="currentUser", query=query)
    return result


def response(name, role, phase, namespace):
    if role == "anonymous":
        return None
    empty = dict(count=0, nodes=[])
    status = None if phase == "fresh" else dict(BUSY, availability="BUSY", clearStatusAt=None)
    fields = {
        "AutoCommitMessagePreference": dict(userPreferences=dict(wikiUseAutoCommitMessage=False)),
        "HomepageMergeRequestsWidget": dict(assignedMergeRequests=empty, reviewRequestedMergeRequests=empty),
        "UserStatus": dict(status=status),
        "currentUserNamespace": dict(namespace=dict(id=f"gid://gitlab/Namespaces::UserNamespace/{namespace}",
                                                    fullName="tester", fullPath="tester")),
        "getCurrentUserMergeRequestDashboardPreferences": dict(userPreferences=dict(listType="ACTION_BASED",
                                                                                   showDrafts=True)),
        "getSavedReplies": dict(savedReplies=dict(nodes=[])),
        "getUserGitpodInfo": dict(__typename="CurrentUser", gitpodEnabled=False, preferencesGitpodPath=None,
                                  profileEnableGitpodPath=None),
        "getUserGroupCallouts": dict(groupCallouts=dict(nodes=[])),
        "recentlyViewedWorkItems": dict(recentlyViewedIssues=[]),
    }
    return dict(id="owner", **fields[name])


def identity(origin, token, report):
    reads.collect(origin, token, {}, report)
    user = reads.lab.api(origin, token, "/user")
    items = reads.lab.api(origin, token, "/namespaces?search=tester")
    ledger.require(user["name"] == user["username"] == "tester" and type(user["id"]) is int
                   and user["id"] > 0 and len(items) == 1 and items[0]["kind"] == "user"
                   and items[0]["full_path"] == "tester" and type(items[0]["id"]) is int
                   and items[0]["id"] > 0, "wrong viewer namespace")
    return user["id"], items[0]["id"]


def status(origin, token, edit):
    if edit:
        code, _, raw = reads.client.resource_exchange(origin, token, "PUT", "/api/v4/user/status", BUSY)
        saved = ledger.decode(raw)
        ledger.require(code == 200 and all(saved.get(k) == v for k, v in BUSY.items()),
                       "status setup failed")
    item = reads.lab.api(origin, token, "/user/status")
    ledger.require(all(item.get(k) == v for k, v in BUSY.items()) and item["clear_status_at"] is None,
                   "status was not retained")


def schedule(phase):
    names = ("UserStatus",) if phase == "edited" else OPERATIONS
    return [(name, role) for name in names for role in reads.ROLES]


def record(doc, role, phase, observation):
    return dict(operation_id=doc["name"], role=role, phase=phase,
                request_sha256=ledger.digest(reads.payload(doc)), observation=observation)


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    expected = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == expected, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        token = admin_local.create(env, binary, "tester")
        ledger.require(token and token.isprintable(), "invalid local actor")
        rows = []
        for phases in (("fresh", "edited"), ("restart",)):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == expected, "wrong server")
                actor = identity(origin, token, report)
                if phases[0] == "fresh":
                    first, ids = child.pid, actor
                else:
                    ledger.require(child.pid != first and actor == ids, "unexpected restart")
                for phase in phases:
                    if phase != "fresh":
                        status(origin, token, phase == "edited")
                    for name, role in schedule(phase):
                        doc = docs[name]
                        reply = reads.post(origin, token if role == "owner" else "", reads.payload(doc))
                        seen = reads.observe(doc["field"], *reply, actor[0])
                        rows.append(record(doc, role, phase, seen))
            ledger.require(child.poll() is not None, "child still running")
    return actor[1], rows


def summarize(report, args, docs, namespace, rows, *, project=False):
    ledger.require(type(namespace) is int and namespace > 0 and isinstance(rows, list), "wrong viewer fixture")
    field = "project" if project else "currentUser"
    make_record = projects.record if project else record
    predict = projects.response if project else response
    expected = projects.schedule() if project else [(p, n, r) for p in PHASES for n, r in schedule(p)]
    differences = []
    for (phase, name, role), row in zip(expected, rows, strict=True):
        seen = row["observation"]
        ledger.require(ledger.encode(row) == ledger.encode(make_record(docs[name], role, phase, seen)), "wrong request")
        ledger.fields(seen, ("http", "json", "data", "value_sha256", "errors"))
        ledger.require(type(seen["http"]) is int and 100 <= seen["http"] <= 599 and type(seen["json"]) is bool
                       and isinstance(seen["errors"], list) and seen["data"] in ("present", "null", "absent", "invalid"),
                       "invalid viewer observation")
        if seen["data"] == "present":
            ledger.hexadecimal(seen["value_sha256"])
        else:
            ledger.require(seen["value_sha256"] is None, "unexpected value")
        for error in seen["errors"]:
            ledger.fields(error, ("kind", "path"))
            ledger.require(error["kind"] in ("unknown_field", "denied", "other") and (error["path"] is None or
                           isinstance(error["path"], list) and set(error["path"]) <= {field, "*"}),
                           "unexpected error detail")
        wanted = ledger.digest(ledger.encode(predict(name, role, phase, namespace)))
        if seen != dict(http=200, json=True, data="present", value_sha256=wanted, errors=[]):
            differences.append(dict(phase=phase, name=name, role=role))
    fixture = (dict(project_id=namespace, roles=[*projects.ACTORS, "anonymous"],
                    fixture_sha256=ledger.digest(Path(projects.__file__).read_bytes())) if project
               else dict(namespace=namespace, roles=list(reads.ROLES)))
    mode = "local_graphql_project" if project else "local_graphql_viewer"
    return dict(mode=mode, ce_sha=ledger.CE, source_sha=args.source_sha,
                binary_sha256=args.binary_sha256, inventory_receipt=args.inventory_receipt,
                schema_sha256=report["local"]["schema_sha256"], scope_receipt=args.scope_receipt,
                plan_sha256=report["plan_sha256"], driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                client_sha256=ledger.digest(Path(reads.__file__).read_bytes()), **fixture,
                documents={k: ledger.digest(v["query"].encode()) for k, v in docs.items()},
                requests_executed=dict(ce=0, forge=len(rows)), rows=rows, differences=differences,
                outcome="difference" if differences else "local_match", behavioral_passes=0, paired=False,
                blocked_legs=list(ledger.LEGS))


def viewer_steps(name, role):
    steps = [dict(id="fresh", kind="read")]
    if name == "UserStatus":
        if role == "owner":
            steps.append(dict(id="edit", kind="write"))
        steps.append(dict(id="edited", kind="readback"))
    return steps + [dict(id="restart", kind="readback")]


def propose(report, rows, *, project=False):
    cases, patches = [], []
    fixture, state = ("project", "project_edit") if project else ("viewer", "viewer_status")
    config = f"t03-{fixture}-v1"
    for name in (projects.OPERATIONS if project else OPERATIONS):
        row = review.eligible(rows, (review.OPS, name))
        operation = report["operations"][name]
        ledger.require(row["domain"] == operation["domain"] and row["ce_blob"] == operation["blob"]
                       and row["ce_source"] == f'{operation["source"]}#L{operation["line"]}', "wrong CE operation")
        roles = projects.roles(name) if project else list(reads.ROLES)
        if project and row.get("e8_assignment"):
            expected = {r.strip().lower() for r in row["e8_assignment"]["roles"].split(",")}
            ledger.require(expected and expected <= set(roles), "unhandled E8 actor")
        case_ids = []
        for role in roles:
            steps = projects.steps(name, role) if project else viewer_steps(name, role)
            key = f"t03.{fixture}.{name}.{role}"
            case_ids.append(key)
            cases.append(dict(case_id=key, role=role, client="local.graphql", data_state=state,
                              config=config, domain=row["domain"], driver="contract",
                              legs=list(ledger.LEGS), steps=steps))
        patches.append(ui_bindings.proposal(row, scenario_ids=case_ids, roles=roles,
                                           clients=["local.graphql"], data_states=[state], fixture=config))
    return patches, cases


def run(args):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    live = args.mode == "capture"
    project = args.project
    ledger.require(not args.out.is_symlink() and not any(args.out.resolve().is_relative_to(path.resolve())
                   for path in (ledger.ROOT, args.scope, args.ce_source)), "private output required")
    if live:
        ledger.require(not args.out.exists(), "fresh output required")
    report, queue = reads.plan.rebuild(args)
    ledger.require(report["local"]["binary_sha256"] == args.binary_sha256 and report["scope_approved"] is False
                   and queue["requests_executed"] == dict(ce=0, forge=2)
                   and set(projects.OPERATIONS if project else OPERATIONS) <= set(queue["pending"][review.OPS]), "wrong local inventory")
    docs = projects.documents(report) if project else documents(report)
    if live:
        collect = projects.capture if project else capture
        namespace, rows = collect(args.binary, report, docs)
    else:
        saved = coverage_audit.pinned(args.capture.parent, args.capture.name, args.receipt)
        namespace, rows = saved["project_id" if project else "namespace"], saved["rows"]
    result = summarize(report, args, docs, namespace, rows, project=project)
    if live:
        with args.out.open("xb") as target:
            target.write(ledger.encode(result))
        return result
    ledger.require(ledger.digest(ledger.encode(result)) == args.receipt, "different viewer evidence")
    lock, prior, reviews, _, families = ruby_sources.draft(args, (review.OPS,))
    ledger.require(lock["plan_sha256"] == result["plan_sha256"], "different draft")
    patches, cases = propose(report, {(review.OPS, name): row for name, row in families[review.OPS].items()},
                             project=project)
    profile = ledger.decode(prior) + cases
    list(ledger.plan_steps(profile))
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": ledger.encode(profile)}
    receipt = {"project_receipt" if project else "viewer_receipt": args.receipt}
    summary = dict(**receipt, scope_receipt=args.scope_receipt, prior_profile=args.profile_receipt,
                   cases=len(profile), new_cases=len(cases), new_steps=len(list(ledger.plan_steps(cases))),
                   operations=len(patches), new_roots=0, differences=result["differences"], approved=False,
                   behavioral_passes=0, paired=False, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(raw) for name, raw in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = cli.add_subparsers(dest="mode", required=True)
    for mode in ("capture", "write", "verify"):
        parser = modes.add_parser(mode, allow_abbrev=False)
        parser.set_defaults(pair=None)
        parser.add_argument("--project", action="store_true", help="use the private project and Git HEAD fixture")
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
        result = run(args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            http.client.HTTPException, subprocess.SubprocessError):
        cli.error("viewer evidence, fixture or draft failed verification")
    print(ledger.encode(dict(receipt=ledger.digest(ledger.encode(result)), requests=result["requests_executed"],
                             differences=len(result["differences"]), behavioral_passes=0)).decode().strip())
    return int(result["outcome"] == "difference")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
