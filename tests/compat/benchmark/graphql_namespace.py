"""Read the same project namespace through pinned CE documents and independently identified marker issues."""
import os
from pathlib import Path
import re

import admin_local
import fixtures_local
import graphql_reads as reads
import graphql_review as review
import graphql_search as search
import ledger
import ui_bindings


SIDEBAR = "getAsyncSuperSidebarData"
ROOTS = {SIDEBAR: "Query.namespace"}
PINS = {
    "namespaceId": "b513a53b5d8ff453f20877f4a26645fac4dac4544b2bcf548af08fab240da166",
    "namespaceMergeRequestsEnabled": "f2aa381e3d78c5c03b46e0534dd975c75abccbbb935a47cde60152ee57706464",
    "createWorkItemFeatures": "e0cd29158cfd102c06669b2eff6b60274f0e81c9b5de24a2967bf844e1db0566",
    "getAsyncSuperSidebarData": "66967667077a08d6db0070d7e4acab3cfa9ccae9a270c6b6f6aa9fe567835af7",
    "namespacePaths": "f08c785f2dcc50f9b887740f23b231e23b06b575c6b819a769bd41edd2a43652",
    "hasWorkItems": "da23d2bdc23145ad7e815c99ecdacc3c644b60ec7100e0b9a57216d8d3f437a4",
    "getWorkItemsCountOnly": "481a0e989729c7a82bef117c06562e4f38e37398cd5e7e3a224067d2ab52194a",
    "savedViews": "3a975b71ec9ac3269c2a00203679a66a86e73460cb27057ea5afa4d26bf69424",
    "workItemEmailParticipantsByIid": "1033d8cdcde042f903ec4223ca9f486a6dd656adab6498b00afad3f9d20d80e9",
    "workItemCurrentUserTodos": "04f71fe58233c06f29846246344d82102f6db507aced1c52b4001fbe79c6e87f",
    "workItemLinkedResources": "57571d326a5073f63ce4aa252fef438d330bc3e57541cb8dc8c84baf389d89ea",
    "workItemLinkedItems": "e5c4fa9de0a3bd7a9cc26fab98476933fa5460b63a25fe17e0eed939cdc34ba1",
}
WIDGETS = {
    "workItemEmailParticipantsByIid": ("emailParticipants", "EMAIL_PARTICIPANTS"),
    "workItemCurrentUserTodos": ("currentUserTodos", "CURRENT_USER_TODOS"),
    "workItemLinkedResources": ("linkedResources", "LINKED_RESOURCES"),
    "workItemLinkedItems": ("linkedItems", "LINKED_ITEMS"),
}
FIXTURE = "t03-namespace-v1"
STATE = "private_issue_counts"


def documents(report):
    docs = {}
    for name, pin in PINS.items():
        row = report["operations"][name]
        text = row["projected"]
        ledger.require(row["domain"] == ("W02" if name == SIDEBAR else "W04")
                       and row["kind"] == "query" and row["selection"] == "server"
                       and row["source_validation"] == "valid" and row["roots"] == ["Query.namespace"]
                       and ledger.digest(text.encode()) == row["projected_sha256"] == pin, "changed namespace document")
        docs[name] = dict(name=name, query=text)
    return docs


def path(index):
    return "/".join(search.NAMES[index])


def title(index):
    return "Marker " + search.NAMES[index][1]


def schedule():
    return [(phase, name, role) for phase in search.PHASES for name in PINS for role in search.ACTORS]


def payload(doc, phase, ids):
    index = int(phase == "decoy")
    variables = dict(fullPath=path(index))
    if doc["name"] in WIDGETS or doc["name"] == "getWorkItemsCountOnly":
        variables["iid"] = str(ids[index]["iid"])
    return ledger.encode(dict(operationName=doc["name"], query=doc["query"], variables=variables))


def markdown(index):
    project = "/"+path(index)
    kinds = ("commands", "contacts", "issues", "labels", "members", "merge_requests", "milestones", "snippets", "wikis")
    sources = {key.replace("merge_requests", "mergeRequests"): f"{project}/-/autocomplete_sources/{key}?type=WorkItem"
               for key in kinds}
    return dict(autocompleteSourcesPath=sources, markdownPreviewPath=project+"/-/preview_markdown?target_type=WorkItem",
                uploadsPath=project+"/uploads")


def expected(ids, phase, name, role):
    index = int(phase == "decoy")
    if not search.visible(role, phase, index):
        return None
    marker = ids[index]
    result = dict(id=f"gid://gitlab/Namespaces::ProjectNamespace/{marker['namespace']}")
    if name in WIDGETS:
        key, kind = WIDGETS[name]
        widget = dict(type=kind, **{key: dict(nodes=[])})
        work = dict(id=f"gid://gitlab/WorkItem/{marker['issue']}", features={key: widget})
        if name == "workItemEmailParticipantsByIid":
            work["iid"] = str(marker["iid"])
        return dict(result, workItem=work)
    opened = 2 if phase in ("granted", "restart") else 1
    total = 1 if phase in ("fresh", "decoy") else 2
    fields = {
        "namespaceId": {},
        "namespaceMergeRequestsEnabled": dict(mergeRequestsEnabled=True),
        "createWorkItemFeatures": dict(availableFeatures=dict(hasEpicsFeature=False)),
        SIDEBAR: dict(sidebar=dict(openIssuesCount=opened, openWorkItemsCount=opened, openMergeRequestsCount=0)),
        "namespacePaths": dict(markdownPaths=markdown(index)),
        "getWorkItemsCountOnly": dict(name=search.NAMES[index][1], workItems=dict(count=1)),
        "hasWorkItems": dict(workItems=dict(count=total)),
        "savedViews": dict(savedViews=dict(nodes=[], pageInfo=dict(hasNextPage=False, hasPreviousPage=False,
                                                                  startCursor=None, endCursor=None))),
    }
    return dict(result, **fields[name])


def resolve(value, index, issue):
    ledger.require(isinstance(value, dict) and isinstance(value.get("id"), str), "missing namespace")
    gid = value["id"]
    match = re.fullmatch(r"gid://gitlab/Namespaces::ProjectNamespace/([1-9][0-9]*)", gid)
    marker = dict(id=f"gid://gitlab/WorkItem/{issue}", title=title(index))
    ledger.require(match and value == dict(id=gid, fullPath=path(index), workItem=marker), "wrong marker namespace")
    return int(match[1])


def identify(origin, owner, index, project, issue):
    query = """query resolveNamespace($path: ID!, $iid: String!) {
      namespace(fullPath: $path) { id fullPath workItem(iid: $iid) { id title } }
    }"""
    request = ledger.encode(dict(query=query, variables=dict(path=path(index), iid=str(issue["iid"]))))
    code, media, body = reads.post(origin, owner, request)
    ledger.require(code == 200 and media.partition(";")[0] == "application/json"
                   and isinstance(body, dict) and set(body) == {"data"} and set(body["data"]) == {"namespace"},
                   "cannot resolve project namespace")
    number = resolve(body["data"]["namespace"], index, issue["id"])
    return dict(project=project, namespace=number, issue=issue["id"], iid=issue["iid"])


def check_ids(ids):
    ledger.require(isinstance(ids, list) and len(ids) == 2, "need two project namespaces")
    for item in ids:
        ledger.fields(item, ("project", "namespace", "issue", "iid"))
        ledger.require(all(type(v) is int and v > 0 for v in item.values()), "invalid namespace identifier")
    ledger.require(all(ids[0][k] != ids[1][k] for k in ("project", "namespace", "issue"))
                   and ids[0]["iid"] == ids[1]["iid"], "ambiguous marker")


def secondary(row, project):
    ledger.require(row["title"] == "Temporary issue" and row["project_id"] == project
                   and all(type(row[key]) is int and row[key] > 0 for key in ("id", "iid")), "wrong secondary issue")
    return row["id"], row["iid"]


def check_issues(origin, owner, ids, phase, added):
    for index, identity in enumerate(ids):
        endpoint = f"/projects/{identity['project']}/issues"
        if not index and phase == "granted":
            extra = reads.lab.api(origin, owner, endpoint, dict(title="Temporary issue"))
            added = secondary(extra, identity["project"])
            ledger.require(extra["iid"] != identity["iid"] and extra["id"] not in {row["issue"] for row in ids},
                           "repeated marker")
        issues = reads.lab.api(origin, owner, endpoint+"?scope=all&state=all")
        markers = [item for item in issues if item["iid"] == identity["iid"]]
        ledger.require(len(markers) == 1 and markers[0]["title"] == title(index) and markers[0]["state"] == "opened"
                       and markers[0]["project_id"] == identity["project"] and markers[0]["id"] == identity["issue"],
                       "changed namespace marker")
        ledger.require(identify(origin, owner, index, identity["project"], markers[0]) == identity, "namespace changed")
        if index or phase == "fresh":
            ledger.require(len(issues) == 1, "unexpected sibling issue")
            continue
        extra, = [item for item in issues if item["iid"] != identity["iid"]]
        ledger.require(secondary(extra, identity["project"]) == added, "secondary issue replaced")
        if phase == "revoked":
            ledger.require(extra["state"] == "opened", "secondary issue already closed")
            route = f"/api/v4{endpoint}/{extra['iid']}"
            code, _, _ = reads.client.resource_exchange(origin, owner, "PUT", route, dict(state_event="close"))
            ledger.require(code == 200, "issue closure failed")
            extra = reads.lab.api(origin, owner, f"{endpoint}/{extra['iid']}")
            ledger.require(secondary(extra, identity["project"]) == added, "wrong closed issue")
        ledger.require(extra["state"] == ("opened" if phase in ("granted", "restart") else "closed"),
                       "wrong secondary issue state")
    return added


def record(doc, phase, role, ids, seen):
    return dict(name=doc["name"], role=role, phase=phase, observation=seen,
                request_sha256=ledger.digest(payload(doc, phase, ids)))


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    digest = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == digest, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in search.ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid namespace actors")
        owner, rows, pids = tokens["owner"], [], set()
        added = None
        for phases in (("fresh", "granted"), ("restart", "revoked"), ("final", "decoy")):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == digest and child.pid not in pids,
                               "wrong server or missing restart")
                reads.collect(origin, owner, {}, report)
                if not pids:
                    users = search.identities(origin, tokens)
                    projects = search.create(origin, owner)
                    ids = []
                    for i, (_, pid) in enumerate(projects):
                        issue = reads.lab.api(origin, owner, f"/projects/{pid}/issues", dict(title=title(i)))
                        ids.append(identify(origin, owner, i, pid, issue))
                    check_ids(ids)
                else:
                    ledger.require(search.identities(origin, tokens) == users, "changed actors")
                pids.add(child.pid)
                for phase in phases:
                    search.change(origin, owner, projects[0][0], users["reporter"], phase)
                    search.check_access(origin, tokens, projects, phase)
                    added = check_issues(origin, owner, ids, phase, added)
                    for doc in docs.values():
                        data = payload(doc, phase, ids)
                        for role, token in tokens.items():
                            seen = reads.observe("namespace", *reads.post(origin, token, data), None)
                            rows.append(record(doc, phase, role, ids, seen))
            ledger.require(child.poll() is not None, "child still running")
    return ids, rows


def summarize(report, args, docs, ids, rows):
    check_ids(ids)
    ledger.require(isinstance(rows, list), "missing namespace observations")
    differences = []
    for (phase, name, role), row in zip(schedule(), rows, strict=True):
        seen = row["observation"]
        search.validate(seen, "namespace")
        ledger.require(ledger.encode(row) == ledger.encode(record(docs[name], phase, role, ids, seen)),
                       "changed namespace request, actor or order")
        wanted = ledger.digest(ledger.encode(expected(ids, phase, name, role)))
        if seen != dict(http=200, json=True, data="present", errors=[], value_sha256=wanted):
            differences.append(dict(phase=phase, name=name, role=role))
    return dict(mode="local_graphql_namespace", ce_sha=ledger.CE, source_sha=args.source_sha,
                scope_receipt=args.scope_receipt, plan_sha256=report["plan_sha256"], inventory_receipt=args.inventory_receipt,
                schema_sha256=report["local"]["schema_sha256"], binary_sha256=args.binary_sha256,
                driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                shared_sha256=ledger.digest(Path(search.__file__).read_bytes()),
                client_sha256=ledger.digest(Path(reads.__file__).read_bytes()), ids=ids, rows=rows,
                requests_executed=dict(ce=0, forge=len(rows)), differences=differences,
                outcome="difference" if differences else "local_match", blocked_legs=list(ledger.LEGS),
                paired=False, behavioral_passes=0)


def steps(name, role):
    result = []
    for phase in search.PHASES:
        if name == SIDEBAR and role == "owner" and phase in ("granted", "revoked"):
            for key in (("grant", "open") if phase == "granted" else ("revoke", "close")):
                result.append(dict(id=key, kind="write"))
        result.append(dict(id=phase, kind="read" if phase in ("fresh", "decoy") else "readback"))
    return result


def propose(report, rows):
    patches, cases = [], []
    for name in PINS:
        row = search.anchor(report, rows, review.OPS, name)
        ledger.require(row["domain"] == ("W02" if name == SIDEBAR else "W04"), "different namespace owner")
        names = []
        for role in search.ACTORS:
            key = f"t03.namespace.{name}.{role}"
            names.append(key)
            cases.append(dict(case_id=key, role=role, driver="contract", domain=row["domain"], client="local.graphql",
                              config=FIXTURE, data_state=STATE, legs=list(ledger.LEGS), steps=steps(name, role)))
        patch = dict(fixture=FIXTURE, clients=["local.graphql"], data_states=[STATE], roles=list(search.ACTORS),
                     scenario_ids=names)
        patches.append(ui_bindings.proposal(row, **patch))
        if name in ROOTS:
            root = search.anchor(report, rows, review.ROOTS, ROOTS[name])
            ledger.require(root["domain"] == row["domain"] and report["operations"][name]["roots"] == [ROOTS[name]],
                           "unrelated namespace root")
            patches.append(ui_bindings.proposal(root, **patch))
    return patches, cases


def run(args):
    return search.sequence(args, queries=PINS, roots=ROOTS, prepare=documents, collect=capture, replay=summarize,
                           bind=propose, receipt_key="namespace_receipt")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(search.main(__doc__, run))
