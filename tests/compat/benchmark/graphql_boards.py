"""Replay CE group and project board queries across edits, visits and revocation."""
from copy import deepcopy
import os
from pathlib import Path

import admin_local
import fixtures_local
import graphql_reads as reads
import graphql_review as review
import graphql_search as search
import ledger
import ui_bindings

FIXTURE = "t03-boards-v1"
SCOPES = ("group", "project")
PHASES = ("fresh", "edited", "restart", "decoy", "revoked", "final")
VISITORS = {"group": "owner", "project": "reporter"}
LABEL = dict(name="Release", color="#005500", description="Ready")
ROOTS = {"BoardListCount": "Query.boardList"}
DETAILS = ("GroupBoard", "ProjectBoard")
LISTS = ("BoardLists", "BoardListsEE")
UNFILTERED = ("fresh", "restart")
COLUMNS = ("backlog", "label", "closed")
QUERIES = {
    "group_boards": ("group",), "project_boards": ("project",),
    "GroupBoard": ("group",), "ProjectBoard": ("project",),
    "group_recent_boards": ("group",), "project_recent_boards": ("project",),
    "boardsGetGroupProjects": ("group",),
    "BoardLists": SCOPES, "BoardListsEE": SCOPES, "BoardListCount": SCOPES,
}
PINS = {
    "group_boards": ("group_boards", "baabfda94e5cc803e726654baeddd4b755681594d093409b3f3d7d36c6c345d1"),
    "project_boards": ("project_boards", "c218a9d82308a48d48e495b1acd87155ec3c8d4807af46886769a7aae4580103"),
    "GroupBoard": ("group_board", "847fbec4858d5db92797254d099af2a8953271d4adeda60983c645f7df5219b2"),
    "ProjectBoard": ("project_board", "25640c53d70225f20cb3a87c1afcaf23c7d80c194af72b7dbf041f5ae4f1b928"),
    "group_recent_boards": ("group_recent_boards", "846ae11295ccd74ab7598b377d80a04bb131b54ab82b973467c548681f14bcf3"),
    "project_recent_boards": ("project_recent_boards", "f96a892c3926bb4ee3c3dc64b3e21046c1687a5ff7b289c2210d262816544274"),
    "boardsGetGroupProjects": ("group_projects", "c8b5cccf4fba66d76cbdb65ffc5967d3a2f83640b7d943df320c4db37119c752"),
    "BoardLists": ("board_lists", "05187f0713ffa5f96d5653da99769058b18fa0a7d0b92887a5de495f26386425"),
    "BoardListsEE": ("lists_issues", "de6c7a9721ee5f0182d89074364e65bdc99bda5d57fe665280a0a80b768c7cc2"),
    "BoardListCount": ("board_lists_deferred", "d8e976eee334f2ec6e2381ed814f6259b03f3611194838199893cdb4511d906d"),
}


def documents(report):
    docs = {}
    for name, scopes in QUERIES.items():
        row = report["operations"][name]
        file, pin = PINS[name]
        roots = [ROOTS[name]] if name in ROOTS else ["Query."+scope for scope in scopes]
        query = row["projected"]
        ledger.require(row["domain"] == "W04" and row["kind"] == "query" and row["selection"] == "server"
                       and row["source_validation"] == "valid" and row["roots"] == roots
                       and row["source"] == f"app/assets/javascripts/boards/graphql/{file}.query.graphql"
                       and ledger.digest(query.encode()) == row["projected_sha256"] == pin, "changed board document")
        docs[name] = dict(name=name, query=query)
    return docs


def schedule():
    return [(phase, name, scope, role) for phase in PHASES for name, scopes in QUERIES.items()
            for scope in scopes for role in search.ACTORS]


def path(scope, index=0):
    group, project = search.NAMES[index]
    return group if scope == "group" else group+"/"+project


def field(name, scope):
    if name == "BoardListCount":
        return "boardList"
    return "namespace" if name in DETAILS else scope


def gid(model, number):
    return f"gid://gitlab/{model}/{number}"


def payload(doc, ids, phase, scope):
    name = doc["name"]
    ledger.require(scope in QUERIES[name] and phase in PHASES, "unexpected board selection")
    decoy = phase == "decoy"
    other = "project" if scope == "group" else "group"
    variables = dict(fullPath=path(scope))
    if name in DETAILS:
        variables["boardId"] = gid("Board", ids["boards"][other if decoy else scope])
    elif name in LISTS:
        variables.update(boardId=gid("Board", ids["boards"][scope]), isProject=scope == "project",
                         isGroup=scope == "group")
        if name == "BoardListsEE":
            variables["first"] = 10
        if phase not in UNFILTERED:
            key = "listId" if name == "BoardLists" else "id"
            variables[key] = gid("List", ids["lists"][other if decoy else scope]["label"])
    elif name == "BoardListCount":
        variables = dict(id=gid("List", ids["lists"][scope]["label"]))
        if decoy:
            variables["filters"] = dict(search="Draft")
    elif name == "boardsGetGroupProjects":
        variables["search"] = search.NAMES[int(decoy)][1]
    elif decoy:
        variables["fullPath"] = path(scope, 1)
    return ledger.encode(dict(operationName=name, query=doc["query"], variables=variables))


def check_ids(ids):
    ledger.fields(ids, ("parents", "boards", "lists", "owner", "issue", "label"))
    search.check_ids(ids["parents"])
    ledger.fields(ids["boards"], SCOPES)
    ledger.fields(ids["lists"], SCOPES)
    columns = []
    for lists in ids["lists"].values():
        ledger.fields(lists, COLUMNS)
        columns.extend(lists.values())
    ledger.require(all(type(i) is int and i > 0 for i in (
        *ids["boards"].values(), *columns, ids["owner"], ids["issue"], ids["label"])),
        "invalid board fixture identities")
    ledger.require(len(set(columns)) == len(columns) and ids["boards"]["group"] != ids["boards"]["project"],
                   "duplicate board or list identity")


def board_fields(scope, edited):
    return dict(name=scope.title()+(" review" if edited else " queue"),
                hide_backlog_list=edited and scope == "project", hide_closed_list=edited and scope == "group")


def label_fields(ids):
    return dict(id=gid("GroupLabel", ids["label"]), title=LABEL["name"], color=LABEL["color"],
                description=LABEL["description"])


def card(ids, edited):
    project = path("project")
    web = "/"+project+"/-/issues/1"
    title = "Launch" if edited else "Draft"
    return dict(id=gid("Issue", ids["issue"]), iid="1", title=title, titleHtml=title,
                author=dict(id=gid("User", ids["owner"]), username=search.ACTORS["owner"]),
                referencePath=project+"#1", closedAt=None, dueDate=None, timeEstimate=0, totalTimeSpent=0,
                emailsDisabled=False, confidential=False, hidden=False, webPath=web, webUrl=web,
                relativePosition=None, type="ISSUE", severity="UNKNOWN", milestone=None,
                workItemType=dict(id=gid("WorkItems::Type", 1), name="Issue", iconName="work-item-issue"),
                assignees=dict(nodes=[]), labels=dict(nodes=[label_fields(ids)] if edited else []))


def columns(ids, phase, name, scope, fields):
    if phase == "decoy":
        return []
    edited = phase != "fresh"
    result = []
    for kind in COLUMNS if phase in UNFILTERED else ("label",):
        if kind != "label" and fields["hide_"+kind+"_list"]:
            continue
        entry = dict(id=gid("List", ids["lists"][scope][kind]), listType=kind)
        if name == "BoardLists":
            label = dict(label_fields(ids), textColor="#FFFFFF", descriptionHtml=LABEL["description"])
            title = {"label": LABEL["name"], "backlog": "Open", "closed": "Closed"}[kind]
            entry.update(title=title, position=0 if kind == "label" else None, collapsed=False,
                         label=label if kind == "label" else None)
        else:
            populated = kind == ("label" if edited else "backlog")
            page = dict(endCursor="present" if populated else None, hasNextPage=False)
            entry["issues"] = dict(nodes=[card(ids, edited)] if populated else [], pageInfo=page)
        result.append(entry)
    return result


def access(phase):
    return "revoked" if phase in ("revoked", "final") else "granted"


def expected(ids, phase, name, scope, role):
    decoy = phase == "decoy"
    edited = phase != "fresh"
    index = int(decoy and name.endswith("_boards"))
    if not search.visible(role, access(phase), index):
        return None
    if name == "BoardListCount":
        list_id = gid("List", ids["lists"][scope]["label"])
        return dict(id=list_id, issuesCount=int(edited and not decoy))
    group, project = ids["parents"][index]
    parent = gid("Group", group) if scope == "group" else gid("Project", project)
    fields = board_fields(scope, edited)
    board = dict(id=gid("Board", ids["boards"][scope]), name=fields["name"])
    if name.endswith("_boards"):
        recent = name.endswith("_recent_boards")
        visited = edited and role == VISITORS[scope]
        nodes = [] if decoy or (recent and not visited) else [board]
        return {"id": parent, "recentIssueBoards" if recent else "boards": dict(nodes=nodes)}
    if name == "boardsGetGroupProjects":
        group_name, project_name = search.NAMES[0]
        item = dict(id=gid("Project", project), name=project_name, fullPath=path("project"),
                    nameWithNamespace=group_name+" / "+project_name, archived=False)
        cursor = None if decoy else "present"
        page = dict(startCursor=cursor, endCursor=cursor, hasNextPage=False, hasPreviousPage=False)
        return dict(id=parent, projects=dict(nodes=[] if decoy else [item], pageInfo=page))
    if name in DETAILS:
        board.update(hideBacklogList=fields["hide_backlog_list"], hideClosedList=fields["hide_closed_list"])
        return dict(id=parent, board=None if decoy else board)
    result = dict(id=board["id"], lists=dict(nodes=columns(ids, phase, name, scope, fields)))
    if name == "BoardLists":
        result["hideBacklogList"] = fields["hide_backlog_list"]
    return dict(id=parent, board=result)


def observe(name, scope, base, status, media, body):
    key = field(name, scope)
    if name in ("boardsGetGroupProjects", "BoardListsEE"):
        normalized = deepcopy(body)
        try:
            root = normalized["data"][key]
            if name == "boardsGetGroupProjects":
                page = root["projects"]["pageInfo"]
                cursor = page["endCursor"]
                if isinstance(cursor, str) and cursor and cursor == page["startCursor"]:
                    page.update(startCursor="present", endCursor="present")
            else:
                for item in root["board"]["lists"]["nodes"]:
                    issues = item["issues"]
                    page = issues["pageInfo"]
                    if isinstance(page["endCursor"], str) and page["endCursor"]:
                        page["endCursor"] = "present"
                    if isinstance(issues["nodes"], list):
                        issues["nodes"] = [search.relative(issue, base) for issue in issues["nodes"]]
        except (KeyError, TypeError):
            return reads.observe(key, status, media, body, None)
        body = normalized
    return reads.observe(key, status, media, body, None)


def record(doc, ids, phase, scope, role, observation):
    return dict(name=doc["name"], phase=phase, scope=scope, role=role,
                request_sha256=ledger.digest(payload(doc, ids, phase, scope)), observation=observation)


def setup(origin, owner, users, report, env):
    parents = search.create(origin, owner)
    group, project = parents[0]
    search.change(origin, owner, group, users["reporter"], "granted")
    label = reads.lab.api(origin, owner, f"/groups/{group}/labels", LABEL)
    issue = reads.lab.api(origin, owner, f"/projects/{project}/issues", dict(title="Draft"))
    ids = dict(parents=parents, boards={}, lists={}, issue=issue["id"], owner=users["owner"], label=label["id"])
    query = report["operations"]["createBoard"]["projected"]
    ledger.require(ledger.digest(query.encode()) == "63526ce6fac4676c025fb811d94abcec34683d1635136b20e614ee8f801d174e",
                   "changed board setup mutation")
    for scope, parent in zip(SCOPES, parents[0], strict=True):
        name = board_fields(scope, False)["name"]
        variables = dict(input={"name": name, scope+"Path": path(scope)})
        request = ledger.encode(dict(operationName="createBoard", query=query, variables=variables))
        status, _, reply = reads.post(origin, owner, request)
        board = reply["data"]["createBoard"]["board"]
        number = int(board["id"].rsplit("/", 1)[-1])
        wanted = dict(id=gid("Board", number), name=name, hideBacklogList=False, hideClosedList=False)
        ledger.require(status == 200 and number > 0 and reply == dict(data=dict(createBoard=dict(board=wanted, errors=[]))),
                       "cannot create board")
        route = f"/{scope}s/{parent}/boards/{number}/lists"
        item = reads.lab.api(origin, owner, route, dict(label_id=ids["label"]))
        ids["boards"][scope] = number
        ids["lists"][scope] = dict(label=item["id"])
    # REST omits the two built-in lists. Read only their identities in this disposable database.
    raw = admin_local.pg(env, "SELECT board_id,kind,id FROM project_board_lists WHERE kind IN ('backlog','closed')")
    scopes = {number: scope for scope, number in ids["boards"].items()}
    for line in raw.decode("ascii").splitlines():
        board, kind, value = line.split("|")
        columns = ids["lists"][scopes[int(board)]]
        ledger.require(kind not in columns, "repeated system list")
        columns[kind] = int(value)
    check_ids(ids)
    return ids


def resources(ids):
    group, project = ids["parents"][0]
    return {"group": f"/api/v4/groups/{group}/boards/{ids['boards']['group']}",
            "project": f"/api/v4/projects/{project}/boards/{ids['boards']['project']}",
            "issue": f"/api/v4/projects/{project}/issues/1"}


def edit(origin, tokens, ids):
    for kind, route in resources(ids).items():
        fields = dict(title="Launch", labels=LABEL["name"]) if kind == "issue" else board_fields(kind, True)
        status, _, raw = reads.client.resource_exchange(origin, tokens["owner"], "PUT", route, fields)
        key = ids["issue"] if kind == "issue" else ids["boards"][kind]
        ledger.require(status == 200 and ledger.decode(raw)["id"] == key, "wrong board or issue edit")
    for scope, role in VISITORS.items():
        prefix = "/groups/" if scope == "group" else "/"
        url = prefix+path(scope)+"/-/boards/"+str(ids["boards"][scope])
        status, _, _ = reads.client.resource_exchange(origin, tokens[role], "GET", url, None)
        ledger.require(status == 200, "board visit failed")


def check_rest(origin, tokens, ids, phase):
    search.check_access(origin, tokens, ids["parents"], access(phase))
    edited = phase != "fresh"
    for role, token in tokens.items():
        for kind, route in resources(ids).items():
            status, _, raw = reads.client.resource_exchange(origin, token, "GET", route, None)
            if not search.visible(role, access(phase), 0):
                ledger.require(status == 404, "unexpected access to private record")
                continue
            ledger.require(status == 200, "missing board or issue")
            item = ledger.decode(raw)
            if kind == "issue":
                wanted = dict(id=ids["issue"], iid=1, title="Launch" if edited else "Draft",
                              project_id=ids["parents"][0][1], labels=[LABEL["name"]] if edited else [],
                              state="opened", confidential=False)
                ledger.require(item["author"]["id"] == ids["owner"], "unexpected issue author")
            else:
                label = dict(LABEL, id=ids["label"], text_color="#FFFFFF", description_html=LABEL["description"],
                             archived=False)
                columns = [dict(id=ids["lists"][kind]["label"], position=0, label=label)]
                wanted = dict(id=ids["boards"][kind], lists=columns, **board_fields(kind, edited))
            ledger.require(ledger.encode({key: item[key] for key in wanted}) == ledger.encode(wanted),
                           "wrong board, list or issue state")


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    digest = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == digest, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in search.ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid board actors")
        owner, rows, pids = tokens["owner"], [], set()
        for phases in (("fresh", "edited"), ("restart", "decoy", "revoked"), ("final",)):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == digest and child.pid not in pids,
                               "wrong server or missing restart")
                reads.collect(origin, owner, {}, report)
                if not pids:
                    users = search.identities(origin, tokens)
                    ids = setup(origin, owner, users, report, env)
                else:
                    ledger.require(search.identities(origin, tokens) == users, "changed board actors")
                pids.add(child.pid)
                for phase in phases:
                    if phase == "edited":
                        edit(origin, tokens, ids)
                    if phase == "revoked":
                        search.change(origin, owner, ids["parents"][0][0], users["reporter"], phase)
                    check_rest(origin, tokens, ids, phase)
                    for moment, name, scope, role in schedule():
                        if moment == phase:
                            doc = docs[name]
                            reply = reads.post(origin, tokens[role], payload(doc, ids, phase, scope))
                            seen = observe(name, scope, base, *reply)
                            rows.append(record(doc, ids, phase, scope, role, seen))
            ledger.require(child.poll() is not None, "child still running")
    return ids, rows


def summarize(report, args, docs, ids, rows):
    check_ids(ids)
    ledger.require(isinstance(rows, list), "wrong board observations")
    differences = []
    for (phase, name, scope, role), row in zip(schedule(), rows, strict=True):
        seen = row["observation"]
        search.validate(seen, field(name, scope))
        ledger.require(ledger.encode(row) == ledger.encode(record(docs[name], ids, phase, scope, role, seen)),
                       "changed board request, actor or order")
        wanted = ledger.digest(ledger.encode(expected(ids, phase, name, scope, role)))
        if seen != dict(http=200, json=True, data="present", errors=[], value_sha256=wanted):
            differences.append(dict(phase=phase, name=name, scope=scope, role=role))
    return dict(mode="local_graphql_boards", ce_sha=ledger.CE, source_sha=args.source_sha,
                scope_receipt=args.scope_receipt, plan_sha256=report["plan_sha256"], inventory_receipt=args.inventory_receipt,
                schema_sha256=report["local"]["schema_sha256"], binary_sha256=args.binary_sha256,
                driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                shared_sha256=ledger.digest(Path(search.__file__).read_bytes()),
                client_sha256=ledger.digest(Path(reads.__file__).read_bytes()), ids=ids, rows=rows,
                requests_executed=dict(ce=0, forge=len(rows)), differences=differences,
                outcome="difference" if differences else "local_match", blocked_legs=list(ledger.LEGS),
                paired=False, behavioral_passes=0)


def steps(name, scope, role):
    result = []
    for phase in PHASES:
        if phase == "edited":
            if role == "owner" and name in DETAILS:
                result.append(dict(id="rename", kind="write"))
            if role == "owner" and scope == "project" and name == "BoardListsEE":
                result.append(dict(id="label_issue", kind="write"))
            if name.endswith("_recent_boards") and VISITORS[scope] == role:
                result.append(dict(id="visit", kind="write"))
        if phase == "revoked" and name == "group_boards" and role == "owner":
            result.append(dict(id="revoke", kind="write"))
        result.append(dict(id=phase, kind="read" if phase in ("fresh", "decoy") else "readback"))
    return result


def propose(report, rows):
    patches, cases = [], []
    for name, scopes in QUERIES.items():
        row = search.anchor(report, rows, review.OPS, name)
        ledger.require(row["domain"] == "W04", "different board owner")
        names = []
        for scope in scopes:
            for role in search.ACTORS:
                key = f"t03.boards.{name}.{scope}.{role}"
                names.append(key)
                cases.append(dict(case_id=key, role=role, driver="contract", domain="W04", client="local.graphql",
                                  config=FIXTURE, data_state=scope+"_board", legs=list(ledger.LEGS),
                                  steps=steps(name, scope, role)))
        patch = dict(fixture=FIXTURE, clients=["local.graphql"], data_states=[s+"_board" for s in scopes],
                     roles=list(search.ACTORS), scenario_ids=names)
        patches.append(ui_bindings.proposal(row, **patch))
        if name in ROOTS:
            root = search.anchor(report, rows, review.ROOTS, ROOTS[name])
            ledger.require(root["domain"] == row["domain"] and report["operations"][name]["roots"] == [ROOTS[name]],
                           "unrelated board root")
            patches.append(ui_bindings.proposal(root, **patch))
    return patches, cases


def run(args):
    return search.sequence(args, queries=QUERIES, roots=ROOTS, prepare=documents, collect=capture, replay=summarize,
                           bind=propose, receipt_key="boards_receipt")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(search.main(__doc__, run))
