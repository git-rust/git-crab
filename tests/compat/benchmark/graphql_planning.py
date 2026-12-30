"""Replay CE planning documents after edits and inherited membership removal."""
import os
from pathlib import Path

import admin_local
import fixtures_local
import graphql_reads as reads
import graphql_review as review
import graphql_search as search
import ledger
import ui_bindings

PIN = "3e339c2ec4a019ee6ebd1bfea2b0489e1df6a0ec11fc777e8abc746052f6cdc4"
PHASES = ("fresh", "edited", "restart", "stale", "revoked", "final")
GROUP, PROJECT = search.NAMES[0]
TITLES = {
    "group_labels": ("Krypton", "Azure"),
    "issue_labels": ("Magnolia", "Cobalt"),
    "group_milestones": ("Violet", "Quartz"),
    "project_milestones": ("Fennel", "Copper"),
}
FIXTURE = "t03-planning-v1"


def pins():
    data = (ledger.ROOT/"tools/e8/planning-queries.json").read_bytes()
    ledger.require(ledger.digest(data) == PIN, "review the changed E8 selections")
    return ledger.decode(data)


def root(kind):
    return "group" if kind.startswith("group_") else "project"


def path(kind):
    return GROUP if root(kind) == "group" else GROUP+"/"+PROJECT


def field(name, kind):
    return root(kind) if name.startswith("mcp") or name in (
        "BoardLabels", "boardProjectMilestones", "searchMilestones", "boardInheritedMilestones") else "namespace"


def documents(report):
    docs = {}
    for name, (source, digest, kinds) in pins().items():
        row = report["operations"][name]
        text = row["projected"]
        ledger.require(row["kind"] == "query" and row["selection"] == "server" and row["source_validation"] == "valid"
                       and row["domain"] == "W04" and row["source"] == source
                       and row["roots"] == ["Query."+root(kind) for kind in kinds]
                       and ledger.digest(text.encode()) == row["projected_sha256"] == digest,
                       "changed planning selection")
        docs[name] = dict(name=name, query=text, kinds=kinds)
    return docs


def schedule():
    registry = pins()
    return [(phase, kind, name, role) for phase in PHASES for name, (_, _, kinds) in registry.items()
            for kind in kinds for role in search.ACTORS]


def payload(doc, kind, phase):
    ledger.require(kind in doc["kinds"], "wrong planning scope")
    project = root(kind) == "project"
    title = TITLES[kind][int(phase not in ("fresh", "stale"))]
    name = doc["name"]
    if name == "BoardLabels":
        args = dict(isGroup=not project, isProject=project, searchTerm=title)
    elif name in ("projectLabels", "groupLabels"):
        args = dict(searchTerm=title)
    elif name in ("mcpSearchLabels", "mcpSearchLabelsV020", "boardInheritedMilestones"):
        args = dict(isProject=project, search=title)
    elif name in ("GroupBoardMilestones", "ProjectBoardMilestones"):
        args = dict(searchTerm=title, state="active")
    elif name == "boardProjectMilestones":
        args = dict(state="active", searchTitle=title, includeAncestors=True)
    elif name in ("projectMilestones", "groupMilestones"):
        args = dict(title=title, state="active")
    elif name == "searchMilestones":
        args = dict(isProject=project, search=title, state="active")
    elif name == "mcpListMilestones":
        args = dict(isProject=project, searchTitle=title, state="active", includeAncestors=True,
                    includeDescendants=True, first=1)
    else:
        raise ValueError("unknown planning query")
    return ledger.encode(dict(operationName=name, query=doc["query"], variables=dict(fullPath=path(kind), **args)))


def attributes(kind, edited):
    title = TITLES[kind][int(edited)]
    description = "Edited" if edited else "Fresh"
    if kind.endswith("_labels"):
        return dict(name=title, color="#660000" if edited else "#005500", description=description)
    return dict(title=title, description=description, start_date="2042-07-08" if edited else "2042-07-01",
                due_date="2042-07-22" if edited else "2042-07-12")


def check_ids(ids):
    ledger.fields(ids, ("group", "project", *TITLES))
    ledger.require(all(type(x) is int and x > 0 for x in ids.values())
                   and ids["group_labels"] != ids["issue_labels"]
                   and ids["group_milestones"] != ids["project_milestones"], "invalid resource identities")


def visible(phase, role):
    return role == "owner" or (role == "reporter" and phase not in ("revoked", "final"))


def expected(ids, phase, kind, name, role):
    if not visible(phase, role):
        return None
    project = root(kind) == "project"
    scope = "Project" if project else "Group"
    result = dict(id=f"gid://gitlab/{scope}/{ids[root(kind)]}")
    item = attributes(kind, phase != "fresh")
    present = phase != "stale"
    if kind.endswith("_labels"):
        node = dict(id=f"gid://gitlab/{scope}Label/{ids[kind]}", title=item["name"])
        if not name.startswith("mcp"):
            node.update(description=item["description"], color=item["color"], textColor="#FFFFFF")
        return dict(result, labels=dict(nodes=[node] if present else []))
    node = dict(id=f"gid://gitlab/Milestone/{ids[kind]}", title=item["title"])
    web = ("/" if project else "/groups/")+path(kind)+"/-/milestones/1"
    if name in ("groupMilestones", "projectMilestones"):
        node.update(state="active", dueDate=item["due_date"], webUrl=web, expired=False)
        return dict(result, attributes=dict(nodes=[node] if present else []))
    if name == "boardProjectMilestones":
        return dict(result, milestones=dict(edges=[dict(node=node)] if present else []))
    if name in ("mcpListMilestones", "boardInheritedMilestones"):
        node.update(state="active", startDate=item["start_date"], dueDate=item["due_date"], webPath=web)
        if name == "boardInheritedMilestones":
            node.update(expired=False, projectMilestone=project)
        else:
            node.update(iid="1", description=item["description"])
            info = dict(hasNextPage=False, endCursor="present" if present else None)
            return dict(result, milestones=dict(nodes=[node] if present else [], pageInfo=info))
    return dict(result, milestones=dict(nodes=[node] if present else []))


def observe(name, key, status, media, body):
    if name == "mcpListMilestones" and isinstance(body, dict):
        data = body.get("data")
        scope = data.get(key) if isinstance(data, dict) else None
        milestones = scope.get("milestones") if isinstance(scope, dict) else None
        info = milestones.get("pageInfo") if isinstance(milestones, dict) else None
        if isinstance(info, dict) and isinstance(info.get("endCursor"), str) and info["endCursor"]:
            normalized = dict(milestones, pageInfo=dict(info, endCursor="present"))
            body = dict(body, data=dict(data, **{key: dict(scope, milestones=normalized)}))
    return reads.observe(key, status, media, body, None)


def resource(ids, kind):
    return f"/api/v4/{root(kind)}s/{ids[root(kind)]}/{kind.split('_')[1]}"


def write(origin, owner, ids, kind, edited):
    url = resource(ids, kind)
    data = attributes(kind, edited)
    if edited:
        url += "/"+str(ids[kind])
        if "name" in data:
            data["new_name"] = data.pop("name")
    code, _, raw = reads.client.resource_exchange(origin, owner, "PUT" if edited else "POST", url, data)
    ledger.require(code == (200 if edited else 201), "planning write failed")
    item = ledger.decode(raw)
    if not edited:
        ids[kind] = item["id"]
    ledger.require(type(item["id"]) is int and item["id"] > 0 and item["id"] == ids[kind], "wrong edited record")


def check_rest(origin, tokens, ids, phase):
    for kind in TITLES:
        wanted = attributes(kind, phase != "fresh")
        wanted["id"] = ids[kind]
        if kind.endswith("_labels"):
            wanted.update(text_color="#FFFFFF")
        else:
            wanted.update(iid=1, expired=False, state="active")
        url = resource(ids, kind)+"/"+str(ids[kind])
        for role, token in tokens.items():
            code, _, raw = reads.client.resource_exchange(origin, token, "GET", url, None)
            if visible(phase, role):
                ledger.require(code == 200, "cannot read planning record")
                item = ledger.decode(raw)
                ledger.require(ledger.encode({k: item[k] for k in wanted}) == ledger.encode(wanted),
                               "changed planning record")
            else:
                ledger.require(code == 404, "planning record must be hidden")


def record(doc, phase, kind, role, observation):
    return dict(name=doc["name"], phase=phase, kind=kind, role=role,
                request_sha256=ledger.digest(payload(doc, kind, phase)), observation=observation)


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    digest = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == digest, "wrong binary")
    with fixtures_local.cluster() as (directory, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in search.ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid local accounts")
        owner, rows, pids = tokens["owner"], [], set()
        for phases in (("fresh", "edited"), ("restart", "stale", "revoked"), ("final",)):
            with reads.lab.smoke.application(directory, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == digest and child.pid not in pids,
                               "wrong server or missing restart")
                reads.collect(origin, owner, {}, report)
                if not pids:
                    users = search.identities(origin, tokens)
                    group, project = search.create(origin, owner)[0]
                    search.change(origin, owner, group, users["reporter"], "granted")
                    ids = dict(group=group, project=project)
                else:
                    ledger.require(search.identities(origin, tokens) == users, "changed planning accounts")
                pids.add(child.pid)
                for phase in phases:
                    if phase in ("fresh", "edited"):
                        for kind in TITLES:
                            write(origin, owner, ids, kind, phase == "edited")
                        check_ids(ids)
                    if phase == "revoked":
                        search.change(origin, owner, ids["group"], users["reporter"], phase)
                    check_rest(origin, tokens, ids, phase)
                    for moment, kind, name, role in schedule():
                        if phase == moment:
                            doc = docs[name]
                            reply = reads.post(origin, tokens[role], payload(doc, kind, phase))
                            rows.append(record(doc, phase, kind, role, observe(name, field(name, kind), *reply)))
            ledger.require(child.poll() is not None, "child still running")
    return ids, rows


def summarize(report, args, docs, ids, rows):
    check_ids(ids)
    ledger.require(isinstance(rows, list), "invalid planning rows")
    differences = []
    for (phase, kind, name, role), row in zip(schedule(), rows, strict=True):
        seen = row["observation"]
        search.validate(seen, field(name, kind))
        ledger.require(ledger.encode(row) == ledger.encode(record(docs[name], phase, kind, role, seen)),
                       "wrong planning selection or actor")
        digest = ledger.digest(ledger.encode(expected(ids, phase, kind, name, role)))
        if seen != dict(http=200, data="present", json=True, errors=[], value_sha256=digest):
            differences.append(dict(phase=phase, kind=kind, name=name, role=role))
    return dict(mode="local_graphql_planning", ce_sha=ledger.CE, source_sha=args.source_sha,
                scope_receipt=args.scope_receipt, plan_sha256=report["plan_sha256"], inventory_receipt=args.inventory_receipt,
                schema_sha256=report["local"]["schema_sha256"], binary_sha256=args.binary_sha256,
                driver_sha256=ledger.digest(Path(__file__).read_bytes()), selections_sha256=PIN,
                shared_sha256=ledger.digest(Path(search.__file__).read_bytes()),
                client_sha256=ledger.digest(Path(reads.__file__).read_bytes()), ids=ids, rows=rows,
                requests_executed=dict(ce=0, forge=len(rows)), differences=differences,
                outcome="difference" if differences else "local_match", blocked_legs=list(ledger.LEGS),
                paired=False, behavioral_passes=0)


def steps(name, kind, role):
    result = []
    for phase in PHASES:
        if phase == "edited" and role == "owner" and name in ("groupLabels", "projectLabels",
                                                            "groupMilestones", "projectMilestones"):
            result.append(dict(id="edit", kind="write"))
        if phase == "revoked" and role == "owner" and name == "groupLabels" and kind == "group_labels":
            result.append(dict(id="revoke", kind="write"))
        result.append(dict(id=phase, kind="read" if phase in ("fresh", "stale") else "readback"))
    return result


def propose(report, rows):
    patches, cases = [], []
    for name, (_, _, kinds) in pins().items():
        row = search.anchor(report, rows, review.OPS, name)
        ledger.require(row["domain"] == "W04", "different planning owner")
        names = []
        for kind in kinds:
            for role in search.ACTORS:
                key = f"t03.plan.{name}.{root(kind)}.{role}"
                names.append(key)
                cases.append(dict(case_id=key, role=role, driver="contract", domain="W04", client="local.graphql",
                                  config=FIXTURE, data_state=kind, legs=list(ledger.LEGS), steps=steps(name, kind, role)))
        patches.append(ui_bindings.proposal(row, fixture=FIXTURE, clients=["local.graphql"], data_states=kinds,
                                            roles=list(search.ACTORS), scenario_ids=names))
    return patches, cases


def run(args):
    return search.sequence(args, queries=pins(), roots={}, prepare=documents, collect=capture, replay=summarize,
                           bind=propose, receipt_key="planning_receipt")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(search.main(__doc__, run))
