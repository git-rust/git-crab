"""T02. The CE work item list is available even when experimental writes and details are gated."""
import re
from urllib.parse import quote, urlencode

import ledger
import rest
from rest_branches import links
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-work"
PATH = GROUP + "/sample"
MODE = "single_engine_work_item_gate"
FIXTURE = "private-work-items"
STATE = "default-off-live-list"
MOUNTS = ("projects", "groups", "namespaces")
ROLES = ("owner", "reporter", "outsider", "anonymous")
TITLES = ("Same title", "Middle", "Same title")
TEXT = "Work item discussion"
ROOT = "/:id/-/work_items"
ONE = "/:work_item_iid"
THREAD = "/discussions/:discussion_id"
NOTE = "/notes/:note_id"
SOURCES = ("award_emoji", "children", "closing_merge_requests", "current_user_todos",
           "discussions", "email_participants", "linked_items", "linked_resources", "notes",
           "related_branches", "related_merge_requests")
DETAILS = {**{field: "/" + field for field in SOURCES},
           "thread": THREAD, "replies": THREAD + "/notes", "reply": THREAD + NOTE,
           "note": NOTE, "show": ""}
WRITES = {
    "create": ("POST", "", dict(title="Unexpected write", work_item_type_name="Issue")),
    "edit": ("PATCH", ONE, dict(title="Unexpected edit")),
    "attach": ("POST", ONE + "/children/:child_id", None),
    "reorder": ("PUT", ONE + "/children/:child_id", dict(move_after_id=":sibling")),
    "detach": ("DELETE", ONE + "/children/:child_id", None),
    "add-note": ("POST", ONE + "/notes", dict(body="note")),
    "edit-note": ("PUT", ONE + NOTE, dict(body="edited")),
    "new-thread": ("POST", ONE + "/discussions", dict(body="discussion")),
    "resolve": ("PUT", ONE + THREAD, dict(resolved=True)),
    "respond": ("POST", ONE + THREAD + "/notes", dict(body="reply")),
    "edit-reply": ("PUT", ONE + THREAD + NOTE, dict(body="edited reply")),
    "remove-reply": ("DELETE", ONE + THREAD + NOTE, None),
    "remove-note": ("DELETE", ONE + NOTE, None),
    "remove": ("DELETE", ONE, None),
}
ACTIONS = {**WRITES, "list": ("GET", "", None),
           **{name: ("GET", ONE + path, None) for name, path in DETAILS.items()}}
FILES = ("config/feature_flags/wip/work_item_rest_api.yml", "lib/api/work_items.rb",
         "lib/api/helpers.rb", "lib/api/helpers/work_items/authorization.rb",
         "lib/api/helpers/work_items/list_params.rb", "lib/api/helpers/work_items/cursor_pagination.rb",
         "lib/api/helpers/work_items/rendering.rb", "lib/gitlab/pagination/keyset/header_builder.rb",
         "lib/api/work_items/list.rb", "spec/requests/api/work_items_spec.rb",
         "spec/support/shared_examples/requests/api/work_items/cursor_pagination_shared_examples.rb")
GATED = (*SOURCES, "create", "delete", "discussion_notes", "show", "update")
SOURCE_DIGEST = "60bd100b3ae18c02b17cf5e2c632e13ea245a5d883caf8c38a10ddafd732d592"


def source_digest(repo):
    paths = [*FILES, *(f"lib/api/work_items/{key}.rb" for key in GATED),
             *(f"spec/requests/api/work_items/{key}_spec.rb" for key in GATED if key != "show")]
    blobs = {path: rest.git_blob(repo, ledger.CE, path) for path in paths}
    ledger.require(b"default_enabled: false" in blobs[FILES[0]].splitlines(), "work item flag changed")
    for key in GATED:
        source = blobs[f"lib/api/work_items/{key}.rb"]
        ledger.require(b"before { authenticate! }\n      before { check_work_item_rest_api_feature_flag! }" in source,
                       "different authentication order")
    ledger.require(b"before { check_work_item_rest_api_feature_flag! }" not in blobs["lib/api/work_items/list.rb"],
                   "unexpected work item list gate")
    return ledger.digest(ledger.encode({key: ledger.digest(raw) for key, raw in blobs.items()}))


def check_ce(repo):
    ledger.require(source_digest(repo) == SOURCE_DIGEST, "changed work item API")


def route(mount, action):
    method, suffix, _ = ACTIONS[action]
    return f"{method} /{mount}{ROOT}{suffix}"


ROUTES = {route(m, a): f"work-items.{m}.{a.replace('_', '-')}" for m in MOUNTS for a in ACTIONS}
DOMAINS = {key: ("W05" if key.endswith("_merge_requests") else "W04") for key in ROUTES}
PAGES = dict(all=100, first=2, next=2, back=2, empty=1, malformed=1, offset=1, zero=0, large=101)
FAILURES = dict(malformed=400, offset=405, zero=400, large=400)


def listing(mount, role, step):
    query = dict(per_page=PAGES[step], order_by="created_at", sort="asc")
    if mount == "groups":
        query["include_descendants"] = "true"
    if step == "malformed":
        query["cursor"] = "!"
    if step == "offset":
        query["pagination"] = "offset"
    if step == "empty":
        query["state"] = "closed"
    status = 404 if role in ("outsider", "anonymous") else FAILURES.get(step, 200)
    return dict(id=route(mount, "list"), mount=mount, role=role, action="list", step=step,
                query=query, expected=status)


def requests(reloaded):
    # Re-run only reads. The later lists also detect any unexpected writes.
    for actions in ((DETAILS,) if reloaded else (WRITES, DETAILS)):
        for mount in MOUNTS:
            for role in ROLES:
                for action in actions:
                    yield dict(id=route(mount, action), mount=mount, role=role, action=action, step="flag",
                               expected=401 if role == "anonymous" else 404)
                if actions is DETAILS:
                    for step in (PAGES if role in ("owner", "reporter") else ("all",)):
                        yield listing(mount, role, step)


def digest():
    return ledger.digest(ledger.encode([SOURCE_DIGEST, PATH, TITLES, TEXT, ACTIONS, DOMAINS, list(requests(False))]))


def identifier(req, ids):
    mount = req["mount"]
    if mount == "namespaces" or req["role"] == "reporter":
        return GROUP if mount == "groups" else PATH
    return str(ids[mount.removesuffix("s")])


def target(req, ids, handles, cursor=None):
    rows = handles["rows"]
    variables = dict(id=identifier(req, ids), work_item_iid=rows[0]["iid"], child_id=rows[1]["id"],
                     note_id=handles["note_id"], discussion_id=handles["discussion_id"])
    path = "/api/v4" + req["id"].partition(" ")[2]
    for key, value in variables.items():
        path = path.replace(":" + key, quote(str(value), safe=""))
    ledger.require(":" not in path, "unresolved work item")
    query = req.get("query", {}).copy()
    if req["step"] in ("next", "back"):
        ledger.require(opaque(cursor), "missing work item cursor")
        query["cursor"] = cursor
    return path + ("?" + urlencode(query) if query else "")


def opaque(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,1024}={0,2}", value) is not None and len(value) <= 1024


def positive(value):
    return type(value) is int and value > 0


def shape(row):
    return (isinstance(row, dict) and row.keys() == {"id", "iid", "global_id", "title"}
            and positive(row["id"]) and positive(row["iid"]) and isinstance(row["title"], str)
            and isinstance(row["global_id"], str))


def valid(req, raw, handles):
    code, step = req["expected"], req["step"]
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if code == 200 else None
    if step == "flag":
        return data == dict(message="401 Unauthorized" if code == 401 else "404 Not Found"), None
    if code == 404:
        name = req["mount"].removesuffix("s").title()
        return data == dict(message=f"404 {name} Not Found"), None
    if step == "offset":
        return data == dict(error="Explicitly setting offset pagination is not supported."), None
    if step == "malformed":
        return data == dict(error="cursor cannot be decoded"), None
    if step in ("zero", "large"):
        return (isinstance(data, dict) and data.keys() == {"error"} and isinstance(data["error"], str)
                and data["error"].startswith("per_page ")), None
    rows = handles["rows"]
    expected = dict(all=rows, first=rows[:2], next=rows[2:], back=rows[:2], empty=[])[step]
    return ledger.encode(data) == ledger.encode(expected), isinstance(data, list) and all(shape(r) for r in data)


def pagination(req, headers, base, path, ids):
    got = {k: v for k, v in headers.items() if k != "content-type"}
    expected = {}
    if req["step"] in ("first", "back", "next"):
        backwards = req["step"] == "next"
        field = "x-prev-cursor" if backwards else "x-next-cursor"
        value = got.get(field)
        expected[field] = value if opaque(value) else False
        if not backwards:
            query = {k: str(v) for k, v in req["query"].items()}
            query.update(id=identifier(req, ids), pagination="keyset", cursor=value)
            if req["mount"] != "projects":
                query["include_archived"] = "false"
            expected["link"] = {"next": query}
            got["link"] = links(got.get("link"), base, path.partition("?")[0])
    return sorted(k for k in expected.keys() | got.keys() if k not in expected or got.get(k) != expected[k])


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body, cursors=True)
    ledger.require(type(schema_ok) is bool if status == req["expected"] == 200 else schema_ok is None,
                   "invalid work item projection")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def issue_api(origin, token, ids, suffix="", payload=None):
    path = f"/api/v4/projects/{ids['project']}/issues" + suffix
    status, headers, raw = exchange(origin, token, "POST" if payload else "GET", path, payload)
    ledger.require(status == (201 if payload else 200) and
                   headers.get("content-type", "").split(";")[0] == "application/json", "missing issue prerequisite")
    return ledger.decode(raw)


def seed(origin, token, ids, handles):
    rows = []
    for title in TITLES:
        issue = issue_api(origin, token, ids, payload=dict(title=title))
        ledger.require(positive(issue["id"]) and positive(issue["iid"]) and issue["title"] == title
                       and issue["project_id"] == ids["project"], "invalid issue seed")
        rows.append(dict(id=issue["id"], iid=issue["iid"], title=title,
                         global_id=f"gid://gitlab/WorkItem/{issue['id']}"))
    ledger.require(len({r["id"] for r in rows}) == len({r["iid"] for r in rows}) == 3, "reused issue")
    thread = issue_api(origin, token, ids, f"/{rows[0]['iid']}/discussions", dict(body=TEXT))
    note, = thread["notes"]
    ledger.require(re.fullmatch("[0-9a-f]{40}", thread["id"]) and positive(note["id"]) and note["body"] == TEXT,
                   "invalid discussion seed")
    handles.update(rows=rows, discussion_id=thread["id"], note_id=note["id"])


def check_fixture(origin, token, ids, handles):
    rows = handles["rows"]
    actual = issue_api(origin, token, ids, "?state=all&per_page=100")
    expected = {(row["id"], row["iid"], row["title"], "opened") for row in rows}
    ledger.require(len(actual) == len(rows) and expected == {
        (r["id"], r["iid"], r["title"], r["state"]) for r in actual}, "changed issue fixture")
    threads = issue_api(origin, token, ids, f"/{rows[0]['iid']}/discussions")
    ledger.require(len(threads) == 1 and threads[0]["id"] == handles["discussion_id"]
                   and len(threads[0]["notes"]) == 1 and threads[0]["notes"][0]["id"] == handles["note_id"]
                   and threads[0]["notes"][0]["body"] == TEXT, "changed work item discussion")


def read(origin, credentials, _commit, _pid, *, ids, handles):
    restart = bool(handles)
    if not restart:
        seed(origin, credentials["owner"], ids, handles)
    check_fixture(origin, credentials["owner"], ids, handles)
    rows, snapshots, cursors = [], [], {}
    for req in requests(restart):
        key = req["mount"], req["role"]
        path = target(req, ids, handles, cursors.get(key))
        method, _, payload = ACTIONS[req["action"]]
        if req["action"] == "reorder":
            payload = dict(move_after_id=handles["rows"][2]["id"])
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, payload, cursors=True)
        if req["step"] in ("first", "next"):
            # Never follow a server-supplied URL. Rebuild the next local request with the cursor only.
            field = "x-next-cursor" if req["step"] == "first" else "x-prev-cursor"
            cursors[key] = headers.get(field)
        media = headers.get("content-type", "").split(";")[0] == "application/json"
        body, shape_ok = valid(req, raw, handles)
        gaps = pagination(req, headers, origin.base, path, ids)
        rows.append(project(req, status, media, gaps, body, shape_ok if status == req["expected"] else None))
        if method == "GET":
            snapshots.append([status, headers, ledger.digest(raw)])
    check_fixture(origin, credentials["owner"], ids, handles)
    return rows, snapshots
