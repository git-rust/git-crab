"""Private commit, issue and merge request threads with independent note readback."""
import re
from urllib.parse import quote

import ledger
import oracle
import rest
import rest_issuable_awards as parents
import rest_snippet_notes as common
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange
from rest_snippets import ROLES, USERS

GROUP, PATH = parents.GROUP, parents.PATH
MODE = "single_engine_discussions"
FIXTURE = "private-discussions"
STATE = "thread-resolved-and-reopened"
KINDS = {"commits": "Commit", **parents.KINDS}
AUTHOR = dict(root="owner", spare="reporter", reply="reporter", trash="owner")
FLAT = dict(first="owner", second="reporter")
PINS = {
    key: common.PINS[key] for key in (
        "lib/gitlab/pagination/offset_header_builder.rb", "lib/gitlab/pagination/offset_pagination.rb",
        "app/models/concerns/noteable.rb", "lib/api/discussions.rb", "lib/api/notes.rb",
        "lib/api/helpers/notes_helpers.rb", "lib/api/entities/discussion.rb", "lib/api/entities/note.rb",
        "spec/requests/api/discussions_spec.rb",
    )
}
PINS.update({
    **{key: parents.PINS[key] for key in ("lib/api/api.rb", "lib/api/helpers.rb", "app/policies/note_policy.rb",
                                         "lib/api/entities/user_basic.rb")},
    "lib/api/helpers/discussions_helpers.rb": "299c0ec9dc8d4511f0dda508db8586c2c1351cc18f30ed40b48620e0837680d2",
    "lib/api/commits.rb": "e4ca23712471509d1c73f625c79ae0acfba0085903a87a7d64a61630145a63da",
    "lib/api/entities/commit_note.rb": "f51d378202b0f86a44e1b3c49b2fccec0f7530e9be2b566d4092cbc265242dd3",
    "app/models/concerns/resolvable_note.rb": "da58fc260bd5c4729fd6d2aba1bcb726b822529f9c175aa5bebea1fb97fadd0c",
    "app/models/concerns/resolvable_discussion.rb": "7ea8c25cf93a6d2ad45814944f2d082d5a9a84fbcf62532386124c3a872a238a",
    "app/models/discussion_note.rb": "927ad0f1956096e08da18d1361e53bdabc9ff703902591cb3bf85c5c52e9c237",
    "app/models/note.rb": "595b293f50f5f3a69c7e4c80b23aff02d7d7e31bac79b4b12f0239a15f24099d",
    "app/models/discussion.rb": "b3121adb23af7eadbba5e66365d3a7ee3f1208023361f72f50610de3874b2833",
    "spec/support/shared_examples/requests/api/discussions_shared_examples.rb": "97900ada7b1b248b61eafde121b09516c3b06e0eae3a447ed7539a0948dd8a09",
    "spec/support/shared_examples/requests/api/resolvable_discussions_shared_examples.rb": "12906495615e23494ae83fe30e4f059eb51698cfa58e19e855363358634adcf0",
    "spec/requests/api/commits_spec.rb": "17e99ba930329b92271513629139b9b1da719c335fa9843cb25a232fc4f8aa64",
    "spec/fixtures/api/schemas/public_api/v4/commit_note.json": "372f89a2990e1f58f4107ea70d0a7c25264e7508572f2f0035c964cf813dad13",
    "spec/fixtures/api/schemas/public_api/v4/user/basic.json": "333cb546e302e732670430c307a5c2e8babb0ec59f486486a619a073c3e95675",
})


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed discussion source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {274: "Commits", 432: "Discussions", 439: "Notes"}
            ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                           "missing CE discussion route group")


def route(kind, action):
    if action == "comment":
        return "POST /projects/:id/repository/commits/:sha/comments"
    prefix = "repository/commits" if kind == "commits" else kind
    path = f"/projects/:id/{prefix}/:noteable_id/discussions"
    if action not in ("list", "create"):
        path += "/:discussion_id"
    if action in ("notes", "reply", "note", "edit", "delete"):
        path += "/notes"
    if action in ("note", "edit", "delete"):
        path += "/:note_id"
    verb = dict(create="POST", reply="POST", edit="PUT", resolve="PUT", delete="DELETE").get(action, "GET")
    return verb + " " + path


# Existing MR discussion selectors own thread creation, replies and detail.
# Only the four previously unassigned MR note operations receive new cases.
ACTIONS = ("notes", "note", "edit", "delete")
THREAD = ACTIONS + ("list", "show", "create", "reply")
ROUTES = {route(kind, action): f"discussion.{kind}.{action}"
          for kind, actions in (("commits", THREAD + ("comment",)), ("issues", THREAD + ("resolve",)),
                                ("merge_requests", ACTIONS)) for action in actions}
DOMAINS = {key: ("W03" if "/commits/" in key else "W04" if "/issues/" in key else "W05") for key in ROUTES}


def item(kind, action, step, ref="root", expected=200, role="owner", **args):
    if expected in (401, 403, 404):
        missing = dict(show="404 Discussion Not Found", reply="404 Discussion Not Found", notes="404 Notes Not Found")
        message = "404 Project Not Found" if step == "denied" else missing.get(action, "404 Not found")
        args["message"] = {401: "401 Unauthorized", 403: "403 Forbidden", 404: message}[expected]
    return dict(id=route(kind, action), kind=kind, action=action, step=step, ref=ref, role=role,
                expected=expected, **args)


def text(kind, ref):
    return f"{KINDS[kind]} · {ref}"


def setup(kind):
    for ref, role in AUTHOR.items():
        action = "create" if ref in ("root", "spare") else "reply"
        yield item(kind, action, "seed." + ref, ref, 201, role, payload=dict(body=text(kind, ref)))


def writes(kind):
    protected = {"edit": dict(body="rejected"), "delete": None}
    if kind != "merge_requests":
        yield from setup(kind)
        for action in ("create", "reply"):
            protected[action] = dict(body="rejected")
            yield item(kind, action, "missing.body", expected=400, payload={})
        yield item(kind, "reply", "other.parent", expected=404, other=True, payload=dict(body="rejected"))
    if kind == "commits":
        for ref, role in FLAT.items():
            yield item(kind, "comment", "flat." + ref, ref, 201, role, payload=dict(note=text(kind, ref)))
        yield item(kind, "comment", "missing.note", expected=400, payload={})
        protected["comment"] = dict(note="rejected")
    for action in ("edit", "delete"):
        yield item(kind, action, "not.author", expected=403, role="reporter", payload=protected[action])
        yield item(kind, action, "other.parent", expected=404, other=True, payload=protected[action])
    yield item(kind, "edit", "own", "reply", role="reporter", payload=dict(body=text(kind, "edited")))
    yield item(kind, "delete", "remove", "trash", 204)
    yield item(kind, "delete", "retry", "trash", 404)
    yield item(kind, "edit", "gone", "trash", 404, payload=dict(body="late"))
    if kind == "issues":
        protected["resolve"] = dict(resolved=False)
        yield item(kind, "resolve", "missing.resolved", expected=400, payload={})
        yield item(kind, "resolve", "not.author", expected=403, role="reporter", payload=dict(resolved=True))
        yield item(kind, "show", "still.open")
        for step in ("resolve", "retry", "reopen", "again"):
            yield item(kind, "resolve", step, payload=dict(resolved=step != "reopen"))
    for role, status in (("outsider", 404), ("anonymous", 401)):
        for action, payload in protected.items():
            yield item(kind, action, "denied", expected=status, role=role, payload=payload)


def reads(kind):
    for role in ROLES:
        if role in ("anonymous", "outsider"):
            actions = ("notes", "note") if kind == "merge_requests" else ("list", "show", "notes", "note")
            for action in actions:
                yield item(kind, action, "denied", expected=401 if role == "anonymous" else 404, role=role)
            continue
        if kind != "merge_requests":
            for page in (1, 2, 3):
                yield item(kind, "list", f"page.{page}", page=page, visible=["root", "spare"], role=role)
            yield item(kind, "list", "max", page=1, per_page=100, visible=["root", "spare"], role=role)
            yield item(kind, "show", "root", role=role)
        yield item(kind, "notes", "root", role=role, visible=["root", "reply"])
        yield item(kind, "notes", "spare", "spare", role=role, visible=["spare"])
        for ref in ("root", "reply"):
            yield item(kind, "note", ref, ref, role=role)
    if kind != "merge_requests":
        yield item(kind, "show", "other.parent", expected=404, other=True)
    yield item(kind, "notes", "other.parent", expected=404, other=True)
    yield item(kind, "note", "other.parent", expected=404, other=True)
    yield item(kind, "note", "gone", "trash", 404)
    # CE Discussions#get delegates to NotesHelpers#get_note on the parent,
    # even when the path names a different discussion of that same parent.
    yield item(kind, "note", "other.thread", "reply", thread="spare")


def requests(reloaded):
    if not reloaded:
        for kind in KINDS:
            yield from writes(kind)
    for kind in KINDS:
        yield from reads(kind)


def digest():
    return ledger.digest(ledger.encode([PINS, USERS, PATH, KINDS, AUTHOR, FLAT, list(setup("merge_requests")),
                                        list(requests(False)), list(requests(True))]))


def parent(req, ids, handles):
    if req["kind"] == "commits":
        return handles["main" if req.get("other") or req["action"] == "comment" else "reaction"]
    return str(ids["iid"])


def project_key(req, ids):
    # For commits the other parent is a different SHA in the same project.
    return parents.project_key(dict(req, other=False) if req["kind"] == "commits" else req, ids)


def target(req, ids, handles):
    method, path = req["id"].split()
    path = path.replace(":id", quote(project_key(req, ids), safe=""))
    key = parent(req, ids, handles)
    path = path.replace(":noteable_id", key).replace(":sha", key)
    if ":discussion_id" in path:
        ref = req.get("thread", "spare" if req["ref"] == "spare" else "root")
        path = path.replace(":discussion_id", handles[req["kind"], "thread", ref])
    if ":note_id" in path:
        path = path.replace(":note_id", str(handles[req["kind"], req["ref"]]))
    if "page" in req:
        path += f"?page={req['page']}&per_page={req.get('per_page', 1)}"
    return method, "/api/v4" + path


def pagination(req, headers, base, path, ids, handles):
    query = dict(noteable_id=parent(req, ids, handles))
    return resource_pagination(dict(req, kind="project", query=query), headers, base, path,
                               dict(project=project_key(req, ids)))


def stamp(value):
    try:
        oracle.timestamp(value, "/timestamp")
    except oracle.Failure:
        return False
    return True


def user_shape(row):
    return (isinstance(row, dict) and common.numeric(row.get("id"))
            and all(isinstance(row.get(k), str) for k in ("name", "state", "username", "web_url"))
            and isinstance(row.get("avatar_url", False), (str, type(None))))


def flat(row):
    return (isinstance(row, dict) and row.keys() == {"note", "author", "created_at", "path", "line", "line_type"}
            and isinstance(row["note"], (str, type(None))) and user_shape(row["author"]) and stamp(row["created_at"])
            and isinstance(row["path"], (str, type(None))) and isinstance(row["line_type"], (str, type(None)))
            and type(row["line"]) in (int, type(None)))


def flat_matches(row, ref, ids):
    return (isinstance(row, dict) and row.get("note") == text("commits", "edited" if ref == "reply" else ref)
            and common.actor(row.get("author"), FLAT.get(ref) or AUTHOR[ref], ids)
            and all(row.get(k, "") is None for k in ("path", "line", "line_type")))


def note_shape(row, commit):
    fields = {"id", "type", "body", "author", "created_at", "updated_at", "system", "noteable_type", "noteable_id",
              "project_id", "resolvable", "confidential", "internal", "imported", "imported_from", "noteable_iid",
              "commands_changes"}
    if not commit:
        fields.update(("resolved", "resolved_by", "resolved_at"))
    if not (isinstance(row, dict) and row.keys() == fields
            and all(common.numeric(row[k]) for k in ("id", "project_id"))
            and all(isinstance(row[k], str) for k in ("type", "body", "noteable_type", "imported_from"))
            and user_shape(row["author"]) and isinstance(row["commands_changes"], dict)
            and all(stamp(row[k]) for k in ("created_at", "updated_at"))
            and all(type(row[k]) is bool for k in ("system", "internal", "confidential", "resolvable", "imported"))):
        return False
    if commit:
        return row["noteable_id"] is None and row["noteable_iid"] is None
    return (common.numeric(row["noteable_id"]) and common.numeric(row["noteable_iid"])
            and type(row["resolved"]) is bool and (row["resolved_by"] is None or user_shape(row["resolved_by"]))
            and (row["resolved_at"] is None or stamp(row["resolved_at"])))


def resolved(req, ref):
    if req["kind"] != "issues" or ref == "spare":
        return False
    if req["action"] == "resolve":
        return req["payload"]["resolved"]
    return req["step"] != "still.open" and req["action"] in ("list", "show", "notes", "note")


def note(row, req, ref, ids, handles):
    kind = req["kind"]
    edited = ref == "reply" and req["action"] != "reply"
    if not (common.identity(row, (kind, ref), handles) and common.actor(row.get("author"), AUTHOR[ref], ids)
            and row.get("body") == text(kind, "edited" if edited else ref)
            and row.get("type") == "DiscussionNote" and row.get("noteable_type") == KINDS[kind]
            and common.numeric(row.get("project_id")) and row["project_id"] == ids["project"]
            and all(row.get(k) is False for k in ("confidential", "internal", "system"))
            and row.get("imported", False) is False
            and row.get("commands_changes", {}) == {} and row.get("imported_from", "none") == "none"):
        return False
    if kind == "commits":
        return (row.get("noteable_id", "") is None and row.get("noteable_iid", "") is None
                and row.get("commit_id", handles["reaction"]) == handles["reaction"]
                and row.get("resolvable") is False and not {"resolved", "resolved_by", "resolved_at"}.intersection(row))
    if not (common.numeric(row.get("noteable_id")) and row["noteable_id"] == ids[kind]
            and common.numeric(row.get("noteable_iid")) and row["noteable_iid"] == ids["iid"]
            and row.get("resolvable") is True and row.get("resolved") is resolved(req, ref)):
        return False
    if not row["resolved"]:
        return row.get("resolved_by", "") is None and row.get("resolved_at", "") is None
    if not common.actor(row.get("resolved_by"), "owner", ids) or not stamp(row.get("resolved_at")):
        return False
    return oracle.timestamp(row["resolved_at"], "/resolved_at")[0] >= oracle.timestamp(row["created_at"], "/created_at")[0]


def check(row, req, ref, ids, handles):
    if req["action"] == "comment":
        return flat_matches(row, ref, ids), flat(row)
    commit = req["kind"] == "commits"
    if req["action"] not in ("list", "show", "resolve", "create"):
        return note(row, req, ref, ids, handles), note_shape(row, commit)
    if not isinstance(row, dict) or not isinstance(row.get("notes"), list):
        return False, False
    fields = {"notes", "id", "individual_note", "resolvable"}
    if not commit:
        fields.add("resolved")
    members = ["root", "reply"] if ref == "root" and req["action"] != "create" else [ref]
    shape = (row.keys() == fields and isinstance(row["id"], str) and bool(re.fullmatch("[a-f0-9]{40}", row["id"]))
             and type(row["individual_note"]) is type(row["resolvable"]) is bool
             and (commit or type(row["resolved"]) is bool) and bool(row["notes"])
             and all(note_shape(n, commit) for n in row["notes"]))
    matches = (row.get("id") == handles[req["kind"], "thread", ref] and row.get("individual_note") is False
               and row.get("resolvable") is (not commit) and (commit or row.get("resolved") is resolved(req, ref))
               and len(row["notes"]) == len(members)
               and all(note(n, req, name, ids, handles) for n, name in zip(row["notes"], members)))
    return matches, shape


def remember(req, row, handles):
    kind, ref = req["kind"], req["ref"]
    if req["action"] == "create":
        ledger.require(isinstance(row, dict) and isinstance(row.get("notes"), list) and row["notes"],
                       "missing thread root")
        ledger.hexadecimal(row.get("id"), 40)
        ledger.require(row["id"] not in handles.values(), "repeated thread")
        handles[kind, "thread", ref] = row["id"]
        row = row["notes"][0]
    ledger.require(isinstance(row, dict) and common.numeric(row.get("id"))
                   and all(handles.get((kind, key)) != row["id"] for key in AUTHOR), "invalid or repeated note")
    handles[kind, ref] = row["id"]


def valid(req, raw, ids, handles, *, save=False):
    if req["expected"] in (204, 400):
        return common.valid(req, raw, ids, handles)
    try:
        obj = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "message" in req else False
    if "message" in req:
        return obj == {"message": req["message"]}, None
    if save:
        remember(req, obj, handles)
    rows = obj if req["action"] in ("list", "notes") else [obj]
    visible = req.get("visible", [req["ref"]])
    if "page" in req:
        size = req.get("per_page", 1)
        visible = visible[(req["page"] - 1) * size:req["page"] * size]
    if not isinstance(rows, list) or len(rows) != len(visible):
        return False, False
    checks = [check(row, req, ref, ids, handles) for row, ref in zip(rows, visible)]
    return all(body for body, _ in checks), all(shape for _, shape in checks)


def seed(origin, credentials, ids, handles):
    root = f"/api/v4/projects/{ids['project']}/repository/commits/"
    for branch in ("main", "reaction"):
        status, _, raw = exchange(origin, credentials["owner"], "GET", root + branch, None)
        ledger.require(status == 200, "missing commit")
        sha = ledger.decode(raw)["id"]
        ledger.hexadecimal(sha, 40)
        ledger.require(sha not in handles.values(), "repeated commit")
        handles[branch] = sha
    for req in setup("merge_requests"):
        status, _, raw = exchange(origin, credentials[req["role"]], *target(req, ids, handles), req["payload"])
        ledger.require(status == 201 and valid(req, raw, ids, handles, save=True)[0], "invalid MR thread seed")


def cross_check(req):
    return req["action"] == "notes" and req["expected"] == 200


def alternate(origin, token, req, ids, handles):
    root = "/api/v4/projects/" + quote(project_key(req, ids), safe="")
    kind, spare = req["kind"], req["ref"] == "spare"
    if kind == "commits":
        sha = handles["main" if spare else "reaction"]
        path = f"{root}/repository/commits/{sha}/comments"
        status, headers, raw = exchange(origin, token, "GET", path, None)
        expected = list(FLAT) if spare else ["root", "spare", "reply"]
        try:
            rows = ledger.decode(raw)
        except (ValueError, RecursionError):
            rows = None
        body = (isinstance(rows, list) and len(rows) == len(expected)
                and all(flat_matches(row, key, ids) and flat(row) for row, key in zip(rows, expected)))
    else:
        ref = "spare" if spare else "reply"
        path = f"{root}/{kind}/{ids['iid']}/notes/{handles[kind, ref]}"
        status, headers, raw = exchange(origin, token, "GET", path, None)
        body = all(valid(item(kind, "note", "alternate", ref), raw, ids, handles))
    ok = status == 200 and headers.get("content-type", "").split(";")[0] == "application/json" and body
    return ok, [status, headers, ledger.digest(raw)]


def project(req, status, media, headers, body, schema_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(alternate_ok) is bool if cross_check(req) else alternate_ok is None, "invalid cross-check")
    if alternate_ok is False:
        row["differences"].append("alternate")
    return dict(row, alternate_ok=alternate_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    restart = bool(handles)
    if not restart:
        seed(origin, credentials, ids, handles)
    rows, snapshots = [], []
    for req in requests(restart):
        method, path = target(req, ids, handles)
        token = credentials[req["role"]]
        status, headers, raw = exchange(origin, token, method, path, req.get("payload"))
        expected = req["expected"]
        save = expected == 201 and req["action"] != "comment"
        ledger.require(not save or status == 201, "missing subsequent discussion handle")
        body, shape = valid(req, raw, ids, handles, save=save)
        media = headers.get("content-type", "").split(";")[0]
        fields = pagination(req, headers, origin.base, path, ids, handles)
        other, detail = alternate(origin, token, req, ids, handles) if cross_check(req) else (None, None)
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None, other))
        snapshots.append([status, headers, ledger.digest(raw), detail])
    return rows, snapshots[-len(list(requests(True))) :]
