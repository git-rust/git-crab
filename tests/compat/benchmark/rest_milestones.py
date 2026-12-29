"""T02. Private group and project milestones, promotion and linked work."""
from urllib.parse import quote, urlencode

import git_content
import ledger
import rest
from rest_branches import resource_pagination as pagination
from rest_client import resource_exchange as exchange, resource_projection
import reviews

MODE = "single_engine_milestones"
FIXTURE = "private-group-milestones"
STATE = "milestones-with-linked-work"
GROUP = "t02-milestones"
GUEST = "milestoneguest"
PATH = GROUP + "/sample"
ACTIONS = dict(list="GET ", show="GET /:milestone_id", edit="PUT /:milestone_id",
               issues="GET /:milestone_id/issues", merge_requests="GET /:milestone_id/merge_requests")
KINDS = {"group": dict(ACTIONS, create="POST ", delete="DELETE /:milestone_id"),
         "project": dict(ACTIONS, promote="POST /:milestone_id/promote")}


def route(kind, action):
    verb, suffix = KINDS[kind][action].split(" ")
    return f"{verb} /{kind}s/:id/milestones{suffix}"


ROUTES = {route(k, a): f"milestone.{k}.{a}" for k in KINDS for a in KINDS[k]}
DOMAINS = {key: "W05" if key.endswith("/merge_requests") else "W04" for key in ROUTES}
SOURCES = {
    "lib/api/group_milestones.rb": {8: "before { authenticate!", 29: 'get ":id/milestones"',
        42: 'get ":id/milestones/:milestone_id"', 58: 'post ":id/milestones"', 74: "authorize! :admin_milestone",
        85: 'delete ":id/milestones/:milestone_id"', 91: "no_content!", 106: "milestone_issuables_for(user_group, :issue)",
        121: "milestone_issuables_for(user_group, :merge_request)"},
    "lib/api/project_milestones.rb": {9: "before { authenticate!", 32: 'get ":id/milestones"',
        47: 'get ":id/milestones/:milestone_id"', 78: 'put ":id/milestones/:milestone_id"',
        111: 'get ":id/milestones/:milestone_id/issues"', 128: "get ':id/milestones/:milestone_id/merge_requests'",
        140: "post ':id/milestones/:milestone_id/promote'", 147: "status(200)"},
    "lib/api/milestone_responses.rb": {13: "optional :due_date", 18: "optional :state, type: String",
        28: "optional :containing_date", 36: "default: 'due_date_asc'", 45: "optional :state_event",
        48: "at_least_one_of", 56: "params[:include_ancestors] ||= false", 63: "present paginate(milestones)",
        102: "present paginate(issuables)", 114: "finder_params = { milestone_title: milestone.title"},
    "app/services/milestones/promote_service.rb": {13: "move_children_to_group_milestone",
        16: "destroy_old_milestones", 54: "milestone = create_service.execute"},
    "spec/requests/api/project_milestones_spec.rb": {216: "expect(response).to have_gitlab_http_status(:forbidden)",
        229: "expect(group.milestones.first.title).to eq(milestone.title)"},
}
SCHEMA = "3778c9f29df56b63880700a751ebd1dae1258191af539bc35b495bc8b6785a44"
DATES = {"project": 1, "group": 2, "project-late": 3, "group-late": 4, "move": 5, "drop": 6}
CHILDREN = ("issues", "merge_requests")


def check_ce(repo):
    for path, lines in SOURCES.items():
        body = rest.git_blob(repo, ledger.CE, path).decode().splitlines()
        ledger.require(all(body[n-1].strip().startswith(prefix) for n, prefix in lines.items()),
                       "changed CE milestone API")
    raw = rest.git_blob(repo, ledger.CE, "spec/fixtures/api/schemas/public_api/v4/milestone.json")
    ledger.require(ledger.digest(raw) == SCHEMA, "changed CE milestone schema")


def create(ref):
    month = DATES[ref]
    return dict(title="Plan " + ref, description="Initial", start_date=f"2097-{month:02}-01",
                due_date=f"2097-{month:02}-20")


def item(kind, action, role, step, expected=200, **extra):
    return dict(id=route(kind, action), kind=kind, action=action, role=role, step=step, expected=expected, **extra)


def writes():
    for ref in ("group", "group-late", "drop"):
        yield item("group", "create", "owner", ref, 201, ref=ref, payload=create(ref))
    yield item("group", "create", "owner", "missing-title", 400, payload=dict(description="No title"))
    for kind in KINDS:
        for role, code in (("outsider", 404), ("anonymous", 401), ("guest", 403)):
            if kind == "group":
                yield item(kind, "create", role, "denied", code, payload=dict(title="Never"))
                yield item(kind, "delete", role, "denied", code, ref="drop")
            else:
                yield item(kind, "promote", role, "denied", code, ref="move")
            yield item(kind, "edit", role, "denied", code, ref=kind, payload=dict(title="Never"))
        yield item(kind, "edit", "owner", "empty", 400, ref=kind, payload={})
        yield item(kind, "edit", "owner", "bad-state", 400, ref=kind, payload=dict(state_event="finish"))
        yield item(kind, "edit", "owner", "close", ref=kind, payload=dict(description="Edited", state_event="close"))
        yield item(kind, "edit", "owner", "reactivate", ref=kind, payload=dict(state_event="activate"))
        yield item(kind, "edit", "owner", "close-late", ref=kind+"-late", payload=dict(state_event="close"))
    yield item("group", "delete", "owner", "delete", 204, ref="drop")
    yield item("group", "delete", "owner", "repeat", 404, ref="drop")
    yield item("project", "promote", "owner", "move", ref="move")
    yield item("project", "promote", "owner", "repeat", 404, ref="move")


def requests(reloaded):
    if not reloaded:
        yield from writes()
    for kind in KINDS:
        late = kind+"-late"
        default = [kind, late] + (["move"] if kind == "group" else [])
        filters = [("dates", {}, default), ("reverse", dict(sort="due_date_desc"), default[::-1]),
                   ("closed", dict(state="closed"), [late]), ("all", dict(state="all"), default),
                   ("contains", dict(containing_date=create(kind)["start_date"]), [kind]),
                   ("search", dict(search="Edited"), [kind]), ("empty", dict(title="Never"), [])]
        if kind == "project":
            filters.append(("inherited", dict(include_ancestors="true"), list(DATES)[:-1]))
        for name, query, visible in filters:
            for page in range(1, len(visible)+2):
                yield item(kind, "list", "reporter", f"{name}-{page}", query=query, visible=visible, page=page)
        yield item(kind, "list", "owner", "invalid", 400, query=dict(state="paused"))
        for role, code in (("outsider", 404), ("anonymous", 401)):
            yield item(kind, "list", role, "denied", code)
            for action in ("show", *CHILDREN):
                yield item(kind, action, role, "denied", code, ref=kind)
        for ref in (kind, late):
            yield item(kind, "show", "reporter", ref, ref=ref, encoded=True)
            for action in CHILDREN:
                yield item(kind, action, "reporter", ref, ref=ref, query={}, page=1,
                           visible=[kind] if ref == kind else [])
        for action in ("show", *CHILDREN):
            yield item(kind, action, "owner", "gone", 404, ref="move" if kind == "project" else "drop")


def digest():
    return ledger.digest(ledger.encode([SCHEMA, [create(ref) for ref in DATES],
                                        list(requests(False)), list(requests(True))]))


def target(req, ids, handles):
    method, path = req["id"].split()
    kind = req["kind"]
    address = quote(PATH if kind == "project" else GROUP, safe="") if req.get("encoded") else str(ids[kind])
    path = "/api/v4" + path.replace(":id", address)
    if ":milestone_id" in path:
        path = path.replace(":milestone_id", str(handles[req["ref"]]["id"]))
    params = dict(req.get("query", {}))
    if "page" in req:
        params.update(page=req["page"], per_page=1)
    return method, path + ("?" + urlencode(params) if params else "")


def schema(row):
    """Apply the pinned milestone.json, including its date-time format requirement."""
    if not isinstance(row, dict):
        return False
    text = {"title", "state", "created_at", "updated_at"}
    required = text | {"id", "iid", "description", "expired", "start_date", "due_date"}
    return (required <= row.keys() <= required | {"web_url", "project_id", "group_id"}
            and all(isinstance(row[k], str) for k in text)
            and all(type(row[k]) is int for k in ("id", "iid"))
            and all(row.get(k) is None or type(row[k]) is int for k in ("project_id", "group_id"))
            and isinstance(row.get("web_url", ""), str)
            and (row["description"] is None or isinstance(row["description"], str))
            and (row["expired"] is None or type(row["expired"]) is bool)
            and all(row[k] is None or reviews.valid_time(row[k]) for k in ("start_date", "due_date")))


def entity(row, req, ref, ids, handles, base):
    if not isinstance(row, dict) or not all(reviews.valid_time(row.get(k)) for k in ("created_at", "updated_at")):
        return False
    initial = req["action"] == "create"
    kind = "group" if ref in ("group", "group-late", "move", "drop") else "project"
    record = create(ref)
    if not initial and ref in KINDS:
        record["description"] = "Edited"
    closed = not initial and (ref.endswith("-late") or req["step"] == "close")
    record.update(state="closed" if closed else "active", expired=False,
                  created_at=row["created_at"], updated_at=row["updated_at"])
    record[kind+"_id"] = ids[kind]
    if ref == "move":
        if not reviews.number(row.get("id")) or not reviews.number(row.get("iid")):
            return False
        if any(row["id"] == handles[k]["id"] for k in DATES):
            return False
        if any(row["iid"] == handles[k]["iid"] for k in ("group", "group-late")):
            return False
        record.update(handles.get("promoted", dict(id=row["id"], iid=row["iid"])))
    else:
        record.update(handles[ref])
    path = "groups/"+GROUP if kind == "group" else PATH
    record["web_url"] = f"{base}/{path}/-/milestones/{record['iid']}"
    matches = ledger.encode(row) == ledger.encode(record)
    if ref == "move" and matches:
        handles.setdefault("promoted", dict(id=row["id"], iid=row["iid"]))
    return matches


def linked(rows, req, ids, handles, base):
    if not isinstance(rows, list) or len(rows) != len(req["visible"]):
        return False
    if not rows:
        return True
    row = rows[0]
    kind, action = req["kind"], req["action"]
    expected = handles[(kind, action)]
    return (isinstance(row, dict) and not git_content.errors(row, expected)
            and entity(row.get("milestone"), req, kind, ids, handles, base))


def valid(req, raw, ids, handles, base):
    expected = req["expected"]
    if expected == 204:
        return raw == b"", None
    try:
        body = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if expected in (200, 201) and req["action"] in ("list", "show", "create", "edit") else None
    if expected >= 400:
        key = "error" if expected == 400 else "message"
        ok = isinstance(body, dict) and body.keys() == {key} and isinstance(body[key], str) and bool(body[key])
        if expected == 400:
            field = {"empty": "title", "invalid": "state", "bad-state": "state_event", "missing-title": "title"}
            ok = ok and field[req["step"]] in body[key]
        return ok, None
    if req["action"] == "promote":
        return type(body) is int and body == 200, None
    if req["action"] in CHILDREN:
        return linked(body, req, ids, handles, base), None
    if req["action"] == "list":
        refs = req["visible"][req["page"]-1:req["page"]]
        if not isinstance(body, list):
            return False, False
        rows = body
    else:
        rows, refs = [body], [req["ref"]]
    ok = len(rows) == len(refs) and all(entity(row, req, ref, ids, handles, base)
                                         for row, ref in zip(rows, refs, strict=True))
    return ok, all(map(schema, rows))


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = (status == req["expected"] and status in (200, 201)
               and req["action"] in ("list", "show", "create", "edit"))
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "unexpected milestone schema result")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def remember(handles, ref, raw):
    row = ledger.decode(raw)
    ledger.require(isinstance(row, dict) and reviews.number(row.get("id")) and reviews.number(row.get("iid"))
                   and ref not in handles and all(row["id"] != handles[k]["id"] for k in DATES if k in handles),
                   "invalid milestone identity")
    handles[ref] = {k: row[k] for k in ("id", "iid")}


def children(origin, token, ids, handles, kind):
    root = f"/api/v4/projects/{ids['project']}/"

    def post(path, payload):
        status, _, raw = exchange(origin, token, "POST", root+path, payload)
        ledger.require(status == 201, "linked work setup: "+path)
        return ledger.decode(raw)

    branch = "plan-"+kind
    post("repository/files/"+branch+".txt", dict(branch=branch, start_branch="main", content=kind,
                                                  commit_message="Plan fixture [skip ci]"))
    for action in CHILDREN:
        payload = dict(title=kind+" "+action, milestone_id=handles[kind]["id"])
        if action == "merge_requests":
            payload.update(source_branch=branch, target_branch="main")
        row = post(action, payload)
        ledger.require(reviews.number(row.get("id")) and reviews.number(row.get("iid")), "missing work identity")
        handles[kind, action] = dict(id=row["id"], iid=row["iid"], project_id=ids["project"],
                                     title=payload["title"], state="opened")


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    rows, snapshots = [], []
    if not reloaded:
        for ref in ("project", "project-late", "move"):
            status, _, raw = exchange(origin, credentials["owner"], "POST",
                                      f"/api/v4/projects/{ids['project']}/milestones", create(ref))
            ledger.require(status == 201, "project milestone setup")
            remember(handles, ref, raw)
        children(origin, credentials["owner"], ids, handles, "project")
    for req in requests(reloaded):
        method, path = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        if req["action"] == "create" and req["expected"] == 201:
            ledger.require(status == 201, "group milestone setup")
            remember(handles, req["ref"], raw)
            if req["ref"] == "group":
                children(origin, credentials["owner"], ids, handles, "group")
        mime = "" if req["expected"] == 204 else "application/json"
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(req, raw, ids, handles, origin.base)
        fields = pagination(req, headers, origin.base, path, ids)
        rows.append(project(req, status, media == mime, fields, body, checked if status == req["expected"] else None))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))):]
