"""Private project snippet notes, discussions and two independent award targets."""
import re
from urllib.parse import quote

import ledger
import oracle
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection
from rest_snippets import ROLES, USERS

GROUP = "t02-conversations"
PATH = GROUP + "/sample"
MODE = "single_engine_snippet_notes"
FIXTURE = "private-snippet-notes"
STATE = "thread-replied-edited-removed"
TEXT = {"plain": "Same · текст", "root": "Same · текст", "reply": "reply",
        "trash": "old note", "single": "old thread"}
AUTHOR = dict(plain="reporter", root="owner", reply="reporter", trash="owner", single="owner")
PINS = {
    "lib/gitlab/pagination/offset_header_builder.rb": "39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51",
    "lib/gitlab/pagination/offset_pagination.rb": "c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25",
    "app/models/concerns/noteable.rb": "d952d3df63b75542d3cc6dc3992cd601f4413ca5ce1cea0dd707d62d0eb3a706",
    "lib/api/project_snippets.rb": "562c7faababd50f12f3ef39b61a945a6a1e9495bcce924a93665861d13c476d0",
    "lib/api/notes.rb": "54cfc934c9f724aee0dcad29d2881772e14038567c02504065942afb3d1dc467",
    "lib/api/discussions.rb": "f9f62089e8497d9aa537f959a83a52578d78cb7f9d1b5d5758c9797dc8298665",
    "lib/api/award_emoji.rb": "478b678da8341411c0310acac3d144cf250db5e8ef020cae7e5d53602ac60bcc",
    "lib/api/helpers/notes_helpers.rb": "c1a142102aee047e6b2017243afd0182496149813655c26b85c09fcaee2337bf",
    "lib/api/helpers/award_emoji.rb": "9094d3066b8264c207a88bf2fb4e16c189f542844d202fb20054e02bdc392012",
    "lib/api/entities/note.rb": "53f730e70b8fb7da34d6ea676cf98b6eed30a9c0739e362e787934a9e98ac613",
    "lib/api/entities/discussion.rb": "8825b2dd27fa71c972b36d98943d327369d3c3f6761bf5a6886dc728db226863",
    "lib/api/entities/award_emoji.rb": "062b292e71d8ea6a36adfd4c3a8c8c4e143fc84144438ed231c5c88372b9a7be",
    "spec/requests/api/notes_spec.rb": "b2aabb3574719dcb97c7af8f0205fd83fa7aeb7aea666127b0c26ab834c9800d",
    "spec/requests/api/discussions_spec.rb": "e7fd905d6f42cf98c4d13a425ab7726a37d5d8062afde9322aa60e8d7f87ea3a",
    "spec/requests/api/award_emoji_spec.rb": "1e0e133a0135ded61919715379623ca5d4ab1eaee8f65dbafeba9ab24c9e7ace",
    "spec/fixtures/api/schemas/public_api/v4/notes.json": "ad52d77a117db3dc788702fff6f16acb5c744ccd5be3c2814aef1131a30c806d",
}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest,
                       "changed snippet discussion source")


def routes():
    root = "/projects/:id/snippets/"
    paths = dict(note=":noteable_id/notes", discussion=":noteable_id/discussions",
                 thread=":noteable_id/discussions/:discussion_id/notes",
                 award=":snippet_id/award_emoji", reaction=":snippet_id/notes/:note_id/award_emoji")
    for kind, collection in paths.items():
        suffix = "award_id" if kind in ("award", "reaction") else "discussion_id" if kind == "discussion" else "note_id"
        detail = collection + "/:" + suffix
        yield kind + ".list", "GET " + root + collection
        yield kind + ".create", "POST " + root + collection
        yield kind + ".show", "GET " + root + detail
        if kind != "discussion":
            yield kind + ".delete", "DELETE " + root + detail
        if kind in ("note", "thread"):
            yield kind + ".edit", "PUT " + root + detail


PATHS = dict(routes())
ROUTES = {path: "snippet-notes." + name for name, path in PATHS.items()}


def item(name, step, ref, expected=200, *, role="owner", **args):
    return dict(name=name, id=PATHS[name], step=step, ref=ref, role=role, expected=expected, **args)


def writes():
    for ref, kind in (("plain", "note"), ("root", "discussion"), ("trash", "note"), ("single", "discussion")):
        yield item(kind + ".create", "seed." + ref, ref, 201, role=AUTHOR[ref], payload=dict(body=TEXT[ref]))
    for kind, ref in (("note", "plain"), ("discussion", "root"), ("thread", "reply")):
        yield item(kind + ".create", "missing.body", ref, 400, payload={})
    for kind, ref in (("note", "trash"), ("thread", "single")):
        yield item(kind + ".edit", "edit", ref, edited=True, payload=dict(body="edited"))
        yield item(kind + ".show", "edited", ref, edited=True)
        yield item(kind + ".delete", "remove", ref, 204)
        yield item(kind + ".delete", "retry", ref, 404)
        yield item(kind + ".edit", "gone", ref, 404, role="reporter", payload=dict(body="rejected"))
        yield item(kind + ".delete", "gone", ref, 404, role="reporter")
    yield item("discussion.create", "missing.body", "root", 400, role="reporter", payload={})
    yield item("thread.create", "reply", "reply", 201, role="reporter", payload=dict(body=TEXT["reply"]))
    for role in ("outsider", "anonymous"):
        for kind, ref in (("note", "plain"), ("discussion", "root"), ("thread", "reply")):
            yield item(kind + ".create", "denied", ref, 401 if role == "anonymous" else 404,
                       role=role, payload=dict(body="rejected"))
        for kind, ref in (("note", "plain"), ("thread", "root")):
            status = 401 if role == "anonymous" else 404
            yield item(kind + ".edit", "denied", ref, status, role=role, payload=dict(body="rejected"))
            yield item(kind + ".delete", "denied", ref, status, role=role)
    for kind in ("award", "reaction"):
        old = kind + "_old"
        yield item(kind + ".create", "missing.name", kind, 400, payload={})
        yield item(kind + ".create", "seed", kind, 201, payload=dict(name="rocket"))
        yield item(kind + ".create", "duplicate", kind, 404, payload=dict(name="rocket"))
        yield item(kind + ".create", "temporary", old, 201, role="reporter", payload=dict(name="heart"))
        yield item(kind + ".delete", "not.author", old, 401)
        yield item(kind + ".delete", "not.author", kind, 401, role="reporter")
        yield item(kind + ".delete", "remove", old, 204, role="reporter")
        yield item(kind + ".delete", "retry", old, 404, role="reporter")
        for role in ("outsider", "anonymous"):
            yield item(kind + ".create", "denied", kind, 404, role=role, payload=dict(name="heart"))
            yield item(kind + ".delete", "denied", kind, 404, role=role)


def requests(reloaded):
    if not reloaded:
        yield from writes()
    for role in ROLES:
        for kind, refs in (("note", ["reply", "root", "plain"]), ("discussion", ["plain", "root"]),
                           ("thread", ["root", "reply"]), ("award", ["award"]), ("reaction", ["reaction"])):
            status = 200
            if role in ("outsider", "anonymous"):
                status = 401 if role == "anonymous" and kind not in ("award", "reaction") else 404
            ref = {"note": "plain", "thread": "root", "discussion": "root"}.get(kind, kind)
            yield item(kind + ".show", "final", ref, status, role=role)
            if status != 200 or kind == "thread":
                yield item(kind + ".list", "all", ref, status, role=role, visible=refs)
            else:
                for page in range(1, len(refs) + 2):
                    yield item(kind + ".list", f"page.{page}", ref, role=role, visible=refs, page=page)
    for kind, ref in (("note", "trash"), ("thread", "single"), ("award", "award_old"), ("reaction", "reaction_old")):
        yield item(kind + ".show", "gone", ref, 404)
    for kind in ("note", "discussion"):
        yield item(kind + ".list", "empty", "trash", visible=[], page=1)
    yield item("note.show", "wrong.snippet", "plain", 404, wrong_parent=True)


def digest():
    return ledger.digest(ledger.encode([PINS, USERS, PATH, TEXT, AUTHOR, list(requests(False)), list(requests(True))]))


def parent(req):
    return "spare" if req["ref"] in ("trash", "single") or req.get("wrong_parent") else "main"


def target(req, ids, handles):
    method, path = req["id"].split()
    ref = req["ref"]
    project = quote(PATH, safe="") if req["role"] == "reporter" else str(ids["project"])
    path = path.replace(":id", project)
    for param in (":noteable_id", ":snippet_id"):
        path = path.replace(param, str(handles[parent(req)]))
    if ":discussion_id" in path:
        path = path.replace(":discussion_id", handles["other" if ref == "single" else "topic"])
    if ":note_id" in path:
        path = path.replace(":note_id", str(handles["plain" if req["name"].startswith("reaction.") else ref]))
    if ":award_id" in path:
        path = path.replace(":award_id", str(handles[ref]))
    if "page" in req:
        path += f"?page={req['page']}&per_page=1"
    return method, "/api/v4" + path


def numeric(value):
    return type(value) is int and value > 0


def actor(row, role, ids):
    return (isinstance(row, dict) and numeric(row.get("id")) and row["id"] == ids[role]
            and row.get("username") == USERS[role])


def identity(row, ref, handles):
    if not isinstance(row, dict) or not numeric(row.get("id")) or row["id"] != handles.get(ref):
        return False
    try:
        return oracle.timestamp(row.get("created_at"), "/created_at")[0] <= oracle.timestamp(
            row.get("updated_at"), "/updated_at")[0]
    except oracle.Failure:
        return False


def note(row, ref, req, ids, handles):
    return (identity(row, ref, handles) and actor(row.get("author"), AUTHOR[ref], ids)
            and numeric(row.get("project_id")) and row["project_id"] == ids["project"]
            and numeric(row.get("noteable_id")) and row["noteable_id"] == handles[parent(req)]
            and row.get("noteable_type") == "Snippet" and row.get("noteable_iid", 1) is None
            and row.get("type", "") == (None if ref in ("plain", "trash") else "DiscussionNote")
            and row.get("resolvable") is False and row.get("system") is False
            and row.get("body") == ("edited" if req.get("edited") else TEXT[ref]))


def matches(row, ref, req, ids, handles):
    kind = req["name"].split(".")[0]
    if kind in ("award", "reaction"):
        who = "reporter" if ref.endswith("_old") else "owner"
        target = "main" if kind == "award" else "plain"
        return (identity(row, ref, handles) and actor(row.get("user"), who, ids)
                and numeric(row.get("awardable_id")) and row["awardable_id"] == handles[target]
                and row.get("awardable_type") == ("Snippet" if kind == "award" else "Note")
                and row.get("name") == ("heart" if who == "reporter" else "rocket")
                and row.get("url", "") is None)
    if kind != "discussion":
        return note(row, ref, req, ids, handles)
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not re.fullmatch("[a-f0-9]{40}", row["id"]):
        return False
    if ref == "plain":
        # A standalone note has no discussion id on its create response.
        handles.setdefault("standalone", row["id"])
    key = dict(plain="standalone", root="topic", single="other")[ref]
    members = [ref, "reply"] if ref == "root" and req["expected"] != 201 else [ref]
    return (row["id"] == handles[key] and row.get("individual_note") is (ref == "plain")
            and row.get("resolvable") is False and isinstance(row.get("notes"), list)
            and len(row["notes"]) == len(members)
            and all(note(value, name, req, ids, handles) for value, name in zip(row["notes"], members)))


def remember(req, row, handles):
    ref = req["ref"]
    if req["name"] == "discussion.create":
        thread = row["id"]
        ledger.require(isinstance(thread, str) and re.fullmatch("[a-f0-9]{40}", thread)
                       and thread not in handles.values(), "invalid discussion handle")
        handles["topic" if ref == "root" else "other"] = thread
        row = row["notes"][0]
    ident = row["id"]
    ledger.require(numeric(ident), "invalid resource id")
    if ref in TEXT:
        ledger.require(all(handles.get(key) != ident for key in TEXT), "duplicate note handle")
    else:
        ledger.require(ident != handles.get(ref.removesuffix("_old")), "duplicate award handle")
    handles[ref] = ident


def valid(req, raw, ids, handles, *, save=False):
    if req["expected"] == 204:
        return raw == b"", None
    positive = req["expected"] in (200, 201)
    try:
        obj = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if positive else None
    if req["expected"] == 400:
        field = req["step"].split(".")[1]
        return obj == {"error": field + " is missing"}, None
    if not positive:
        return (isinstance(obj, dict) and obj.keys() == {"message"} and isinstance(obj["message"], str)
                and bool(obj["message"].strip())
                and (req["step"] != "duplicate" or "has already been taken" in obj["message"])), None
    if save:
        remember(req, obj, handles)
    listing = req["name"].endswith(".list")
    rows = obj if listing else [obj]
    visible = req.get("visible", [req["ref"]])
    if "page" in req:
        visible = visible[req["page"] - 1:req["page"]]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False, False
    shape = all(entity_shape(row, req["name"].split(".")[0]) for row in rows)
    # CE emits null on snippets. The pinned generic notes.json list contract
    # requires integer when this property is present. Never apply it to a thread.
    if req["name"] == "note.list":
        shape = shape and all(type(row.get("noteable_iid")) is int for row in rows)
    return (len(rows) == len(visible)
            and all(matches(row, ref, req, ids, handles) for row, ref in zip(rows, visible))), shape


def entity_shape(row, kind):
    if kind == "discussion":
        return (isinstance(row.get("id"), str) and type(row.get("individual_note")) is bool
                and type(row.get("resolvable")) is bool and isinstance(row.get("notes"), list)
                and bool(row["notes"]) and all(isinstance(n, dict) and entity_shape(n, "note") for n in row["notes"]))
    if not numeric(row.get("id")) or not all(isinstance(row.get(k), str) for k in ("created_at", "updated_at")):
        return False
    if kind in ("award", "reaction"):
        return (isinstance(row.get("name"), str) and isinstance(row.get("user"), dict)
                and numeric(row.get("awardable_id")) and isinstance(row.get("awardable_type"), str)
                and isinstance(row.get("url", False), (str, type(None))))
    return (isinstance(row.get("body"), str) and isinstance(row.get("author"), dict)
            and type(row.get("system")) is bool and numeric(row.get("noteable_id"))
            and isinstance(row.get("noteable_type"), str) and "noteable_iid" in row)


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] and status in (200, 201)
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "invalid entity shape verdict")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def seed(origin, owner, ids, handles):
    for ref in ("main", "spare"):
        path = f"/api/v4/projects/{ids['project']}/snippets"
        payload = dict(title="Same title", visibility="private", files=[dict(file_path="a.txt", content=ref)])
        code, _, raw = exchange(origin, owner, "POST", path, payload)
        ledger.require(code == 201, "missing project snippet fixture")
        obj = ledger.decode(raw)
        ledger.require(numeric(obj["id"]) and obj["id"] not in handles.values() and obj["project_id"] == ids["project"]
                       and obj["title"] == payload["title"] and obj["visibility"] == "private"
                       and actor(obj["author"], "owner", ids), "wrong project snippet fixture")
        handles[ref] = obj["id"]


def pagination(req, headers, base, path, ids, handles):
    # OffsetHeaderBuilder merges the Grape parameters into each Link. The
    # awardable helper consumes note_id before the relation is paginated.
    query = {}
    if "page" in req:
        key = "snippet_id" if ":snippet_id" in req["id"] else "noteable_id"
        query[key] = str(handles[parent(req)])
        if req["name"] == "note.list":
            query.update(order_by="created_at", sort="desc", activity_filter="all_notes")
    project = PATH if req["role"] == "reporter" else ids["project"]
    return resource_pagination(dict(req, kind="project", query=query), headers, base, path, dict(project=project))


def read(origin, credentials, _commit, _pid, *, ids, handles):
    restart = bool(handles)
    if not restart:
        seed(origin, credentials["owner"], ids, handles)
    rows, snapshots = [], []
    for req in requests(restart):
        method, path = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        expected = req["expected"]
        save = expected == status == 201
        if expected == 201 and req["ref"] != "reply":
            ledger.require(save, "missing resource for subsequent requests")
        body, shape = valid(req, raw, ids, handles, save=save)
        media = headers.get("content-type", "").split(";")[0]
        fields = pagination(req, headers, origin.base, path, ids, handles)
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))) :]
