"""Check private issue sidebar projections before and after edits, resets and process restarts."""
import os
from pathlib import Path

import admin_local
import fixtures_local
import graphql_reads as reads
import graphql_review as review
import graphql_search as search
import ledger
import ui_bindings

QUERIES = ("issueConfidential", "issueDueDate", "issueReference", "issueLabels", "projectIssueMilestone", "issueTodos")
PHASES = ("fresh", "edited", "restart", "cleared", "final", "decoy")
ACTIVE = ("edited", "restart")
DUE = "2031-03-05"
LABEL = dict(name="Paused", color="#005500", description="Audit")
FIXTURE = "t03-issue-sidebar-v1"


def variables(name):
    iid = "String!" if name in ("issueTodos", "projectIssueMilestone") else "String"
    return [dict(name="fullPath", type="ID!", default=None), dict(name="iid", type=iid, default=None)]


def documents(report):
    docs = {}
    for name in QUERIES:
        row = report["operations"][name]
        text = row["projected"]
        ledger.require(row["kind"] == "query" and row["selection"] == "server" and row["source_validation"] == "valid"
                       and row["variables"] == variables(name) and row["roots"] == ["Query.project"]
                       and text.startswith("query "+name+"(") and "@client" not in text
                       and ledger.digest(text.encode()) == row["projected_sha256"], "wrong sidebar document")
        docs[name] = dict(name=name, query=text)
    return docs


def project_path(phase):
    return "/".join(search.NAMES[int(phase == "decoy")])


def payload(doc, phase):
    return ledger.encode(dict(operationName=doc["name"], query=doc["query"],
                              variables=dict(fullPath=project_path(phase), iid="1")))


def schedule():
    return [(phase, name, role) for phase in PHASES for name in QUERIES for role in search.ACTORS]


def record(doc, phase, role, observation):
    return dict(name=doc["name"], phase=phase, role=role, request_sha256=ledger.digest(payload(doc, phase)),
                observation=observation)


def check_ids(ids):
    ledger.fields(ids, ("projects", "issues", "todo", "milestone", "label"))
    search.check_ids(ids["projects"])
    issues = ids["issues"]
    ledger.require(isinstance(issues, list) and len(issues) == 2 and issues[0] != issues[1]
                   and all(type(value) is int and value > 0 for value in
                           (*issues, ids["todo"], ids["milestone"], ids["label"])), "invalid sidebar identities")


def visible(role, index):
    return role == "owner" or (role == "reporter" and index == 0)


def expected(ids, phase, role, name):
    index = int(phase == "decoy")
    if not visible(role, index):
        return None
    active = phase in ACTIVE
    label = dict(id=f"gid://gitlab/ProjectLabel/{ids['label']}", title=LABEL["name"], color=LABEL["color"],
                 textColor="#FFFFFF", description=LABEL["description"])
    milestone = dict(id=f"gid://gitlab/Milestone/{ids['milestone']}", title="Readiness", expired=False,
                     dueDate=None, webUrl="/"+project_path(phase)+"/-/milestones/1")
    todo = dict(id=f"gid://gitlab/Todo/{ids['todo']}")
    projection = {
        "issueConfidential": dict(confidential=active),
        "issueDueDate": dict(dueDate=DUE if active else None),
        "issueReference": dict(reference=project_path(phase)+"#1"),
        "issueLabels": dict(labels=dict(nodes=[label] if active else [])),
        "projectIssueMilestone": dict(attribute=milestone if active else None),
        "issueTodos": dict(currentUserTodos=dict(nodes=[todo] if active and role == "reporter" else [])),
    }
    return dict(id=f"gid://gitlab/Project/{ids['projects'][index][1]}",
                issuable=dict(id=f"gid://gitlab/Issue/{ids['issues'][index]}", **projection[name]))


def setup(origin, tokens, users):
    owner = tokens["owner"]
    projects = search.create(origin, owner)
    group, project = projects[0]
    search.change(origin, owner, group, users["reporter"], "granted")
    prefix = f"/projects/{project}"
    label = reads.lab.api(origin, owner, prefix+"/labels", LABEL)
    milestone = reads.lab.api(origin, owner, prefix+"/milestones", dict(title="Readiness"))
    ledger.require(all(label[k] == v for k, v in LABEL.items()) and milestone["iid"] == 1
                   and milestone["title"] == "Readiness", "wrong sidebar fixture")
    issues = []
    for index, (_, pid) in enumerate(projects):
        issue = reads.lab.api(origin, owner, f"/projects/{pid}/issues", dict(title=f"Review {index}"))
        ledger.require(issue["iid"] == 1 and issue["project_id"] == pid, "need matching project-local IIDs")
        issues.append(issue["id"])
    return dict(projects=projects, issues=issues, label=label["id"], milestone=milestone["id"])


def change(origin, tokens, ids, phase):
    if phase not in ("edited", "cleared"):
        return
    path = f"/api/v4/projects/{ids['projects'][0][1]}/issues/1"
    active = phase == "edited"
    body = dict(confidential=active, due_date=DUE if active else "", labels=LABEL["name"] if active else "",
                milestone_id=ids["milestone"] if active else 0)
    status, _, raw = reads.client.resource_exchange(origin, tokens["owner"], "PUT", path, body)
    ledger.require(status == 200 and ledger.decode(raw)["id"] == ids["issues"][0], "wrong issue edit")
    url = path+"/todo" if active else f"/api/v4/todos/{ids['todo']}/mark_as_done"
    status, _, raw = reads.client.resource_exchange(origin, tokens["reporter"], "POST", url, {})
    ledger.require(status == 201, "todo change failed")
    todo = ledger.decode(raw)
    if active:
        ids["todo"] = todo["id"]
        check_ids(ids)
    ledger.require(todo["id"] == ids["todo"] and todo["state"] == ("pending" if active else "done")
                   and todo["target_type"] == "Issue" and todo["target"]["id"] == ids["issues"][0],
                   "wrong todo identity")


def check_rest(origin, tokens, ids, phase):
    for role, token in tokens.items():
        for index, (_, pid) in enumerate(ids["projects"]):
            path = f"/api/v4/projects/{pid}/issues/1"
            code, _, raw = reads.client.resource_exchange(origin, token, "GET", path, None)
            allowed = visible(role, index)
            ledger.require(code == (200 if allowed else 404), "wrong issue visibility")
            if allowed:
                item = ledger.decode(raw)
                active = index == 0 and phase in ACTIVE
                milestone = item["milestone"]
                ledger.require(item["id"] == ids["issues"][index] and item["iid"] == 1 and item["project_id"] == pid
                               and item["title"] == f"Review {index}" and item["confidential"] is active
                               and item["due_date"] == (DUE if active else None)
                               and item["labels"] == ([LABEL["name"]] if active else [])
                               and (milestone["id"] == ids["milestone"] if active else milestone is None),
                               "wrong issue readback")
        todos = reads.lab.api(origin, token, "/todos?state=pending")
        expected_ids = [ids["todo"]] if phase in ACTIVE and role == "reporter" else []
        ledger.require(isinstance(todos, list) and [item["id"] for item in todos] == expected_ids and all(
            item["state"] == "pending" and item["target_type"] == "Issue"
            and item["target"]["id"] == ids["issues"][0] for item in todos), "wrong pending list")


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    digest = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == digest, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in search.ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid local accounts")
        rows, pids = [], set()
        for phases in (("fresh", "edited"), ("restart", "cleared"), ("final", "decoy")):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == digest and child.pid not in pids,
                               "wrong server or missing restart")
                reads.collect(origin, tokens["owner"], {}, report)
                if not pids:
                    users = search.identities(origin, tokens)
                    ids = setup(origin, tokens, users)
                else:
                    ledger.require(search.identities(origin, tokens) == users, "different accounts")
                pids.add(child.pid)
                for phase in phases:
                    change(origin, tokens, ids, phase)
                    check_rest(origin, tokens, ids, phase)
                    for name, doc in docs.items():
                        for role, token in tokens.items():
                            response = reads.post(origin, token, payload(doc, phase))
                            rows.append(record(doc, phase, role, reads.observe("namespace", *response, None)))
            ledger.require(child.poll() is not None, "child still running")
    return ids, rows


def summarize(report, args, docs, ids, rows):
    check_ids(ids)
    ledger.require(isinstance(rows, list), "invalid observations")
    differences = []
    for (phase, name, role), row in zip(schedule(), rows, strict=True):
        seen = row["observation"]
        search.validate(seen, "namespace")
        ledger.require(ledger.encode(row) == ledger.encode(record(docs[name], phase, role, seen)),
                       "changed sidebar request or actor")
        wanted = expected(ids, phase, role, name)
        match = dict(http=200, json=True, data="present", errors=[], value_sha256=ledger.digest(ledger.encode(wanted)))
        if seen != match:
            differences.append(dict(name=name, phase=phase, role=role))
    return dict(mode="local_graphql_sidebar", ce_sha=ledger.CE, source_sha=args.source_sha,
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
    writes = {("issueDueDate", "owner"): ("edit", "clear"), ("issueTodos", "reporter"): ("add", "complete")}
    operations = writes.get((name, role))
    for phase in PHASES:
        if operations and phase in ("edited", "cleared"):
            result.append(dict(id=operations[int(phase == "cleared")], kind="write"))
        result.append(dict(id=phase, kind="read" if phase in ("fresh", "decoy") else "readback"))
    return result


def propose(report, rows):
    patches, cases = [], []
    for name in QUERIES:
        row = search.anchor(report, rows, review.OPS, name)
        ledger.require(row["domain"] == "W04", "wrong sidebar owner")
        names = []
        for role in search.ACTORS:
            key = f"t03.sidebar.{name}.{role}"
            names.append(key)
            cases.append(dict(case_id=key, role=role, driver="contract", domain=row["domain"], client="local.graphql",
                              config=FIXTURE, data_state="private_issue", legs=list(ledger.LEGS), steps=steps(name, role)))
        patches.append(ui_bindings.proposal(row, fixture=FIXTURE, clients=["local.graphql"], data_states=["private_issue"],
                                            roles=list(search.ACTORS), scenario_ids=names))
    return patches, cases


def run(args):
    return search.sequence(args, queries=QUERIES, roots={}, prepare=documents, collect=capture, replay=summarize,
                           bind=propose, receipt_key="sidebar_receipt")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(search.main(__doc__, run))
