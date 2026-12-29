"""T02. Private CE boards with ordered label lists and independent readbacks."""
import re
from urllib.parse import quote, urlencode

import ledger
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection
import reviews

MODE = "single_engine_boards"
FIXTURE = "private-group-boards"
STATE = "reordered-label-lists"
GROUP = "t02-boards"
GUEST = "boardguest"
PUBLIC_SSH = "2222"
PATH = GROUP + "/sample"
ACTIONS = dict(list="GET ", show="GET /:board_id", edit="PUT /:board_id",
               columns="GET /:board_id/lists", column="GET /:board_id/lists/:list_id",
               add="POST /:board_id/lists", move="PUT /:board_id/lists/:list_id",
               remove="DELETE /:board_id/lists/:list_id")
KINDS = {"group": ACTIONS, "project": dict(ACTIONS, create="POST ", delete="DELETE /:board_id")}
COLORS = dict(red="#aa0000", blue="#0000aa", green="#00aa00")
FINAL = ["green", "blue"]
SCHEMA = "a3a413e3681dcdd5080534d54dd5e19bc9e9dfea88f5ffc2a771c5c4ea750283"
SOURCES = {
    "lib/api/boards.rb": {13: "before { authenticate!", 25: "segment ':id/boards'", 36: "get '/'",
        50: "get '/:board_id'", 64: "post '/'", 80: "put '/:board_id'", 95: "delete '/:board_id'",
        105: "segment ':id/boards/:board_id'", 116: "get '/lists'", 130: "get '/lists/:list_id'",
        144: "post '/lists'", 160: "put '/lists/:list_id'", 177: 'delete "/lists/:list_id"'},
    "lib/api/group_boards.rb": {13: "before { authenticate!", 25: "segment ':id/boards'", 36: "get '/'",
        50: "get '/:board_id'", 65: "put '/:board_id'", 75: "segment ':id/boards/:board_id'",
        86: "get '/lists'", 100: "get '/lists/:list_id'", 114: "post '/lists'", 130: "put '/lists/:list_id'",
        148: 'delete "/lists/:list_id"'},
    "lib/api/boards_responses.rb": {14: "forbidden! unless board_parent.multiple_issue_boards_available?",
        62: "render_api_error!", 87: "requires :label_id", 92: "optional :hide_backlog_list"},
    "lib/api/helpers.rb": {764: "render_structured_api_error!({ 'message' => message }, status)"},
    "spec/requests/api/boards_spec.rb": {52: "expect(json_response['error']).to eq('name is missing')"},
    "app/models/board.rb": {10: "has_many :destroyable_lists, -> { destroyable.ordered }"},
}
SEED_GROUP = "mutation($input:CreateBoardInput!){createBoard(input:$input){board{id} errors}}"


def check_ce(repo):
    for path, lines in SOURCES.items():
        body = rest.git_blob(repo, ledger.CE, path).decode().splitlines()
        ledger.require(all(body[n-1].strip().startswith(prefix) for n, prefix in lines.items()), "changed CE board API")
    raw = rest.git_blob(repo, ledger.CE, "spec/fixtures/api/schemas/public_api/v4/board.json")
    ledger.require(ledger.digest(raw) == SCHEMA, "changed CE board schema")


def route(kind, action):
    verb, suffix = KINDS[kind][action].split(" ")
    return f"{verb} /{kind}s/:id/boards{suffix}"


ROUTES = {route(k, a): f"board.{k}.{a}" for k in KINDS for a in KINDS[k]}


def label(ref):
    return dict(name="Column " + ref, color=COLORS[ref], description="Board " + ref)


def item(kind, action, role, step, expected=200, **extras):
    return dict(id=route(kind, action), kind=kind, action=action, role=role, step=step, expected=expected, **extras)


def writes():
    for ref in ("project", "later", "drop"):
        yield item("project", "create", "owner", ref, 201, board=ref, payload=dict(name="Original " + ref))
    yield item("project", "create", "owner", "missing-name", 400, payload={}, field="name")
    yield item("project", "create", "guest", "denied", 403, payload=dict(name="Denied"))
    yield item("project", "delete", "guest", "denied", 403, board="drop")
    yield item("project", "delete", "owner", "removed", 204, board="drop")
    yield item("project", "delete", "owner", "repeat", 404, board="drop")
    for kind in KINDS:
        yield item(kind, "edit", "owner", "rename", payload=dict(name="Adjusted " + kind, hide_backlog_list=True))
        yield item(kind, "edit", "guest", "denied", 403, payload=dict(name="Denied"))
        yield item(kind, "add", "owner", "empty", 400, payload={}, field="label_id")
        yield item(kind, "add", "guest", "denied", 403, ref="red")
        for position, ref in enumerate(COLORS):
            yield item(kind, "add", "owner", ref, 201, ref=ref, position=position)
        yield item(kind, "add", "owner", "duplicate", 400, ref="blue", field="label")
        yield item(kind, "move", "owner", "empty", 400, ref="green", payload={}, field="position")
        yield item(kind, "move", "guest", "denied", 403, ref="blue", payload=dict(position=0))
        yield item(kind, "move", "owner", "first", ref="green", payload=dict(position=0), position=0)
        yield item(kind, "remove", "guest", "denied", 403, ref="red")
        yield item(kind, "remove", "owner", "removed", 204, ref="red")
        yield item(kind, "remove", "owner", "repeat", 404, ref="red")


def requests(reloaded):
    if not reloaded:
        for req in writes():
            yield req
            if req["role"] == "guest":
                yield dict(req, role="anonymous", expected=401)
                yield dict(req, role="outsider", expected=404)
    for kind in KINDS:
        for role in ("owner", "reporter", "guest", "outsider", "anonymous"):
            denied = {"anonymous": 401, "outsider": 404}.get(role)
            for action, visible in (("list", [kind] if kind == "group" else [kind, "later"]), ("columns", FINAL)):
                if denied:
                    yield item(kind, action, role, "denied", denied)
                else:
                    for page in range(1, len(visible)+2):
                        yield item(kind, action, role, f"page-{page}", page=page, visible=visible)
            yield item(kind, "show", role, "current", denied or 200, encoded=True)
            for position, ref in enumerate(FINAL):
                yield item(kind, "column", role, ref, denied or 200, ref=ref, position=position, encoded=True)
        yield item(kind, "column", "owner", "removed", 404, ref="red")
        yield item(kind, "column", "owner", "unrelated", 404, ref="blue", foreign=True)
        yield item(kind, "show", "owner", "unrelated", 404, board="project" if kind == "group" else "group")
    yield item("project", "show", "reporter", "second", board="later", encoded=True)
    yield item("project", "show", "reporter", "removed", 404, board="drop")


def digest():
    return ledger.digest(ledger.encode([SCHEMA, SEED_GROUP, PUBLIC_SSH, [label(k) for k in COLORS],
                                        list(requests(False)), list(requests(True))]))


def target(req, ids, handles):
    method, path = req["id"].split()
    kind = req["kind"]
    address = quote(PATH if kind == "project" else GROUP, safe="") if req.get("encoded") else str(ids[kind])
    path = "/api/v4" + path.replace(":id", address)
    if ":board_id" in path:
        path = path.replace(":board_id", str(handles[req.get("board", kind)]))
    if ":list_id" in path:
        parent = ("project" if kind == "group" else "group") if req.get("foreign") else kind
        path = path.replace(":list_id", str(handles[parent, "list", req["ref"]]))
    if "page" in req:
        path += "?" + urlencode(dict(page=req["page"], per_page=1))
    return method, path


def project_schema(row):
    if row is None:
        return True
    text = {"name", "path", "path_with_namespace", "name_with_namespace", "web_url", "ssh_url_to_repo",
            "http_url_to_repo"}
    nullable = {"avatar_url", "description", "default_branch"}
    required = text | nullable | {"id", "tag_list", "topics", "star_count", "forks_count", "created_at",
                                  "last_activity_at"}
    return (isinstance(row, dict) and required <= row.keys() <= required | {"readme_url", "visibility", "namespace"}
            and all(isinstance(row[k], str) for k in text) and isinstance(row.get("visibility", ""), str)
            and all(row.get(k) is None or isinstance(row[k], str) for k in nullable | {"readme_url"})
            and all(type(row[k]) is int for k in ("id", "star_count", "forks_count"))
            and all(isinstance(row[k], list) for k in ("tag_list", "topics"))
            and all(reviews.valid_time(row[k]) for k in ("created_at", "last_activity_at"))
            and isinstance(row.get("namespace", {}), dict))


def column_schema(row):
    required = {"id", "label", "position"}
    if (not isinstance(row, dict) or not required <= row.keys() <= required | {
            "max_issue_count", "max_issue_weight", "limit_metric"}):
        return False
    data = row["label"]
    return (type(row["id"]) is int and (row["position"] is None or type(row["position"]) is int)
            and all(type(row.get(k, 0)) is int for k in ("max_issue_count", "max_issue_weight"))
            and (row.get("limit_metric") is None or isinstance(row["limit_metric"], str))
            and (data is None or (isinstance(data, dict) and {"id", "color", "description", "name"} <= data.keys()
                 and type(data["id"]) is int and isinstance(data["name"], str) and isinstance(data["color"], str)
                 and re.search(r"#([a-fA-F0-9]{6}|[a-fA-F0-9]{3})", data["color"]) is not None
                 and (data["description"] is None or isinstance(data["description"], str)))))


def board_schema(row):
    return (isinstance(row, dict) and {"id", "lists", "project"} <= row.keys() and type(row["id"]) is int
            and project_schema(row["project"]) and isinstance(row["lists"], list) and all(map(column_schema, row["lists"])))


def matches(row, fields):
    return isinstance(row, dict) and all(k in row and ledger.encode(row[k]) == ledger.encode(v) for k, v in fields.items())


def column(row, kind, ref, position, handles):
    return (matches(row, dict(id=handles[kind, "list", ref], position=position))
            and matches(row.get("label"), dict(id=handles[kind, "label", ref], **label(ref))))


def board(row, req, ref, ids, handles, base):
    changed = ref in KINDS and req["action"] != "create"
    kind = req["kind"]
    name = ("Adjusted " if changed else "Original ") + ref
    if not matches(row, dict(id=handles[ref], name=name, hide_backlog_list=changed, hide_closed_list=False)):
        return False
    if kind == "group":
        if "project" not in row or row["project"] is not None:
            return False
    elif not matches(row.get("project"), dict(id=ids["project"], name="sample", path="sample",
                                              path_with_namespace=PATH, web_url=base+"/"+PATH,
                                              http_url_to_repo=base+"/"+PATH+".git",
                                              ssh_url_to_repo=f"ssh://git@127.0.0.1:{PUBLIC_SSH}/{PATH}.git")):
        return False
    refs = FINAL if changed and req["action"] != "edit" else []
    lists = row.get("lists")
    return (isinstance(lists, list) and len(lists) == len(refs)
            and all(column(lists[i], kind, key, i, handles) for i, key in enumerate(refs)))


def valid(req, raw, ids, handles, base):
    status = req["expected"]
    if status == 204:
        return raw == b"", None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if status < 400 else None
    if status >= 400:
        if req["step"] == "duplicate":
            expected = {"message": {"error": "Label has already been taken"}}
            return ledger.encode(data) == ledger.encode(expected), None
        if req["step"] == "missing-name":
            return data == {"error": "name is missing"}, None
        key = "error" if status == 400 else "message"
        ok = isinstance(data, dict) and data.keys() == {key} and isinstance(data[key], str) and bool(data[key].strip())
        return ok and req.get("field", "") in data[key].lower(), None
    action, kind = req["action"], req["kind"]
    if action in ("list", "columns"):
        if not isinstance(data, list):
            return False, False
        refs = req["visible"][req["page"]-1:req["page"]]
        rows = data
    else:
        rows, refs = [data], [req.get("ref", req.get("board", kind))]
    is_column = action in ("columns", "column", "add", "move")
    schema_ok = all(map(column_schema if is_column else board_schema, rows))
    if len(rows) != len(refs):
        return False, schema_ok
    if is_column:
        position = req["page"]-1 if action == "columns" else req["position"]
        return all(column(r, kind, key, position, handles) for r, key in zip(rows, refs, strict=True)), schema_ok
    return all(board(r, req, key, ids, handles, base) for r, key in zip(rows, refs, strict=True)), schema_ok


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] and status in (200, 201)
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "unexpected board schema result")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def route_gaps(links):
    """Keep failures on individual role cases visible when summarizing a route."""
    gaps = {}
    for row in links:
        if row["differences"]:
            cases = gaps.setdefault(row["route"], {}).setdefault(row["phase"], {})
            cases.setdefault(row["case_id"], []).append(row["step"])
    return gaps


def remember(handles, key, ident):
    def family(name):
        return name[1] if isinstance(name, tuple) else "board"
    ledger.require(type(ident) is int and ident > 0 and key not in handles
                   and not any(family(k) == family(key) and value == ident for k, value in handles.items()),
                   "invalid or repeated board fixture ID")
    handles[key] = ident


def seed(origin, token, ids, handles):
    payload = dict(query=SEED_GROUP, variables=dict(input=dict(groupPath=GROUP, name="Original group")))
    status, _, raw = exchange(origin, token, "POST", "/api/graphql", payload)
    data = ledger.decode(raw)
    ledger.require(status == 200 and not data.get("errors"), "group board bootstrap")
    result = data["data"]["createBoard"]
    gid = result["board"]["id"]
    ledger.require(result["errors"] == [] and re.fullmatch(r"gid://gitlab/Board/[1-9][0-9]*", gid),
                   "group board identity")
    remember(handles, "group", int(gid.rsplit("/", 1)[1]))
    for kind in KINDS:
        for ref in COLORS:
            path = f"/api/v4/{kind}s/{ids[kind]}/labels"
            status, _, raw = exchange(origin, token, "POST", path, label(ref))
            row = ledger.decode(raw)
            ledger.require(status == 201 and matches(row, label(ref)), "board label fixture")
            remember(handles, (kind, "label", ref), row["id"])


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    if not reloaded:
        seed(origin, credentials["owner"], ids, handles)
    rows, snapshots = [], []
    for req in requests(reloaded):
        method, path = target(req, ids, handles)
        kind, action = req["kind"], req["action"]
        payload = req.get("payload")
        if action == "add" and "ref" in req:
            payload = dict(label_id=handles[kind, "label", req["ref"]])
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, payload)
        if req["expected"] == 201:
            ledger.require(status == 201, "board fixture write")
            key = req["board"] if action == "create" else (kind, "list", req["ref"])
            remember(handles, key, ledger.decode(raw)["id"])
        mime = "" if req["expected"] == 204 else "application/json"
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(req, raw, ids, handles, origin.base)
        query = dict(board_id=str(handles[kind])) if action == "columns" else {}
        fields = resource_pagination(dict(req, query=query), headers, origin.base, path, ids)
        rows.append(project(req, status, media == mime, fields, body, checked if status == req["expected"] else None))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))):]


def existing(row):
    """Recognize only the reviewed W04 private planning bindings, never replace them."""
    if row["fixture"] is None:
        return False
    reviewed = {
        "show": ["w04.board.denied"],
        "columns": ["w04.board.after", "w04.board.before", "w04.initial.verify.columns", "w04.restart.verify.columns"],
        "create": ["w04.board.create"],
        "add": ["w04.column.Blue", "w04.column.Red", "w04.column.invalid"],
        "move": ["w04.board.move"],
    }
    routes = {route("project", key): names for key, names in reviewed.items()}
    role = "outsider" if row["id"] == route("project", "show") else "owner"
    ledger.require(row["id"] in routes and matches(row, dict(
        kind="rest", domain="W04", suite="T02", route_catalog=rest.CAPTURE, disposition="required",
        exclusion=None, required_legs=list(ledger.LEGS), clients=["rest-v4"], fixture="two-projects",
        data_states=["private-planning"], roles=[role], scenario_ids=routes[row["id"]])), "changed W04 binding")
    return True


def partition(cases, links, preserved):
    """Additional fixture observations stay outside the one-fixture-per-key profile."""
    extra = [row for row in links if row["route"] in preserved]
    mapped = [row for row in links if row["route"] not in preserved]
    names = {row["case_id"] for row in extra}
    active = [case for case in cases if case["case_id"] not in names]
    other = [case for case in cases if case["case_id"] in names]
    ledger.require({row["route"] for row in extra} == preserved.keys()
                   and {row["case_id"] for row in mapped} == {case["case_id"] for case in active}
                   and len(other) == len(names), "ambiguous additional board case")
    return active, mapped, dict(previous=preserved, cases=other, selectors=extra)
