"""Private issues, merge requests, plain notes and their independent emoji reactions."""
from urllib.parse import quote, urlsplit

import ledger
import oracle
import rest
import rest_snippet_notes as common
import rest_templates
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange
from rest_snippets import ROLES, USERS

GROUP = "t02-issuable-reactions"
PATH = GROUP + "/sample"
MODE = "single_engine_issuable_awards"
FIXTURE = "private-issuable-awards"
STATE = "parent-and-note-reactions"
KINDS = {"issues": "Issue", "merge_requests": "MergeRequest"}
VOTES = {"issues": "thumbsup", "merge_requests": "thumbsdown"}
REACTIONS = {"issues": "rocket", "merge_requests": "heart"}
NOTES = {"first": "owner", "second": "reporter", "trash": "owner"}
PINS = {
    key: common.PINS[key] for key in (
        "lib/gitlab/pagination/offset_header_builder.rb", "lib/gitlab/pagination/offset_pagination.rb",
        "app/models/concerns/noteable.rb", "lib/api/notes.rb", "lib/api/award_emoji.rb",
        "lib/api/helpers/notes_helpers.rb", "lib/api/helpers/award_emoji.rb",
        "lib/api/entities/note.rb", "lib/api/entities/award_emoji.rb",
        "spec/requests/api/notes_spec.rb", "spec/requests/api/award_emoji_spec.rb",
        "spec/fixtures/api/schemas/public_api/v4/notes.json",
    )
}
PINS.update({
    **{key: rest_templates.PINS[key] for key in ("lib/api/api.rb", "lib/api/helpers.rb")},
    "lib/api/issues.rb": "83b34068ffca42aa32cafb5ca8bd4e7129e7bf99b210f283f0fd268a80801d55",
    "lib/api/merge_requests.rb": "f60cef2a5ff49a6cc3b7f4b2ff05f3dac1c25720c6e6ab441c387a54742b0db0",
    "lib/api/entities/issue_basic.rb": "1c1649c290e0a63b9671ff2c730c8028301ef2d7b60c034fe9d4183bff313f62",
    "lib/api/entities/merge_request_basic.rb": "f25df097028a5466bf3093433702a46a6110a7bd619980897a264763ffdf11df",
    "lib/api/entities/user_basic.rb": "ccea5d284e6633476f5bbacdaf167bbbe42c4a427d08cd9662b7bdffc0b8b0da",
    "app/models/award_emoji.rb": "c3ca4d8115fee6ace85c0d1c723307b8f8c2ace198caec3252c963d862a87e0d",
    "app/models/concerns/awardable.rb": "317ffa16eaf7effd3085b487c589a4df0a13c16c7c6fa0bdd5a87b529c602f69",
    "app/models/user_preference.rb": "9ab632f1c724393797dbe5f2fa033f535cdc0e54fd31666ee9105a426a96dd06",
    "app/policies/note_policy.rb": "8d3d0fd3e5e50fe37e6f08216d64ad92dafef0f74c8d65c2d02e2cadb019371a",
    "app/services/award_emojis/add_service.rb": "13799d2d8bedee558cc7484cb5b10e81fe493197a181ebe4ae19da89e122b0da",
})


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed issuable source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {253: "AwardEmoji", 327: "Issues", 334: "MergeRequests", 439: "Notes"}
            ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                           "missing CE issuable route group")


def route(kind, resource, action):
    root = f"/projects/:id/{kind}/"
    if resource == "note":
        path, detail = root + ":noteable_id/notes", "/:note_id"
    else:
        note = "/notes/:note_id" if resource == "reaction" else ""
        path, detail = root + ":" + kind[:-1] + "_iid" + note + "/award_emoji", "/:award_id"
    verb = dict(list="GET", show="GET", create="POST", edit="PUT", delete="DELETE")[action]
    return verb + " " + path + ("" if action in ("list", "create") else detail)


# The F01 issue note create and show keys already have cases. Keep them as
# setup and cross-checks only, without rebinding their existing owners.
ROUTES = {route(k, r, a): f"issuable.{k}.{r}.{a}" for k in KINDS for r in ("note", "award", "reaction")
          for a in ("list", "show", "create", "edit", "delete")
          if (a != "edit" or r == "note") and not (k == "issues" and r == "note" and a in ("create", "show"))}
DOMAINS = {key: ("W04" if "/issues/" in key else "W05") for key in ROUTES}


def item(kind, resource, action, step, ref="first", expected=200, role="owner", **args):
    if expected in (401, 403, 404) and step != "duplicate":
        # Helpers.not_found! and the API's RecordNotFound rescue differ in case.
        missing = "404 Project Not Found" if step == "denied" else "404 Not found"
        args["message"] = {401: "401 Unauthorized", 403: "403 Forbidden", 404: missing}[expected]
    return dict(id=route(kind, resource, action), kind=kind, resource=resource, action=action, step=step,
                ref=ref, role=role, expected=expected, **args)


def note_text(kind, ref):
    return f"{KINDS[kind]} · {ref}"


def emoji(kind, resource, ref):
    if ref == "trash":
        return "tada"
    return (VOTES if resource == "award" else REACTIONS)[kind]


def note_writes(kind):
    if kind == "merge_requests":
        for ref, role in NOTES.items():
            yield item(kind, "note", "create", "seed." + ref, ref, 201, role, payload=dict(body=note_text(kind, ref)))
        yield item(kind, "note", "create", "missing.body", expected=400, payload={})
    yield item(kind, "note", "edit", "not.author", expected=403, role="reporter", payload=dict(body="rejected"))
    yield item(kind, "note", "delete", "not.author", expected=403, role="reporter")
    yield item(kind, "note", "edit", "own", "second", role="reporter", payload=dict(body=note_text(kind, "edited")))
    yield item(kind, "note", "edit", "other.project", expected=404, other=True, payload=dict(body="rejected"))
    yield item(kind, "note", "delete", "other.project", expected=404, other=True)
    yield item(kind, "note", "delete", "remove", "trash", 204)
    yield item(kind, "note", "delete", "retry", "trash", 404)
    yield item(kind, "note", "edit", "gone", "trash", 404, payload=dict(body="late"))
    for role, status in (("outsider", 404), ("anonymous", 401)):
        if kind == "merge_requests":
            yield item(kind, "note", "create", "denied", expected=status, role=role, payload=dict(body="no"))
        yield item(kind, "note", "edit", "denied", expected=status, role=role, payload=dict(body="no"))
        yield item(kind, "note", "delete", "denied", expected=status, role=role)


def award_writes(kind, resource):
    for ref, role in NOTES.items():
        yield item(kind, resource, "create", "seed." + ref, ref, 201, role,
                   payload=dict(name=emoji(kind, resource, ref)))
    yield item(kind, resource, "create", "duplicate", expected=404, payload=dict(name=emoji(kind, resource, "first")))
    yield item(kind, resource, "create", "missing.name", expected=400, payload={})
    yield item(kind, resource, "delete", "not.author", "second", 401)
    yield item(kind, resource, "delete", "not.author", expected=401, role="reporter")
    yield item(kind, resource, "delete", "other.project", expected=404, other=True)
    yield item(kind, resource, "delete", "remove", "trash", 204)
    yield item(kind, resource, "delete", "retry", "trash", 404)
    for role in ("outsider", "anonymous"):
        yield item(kind, resource, "create", "denied", expected=404, role=role, payload=dict(name="tada"))
        yield item(kind, resource, "delete", "denied", expected=404, role=role)


def reads(kind, resource):
    note = resource == "note"
    detail = not note or kind == "merge_requests"
    for role in ROLES:
        if role in ("anonymous", "outsider"):
            status = 401 if note and role == "anonymous" else 404
            yield item(kind, resource, "list", "denied", expected=status, role=role)
            if detail:
                yield item(kind, resource, "show", "denied", expected=status, role=role)
            continue
        if detail:
            for ref in ("first", "second"):
                yield item(kind, resource, "show", ref, ref, role=role)
        # Awardable orders by id; Notes uses descending order by default.
        visible = ["second", "first"] if note else ["first", "second"]
        for page in (1, 2, 3):
            yield item(kind, resource, "list", f"page.{page}", role=role, visible=visible, page=page)
        if note:
            yield item(kind, resource, "list", "ascending", role=role, visible=list(reversed(visible)), page=1,
                       per_page=100, filters=dict(sort="asc", activity_filter="only_comments"))
    if detail:
        yield item(kind, resource, "show", "gone", "trash", 404)
        yield item(kind, resource, "show", "other.project", expected=404, other=True)
    if resource == "reaction":
        yield item(kind, resource, "show", "other.note", expected=404, other_note=True)
        yield item(kind, resource, "list", "other.note", visible=[], page=1, other_note=True)


def requests(reloaded):
    if not reloaded:
        for kind in KINDS:
            yield from note_writes(kind)
            for resource in ("award", "reaction"):
                yield from award_writes(kind, resource)
    for kind in KINDS:
        for resource in ("note", "award", "reaction"):
            yield from reads(kind, resource)


def digest():
    return ledger.digest(ledger.encode([PINS, USERS, PATH, KINDS, VOTES, REACTIONS, NOTES,
                                        list(requests(False)), list(requests(True))]))


def seed(api, origin, owner, ids):
    # A second valid project with the same IIDs exercises parent scoping
    # and makes both issuable global IDs different from their IIDs.
    other = api(origin, owner, "/projects", dict(name="other", path="other", namespace_id=ids["group"],
                visibility="private", auto_devops_enabled=False))
    ids["other"] = other["id"]
    ledger.require(ids["project"] != ids["other"] and other["visibility"] == "private", "invalid second project")
    for project in ("other", "project"):
        root = f"/projects/{ids[project]}"
        issue = api(origin, owner, root + "/issues", dict(title="Issue"))
        for branch in ("main", "reaction"):
            payload = dict(branch=branch, commit_message="Setup [skip ci]",
                           actions=[dict(action="create", file_path=branch + ".txt", content="base\n")])
            if branch != "main":
                payload.update(start_branch="main")
            commit = api(origin, owner, root + "/repository/commits", payload)
            ledger.hexadecimal(commit["id"], 40)
        review = api(origin, owner, root + "/merge_requests",
                     dict(source_branch="reaction", target_branch="main", title="MergeRequest"))
        ledger.require(review["source_branch"] == "reaction" and review["target_branch"] == "main"
                       and review["sha"] == commit["id"], "wrong commit")
        for kind, row in (("issues", issue), ("merge_requests", review)):
            ledger.require(row["project_id"] == ids[project] and row["state"] == "opened"
                           and row["title"] == KINDS[kind] and common.numeric(row["id"])
                           and common.numeric(row["iid"]) and row["iid"] == 1, "wrong issuable")
            if project == "project":
                ledger.require(row["id"] not in (row["iid"], ids[kind]), "ambiguous issuable fixture")
            ids[kind], ids["iid"] = row["id"], row["iid"]


def project_key(req, ids):
    if req.get("other"):
        return str(ids["other"])
    return PATH if req["role"] == "reporter" else str(ids["project"])


def target(req, ids, handles):
    method, path = req["id"].split()
    kind = req["kind"]
    path = path.replace(":id", quote(project_key(req, ids), safe=""))
    for key in (":noteable_id", ":" + kind[:-1] + "_iid"):
        path = path.replace(key, str(ids["iid"]))
    if ":note_id" in path:
        ref = req["ref"] if req["resource"] == "note" else "second" if req.get("other_note") else "first"
        path = path.replace(":note_id", str(handles[kind, "note", ref]))
    if ":award_id" in path:
        path = path.replace(":award_id", str(handles[kind, req["resource"], req["ref"]]))
    if "page" in req:
        path += f"?page={req['page']}&per_page={req.get('per_page', 1)}"
        for key, value in req.get("filters", {}).items():
            path += f"&{key}={value}"
    return method, "/api/v4" + path


def pagination(req, headers, base, path, ids):
    query = {}
    if "page" in req:
        if req["resource"] == "note":
            query.update(noteable_id=str(ids["iid"]), order_by="created_at", sort="desc", activity_filter="all_notes")
            query.update(req.get("filters", {}))
        else:
            # AwardEmoji.awardable consumes note_id but retains the parent IID.
            query[req["kind"][:-1] + "_iid"] = str(ids["iid"])
    return resource_pagination(dict(req, kind="project", query=query), headers, base, path,
                               dict(project=project_key(req, ids)))


def matches(row, req, ref, ids, handles):
    kind, resource = req["kind"], req["resource"]
    if not common.identity(row, (kind, resource, ref), handles):
        return False
    if resource == "note":
        text = "edited" if ref == "second" and req["action"] != "create" else ref
        return (common.actor(row.get("author"), NOTES[ref], ids) and row.get("body") == note_text(kind, text)
                and row.get("type", "") is None and row.get("system") is False and row.get("resolvable") is False
                and row.get("internal") is False and row.get("confidential") is False
                and all(common.numeric(row.get(k)) for k in ("project_id", "noteable_id", "noteable_iid"))
                and row["project_id"] == ids["project"] and row["noteable_id"] == ids[kind]
                and row["noteable_iid"] == ids["iid"] and row.get("noteable_type") == KINDS[kind])
    note = resource == "reaction"
    return (common.actor(row.get("user"), NOTES[ref], ids) and row.get("name") == emoji(kind, resource, ref)
            and row.get("url", "") is None and row.get("awardable_type") == ("Note" if note else KINDS[kind])
            and common.numeric(row.get("awardable_id"))
            and row["awardable_id"] == (handles[kind, "note", "first"] if note else ids[kind]))


def uri(value):
    try:
        return isinstance(value, str) and urlsplit(value).scheme in ("http", "https") and bool(urlsplit(value).netloc)
    except ValueError:
        return False


def schema(row, resource):
    if not common.entity_shape(row, resource):
        return False
    try:
        for key in ("created_at", "updated_at"):
            oracle.timestamp(row[key], "/" + key)
    except oracle.Failure:
        return False
    if resource != "note":
        return row.keys() == {"id", "name", "user", "created_at", "updated_at", "awardable_id", "awardable_type", "url"}
    author = row["author"]
    optional = dict(type=(str, type(None)), imported=bool, imported_from=str, commands_changes=dict,
                    noteable_iid=int, project_id=int, resolved=bool, resolvable=bool,
                    resolved_by=(str, type(None)), resolved_at=(str, type(None)),
                    confidential=(bool, type(None)), internal=(bool, type(None)))
    required = {"id", "body", "author", "created_at", "updated_at", "system", "noteable_id", "noteable_type"}
    return (row.keys() <= required | optional.keys()
            and all(type(row[key]) is int if allowed is int else isinstance(row[key], allowed)
                    for key, allowed in optional.items() if key in row)
            and common.numeric(author.get("id")) and all(isinstance(author.get(key), str)
                for key in ("username", "name", "state")) and all(uri(author.get(key)) for key in ("avatar_url", "web_url")))


def valid(req, raw, ids, handles, *, save=False):
    if req["expected"] not in (200, 201) and "message" not in req:
        return common.valid(req, raw, ids, handles)
    try:
        obj = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "message" in req else False
    if "message" in req:
        return obj == {"message": req["message"]}, None
    if save:
        kind, resource = req["kind"], req["resource"]
        ledger.require(isinstance(obj, dict) and common.numeric(obj.get("id"))
                       and all(handles.get((kind, resource, ref)) != obj["id"] for ref in NOTES),
                       "invalid or repeated reaction resource handle")
        handles[kind, resource, req["ref"]] = obj["id"]
    rows = obj if req["action"] == "list" else [obj]
    visible = req.get("visible", [req["ref"]])
    if "page" in req:
        size = req.get("per_page", 1)
        visible = visible[(req["page"] - 1) * size:req["page"] * size]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False, False
    return (len(rows) == len(visible)
            and all(matches(row, req, ref, ids, handles) for row, ref in zip(rows, visible)),
            all(schema(row, req["resource"]) for row in rows))


def seed_notes(origin, credentials, ids, handles):
    for ref, role in NOTES.items():
        req = item("issues", "note", "create", "seed", ref, 201, role)
        code, _, raw = exchange(origin, credentials[role], *target(req, ids, handles),
                                dict(body=note_text("issues", ref)))
        ledger.require(code == 201 and valid(req, raw, ids, handles, save=True)[0], "invalid seed note")


def counters(raw, kind, ids):
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False
    expected = dict(project_id=ids["project"], id=ids[kind], iid=ids["iid"], user_notes_count=2,
                    upvotes=2 if kind == "issues" else 0, downvotes=0 if kind == "issues" else 2)
    return (isinstance(row, dict) and row.get("title") == KINDS[kind]
            and all(type(row.get(key)) is int and row[key] == value for key, value in expected.items()))


def alternate(origin, token, req, ids, handles):
    # Validate the parent counters and the separate detail response for each
    # note without creating new F01 cases for those pre-existing selectors.
    kind = req["kind"]
    if req["resource"] == "award":
        path = f"/api/v4/projects/{quote(project_key(req, ids), safe='')}/{kind}/{ids['iid']}"
        status, headers, raw = exchange(origin, token, "GET", path, None)
        valid_body = counters(raw, kind, ids)
    else:
        detail = item(kind, "note", "show", "alternate", req["visible"][req["page"] - 1], role=req["role"])
        status, headers, raw = exchange(origin, token, *target(detail, ids, handles), None)
        valid_body = all(valid(detail, raw, ids, handles))
    ok = status == 200 and headers.get("content-type", "").split(";")[0] == "application/json" and valid_body
    return ok, [status, headers, ledger.digest(raw)]


def cross_check(req):
    return (req["resource"] == "award" and req.get("page") == 1
            or req["resource"] == "note" and req.get("page") in (1, 2) and "filters" not in req)


def project(req, status, media, headers, body, schema_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(alternate_ok) is bool if cross_check(req) else alternate_ok is None, "invalid cross-check")
    if alternate_ok is False:
        row["differences"].append("alternate")
    return dict(row, alternate_ok=alternate_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    restart = bool(handles)
    if not restart:
        seed_notes(origin, credentials, ids, handles)
    rows, snapshots = [], []
    for req in requests(restart):
        method, path = target(req, ids, handles)
        token = credentials[req["role"]]
        status, headers, raw = exchange(origin, token, method, path, req.get("payload"))
        expected = req["expected"]
        save = expected == status == 201
        if expected == 201:
            ledger.require(save, "missing subsequent resource handle")
        body, shape = valid(req, raw, ids, handles, save=save)
        media = headers.get("content-type", "").split(";")[0]
        fields = pagination(req, headers, origin.base, path, ids)
        other, detail = alternate(origin, token, req, ids, handles) if cross_check(req) else (None, None)
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None, other))
        snapshots.append([status, headers, ledger.digest(raw), detail])
    return rows, snapshots[-len(list(requests(True))) :]
