"""Personal and project snippet files, visibility and cross-route readback."""

from urllib.parse import quote

import ledger
import oracle
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-snippets"
PATH = GROUP + "/sample"
MODE = "single_engine_snippet_files"
FIXTURE = "private-project-personal-snippets"
STATE = "public-private-moved-removed"
PUBLIC_SSH = "2222"
ROLES = ("owner", "reporter", "outsider", "anonymous")
USERS = {"owner": "swap-lab", "reporter": "reporter", "outsider": "outsider"}
MAIN = "a.txt"
EXTRA = "z/old.txt"
MOVED = "z/new.txt"
TITLE = "Same title"
PUBLIC = "public"
PERSONAL = "personal"
PROJECT = "project"
PINS = {
    "lib/api/snippets.rb": "f1d198dffe49e82584dd5340aab844c7fb05ee719ef90d44fb8393ecc5a4aec5",
    "lib/api/project_snippets.rb": "562c7faababd50f12f3ef39b61a945a6a1e9495bcce924a93665861d13c476d0",
    "lib/api/entities/basic_snippet.rb": "b465afe7659427d9cb44460f126d200813af2bb0421c4a2d1de03b6d1a9f7e28",
    "lib/api/entities/snippet.rb": "57271d3c7949620b4541c521393df4c1dfa354eacc5803d0f4fc439f84d66638",
    "lib/api/entities/project_snippet.rb": "69e0cb1d7e019d750b850a93386a1a5b500846c8e38df6b580a224c5ce38e9f5",
    "lib/api/entities/personal_snippet.rb": "5d0ba961c047adff966062037cac1da56f720e45f9ccecbe6a09c11fd7aabea3",
    "lib/api/helpers/snippets_helpers.rb": "71362ee4a95a7eac7e939d942eb7ab6cf6d7fac74b7d64e642ca2b892bae9cf8",
    "app/policies/project_snippet_policy.rb": "c3f896161e7f38d5e38c2e094efa8b51c9bba1e47e13aa06b4c67bbc080c0b96",
    "config/authz/roles/reporter.yml": "87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211",
    "spec/requests/api/snippets_spec.rb": "cdf7d536d8d7aa34c2d6da97e30d2d3879e85e3d8c83795941b4cb858565a467",
    "spec/requests/api/project_snippets_spec.rb": "b212f60b69907a3873b5f612e0c491ea27567e2c38817c54dbefde4e28bcb96b",
    "spec/fixtures/api/schemas/public_api/v4/snippets.json": "eeba0d56d9a30c3790d5c5830b1fc39824479e1711955a61b27e14ee0db53c9a",
    "app/finders/snippets_finder.rb": "919fc00ad9bcf5e4e96dee0c8431019072de8880b6857f4baa04e4d7db5de080",
}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed snippet source"
        )


def route(kind, action):
    root = "/projects/:id/snippets" if kind == PROJECT else "/snippets"
    detail = root + ("/:snippet_id" if kind == PROJECT else "/:id")
    return {
        "list": "GET " + root,
        "all": "GET /snippets/all",
        "public": "GET /snippets/public",
        "show": "GET " + detail,
        "create": "POST " + root,
        "edit": "PUT " + detail,
        "delete": "DELETE " + detail,
        "raw": "GET " + detail + "/raw",
        "file": "GET " + detail + "/files/:ref/:file_path/raw",
    }[action]


ROUTES = {
    route(kind, action): f"snippets.{kind}.{action}"
    for kind in (PROJECT, PERSONAL)
    for action in ("list", "create", "show", "edit", "delete", "raw", "file")
}
ROUTES.update({route(PERSONAL, k): "snippets.personal." + k for k in ("all", "public")})


def item(kind, action, step, ref=None, *, role="owner", expected=200, **opts):
    return dict(
        id=route(kind, action),
        kind=kind,
        action=action,
        ref=ref,
        step=step,
        role=role,
        expected=expected,
        **opts,
    )


def content(ref, extra=False, edited=False):
    return f"{ref} · " + ("вложение" if extra else "after" if edited else "before") + "\n"


def create(kind, ref, *, role="owner", expected=201):
    payload = dict(
        title=TITLE,
        visibility="public" if ref == PUBLIC else "private",
        description="source",
        files=[dict(file_path=MAIN, content=content(ref)), dict(file_path=EXTRA, content=content(ref, True))],
    )
    return item(kind, "create", "create." + ref, ref, role=role, expected=expected, payload=payload)


def writes():
    yield create(PERSONAL, PUBLIC)
    for kind in (PERSONAL, PROJECT):
        yield item(
            kind, "create", "missing.files", expected=400, payload=dict(title=TITLE, visibility="private")
        )
        yield create(kind, kind)
        yield create(kind, "denied", role="anonymous", expected=401)
        if kind == PROJECT:
            yield create(kind, "outside", role="outsider", expected=404)
        for role in ("reporter", "outsider") if kind == PERSONAL else ("reporter",):
            ref = kind + "." + role
            yield create(kind, ref, role=role)
            yield item(kind, "delete", "own.remove", ref, role=role, expected=204)
            yield item(kind, "show", "own.gone", ref, role=role, expected=404)
        temp = kind + ".drop"
        yield create(kind, temp)
        yield item(kind, "delete", "remove", temp, expected=204)
        yield item(kind, "delete", "retry", temp, expected=404)
        yield item(kind, "file", "before", kind, file=EXTRA)
        yield item(kind, "raw", "before", kind)
        changes = dict(
            description="edited",
            files=[
                dict(action="update", file_path=MAIN, content=content(kind, edited=True)),
                dict(action="move", previous_path=EXTRA, file_path=MOVED),
            ],
        )
        for role in ROLES[1:]:
            status = 401 if role == "anonymous" else 403 if kind == PROJECT and role == "reporter" else 404
            yield item(
                kind, "edit", "denied", kind, role=role, expected=status, payload=dict(description="rejected")
            )
            yield item(kind, "delete", "denied", kind, role=role, expected=status)
        yield item(kind, "show", "unchanged", kind)
        yield item(kind, "edit", "move", kind, edited=True, payload=changes, encoded=True)


def listings(role):
    for kind, action in ((PERSONAL, "list"), (PERSONAL, "all"), (PERSONAL, "public"), (PROJECT, "list")):
        if role == "anonymous" or kind == PROJECT and role == "outsider":
            yield item(kind, action, "denied", role=role, expected=401 if role == "anonymous" else 404)
            continue
        if kind == PROJECT:
            visible = [PROJECT]
        elif action == "public":
            visible = [PUBLIC]
        elif action == "list" and role != "owner":
            visible = []
        elif role == "owner":
            visible = [PROJECT, PERSONAL, PUBLIC]
        else:
            visible = [PROJECT, PUBLIC] if role == "reporter" else [PUBLIC]
        for page in range(1, len(visible) + 2):
            yield item(kind, action, f"page.{page}", role=role, visible=visible, page=page)


def requests(reloaded):
    if not reloaded:
        yield from writes()
    for role in ROLES:
        yield from listings(role)
        for kind, ref in ((PERSONAL, PUBLIC), (PERSONAL, PERSONAL), (PROJECT, PROJECT), (PERSONAL, PROJECT)):
            can_read = role == "owner" or ref == PUBLIC or (role == "reporter" and ref == PROJECT)
            for action in ("show", "raw", "file"):
                yield item(
                    kind,
                    action,
                    "final." + ref,
                    ref,
                    role=role,
                    expected=200 if can_read else 404,
                    edited=ref != PUBLIC,
                    encoded=True,
                    file=EXTRA if ref == PUBLIC else MOVED,
                )
    for kind in (PERSONAL, PROJECT):
        yield item(kind, "file", "removed", kind, file=EXTRA, expected=404)
        yield item(kind, "file", "missing.ref", kind, file=MOVED, branch="absent", expected=404)
        yield item(kind, "show", "deleted", kind + ".drop", expected=404)
    yield item(PROJECT, "show", "wrong.scope", PERSONAL, expected=404)


def digest():
    return ledger.digest(
        ledger.encode([PINS, PUBLIC_SSH, USERS, PATH, list(requests(False)), list(requests(True))])
    )


def target(req, ids, handles):
    method, path = req["id"].split()
    if req["kind"] == PROJECT:
        project = quote(PATH, safe="") if req.get("encoded") else str(ids[PROJECT])
        path = path.replace(":id", project)
    if req["ref"] and req["action"] != "create":
        slot = ":snippet_id" if req["kind"] == PROJECT else ":id"
        path = path.replace(slot, str(handles[req["ref"]]))
    if req["action"] == "file":
        path = path.replace(":ref", req.get("branch", "HEAD")).replace(
            ":file_path", quote(req["file"], safe="")
        )
    if "page" in req:
        path += f"?page={req['page']}&per_page=1"
    return method, "/api/v4" + path


def shape(row):
    fields = set(
        "id title description visibility author project_id created_at updated_at file_name web_url raw_url http_url_to_repo ssh_url_to_repo files imported imported_from".split()
    )
    if not isinstance(row, dict) or row.keys() != fields:
        return False
    if type(row["id"]) is not int or row["id"] <= 0 or type(row["imported"]) is not bool:
        return False
    if row["project_id"] is not None and type(row["project_id"]) is not int:
        return False
    author = row["author"]
    if (
        not isinstance(author, dict)
        or type(author.get("id")) is not int
        or not all(isinstance(author.get(k), str) for k in ("name", "username", "state", "web_url"))
        or "avatar_url" not in author
        or not isinstance(author["avatar_url"], (str, type(None)))
    ):
        return False
    files = row["files"]
    if not isinstance(files, list) or not all(
        isinstance(x, dict)
        and x.keys() == {"path", "raw_url"}
        and all(isinstance(v, str) for v in x.values())
        for x in files
    ):
        return False
    try:
        if (
            oracle.timestamp(row["created_at"], "/snippet")[0]
            > oracle.timestamp(row["updated_at"], "/snippet")[0]
        ):
            return False
    except oracle.Failure:
        return False
    return all(isinstance(row[k], str) for k in fields - {"id", "author", "project_id", "files", "imported"})


def entity(row, ref, edited, origin, ids, handles):
    author = ref.partition(".")[2] if ref.endswith((".reporter", ".outsider")) else "owner"
    prefix = PATH + "/" if ref.startswith(PROJECT) else ""
    ident = handles.get(ref)
    web = f"{origin}/{prefix}-/snippets/{ident}"
    git = f"{prefix}snippets/{ident}.git"
    files = [dict(path=name, raw_url=f"{web}/raw/main/{name}") for name in (MAIN, MOVED if edited else EXTRA)]
    return (
        row["id"] == ident
        and row["author"]["id"] == ids[author]
        and row["author"]["username"] == USERS[author]
        and row["author"]["state"] == "active"
        and row["author"]["web_url"] == origin + "/" + USERS[author]
        and row["project_id"] == (ids[PROJECT] if prefix else None)
        and row["title"] == TITLE
        and row["description"] == ("edited" if edited else "source")
        and row["visibility"] == ("public" if ref == PUBLIC else "private")
        and row["imported"] is False
        and row["imported_from"] == "none"
        and row["file_name"] == MAIN
        and row["files"] == files
        and row["web_url"] == web
        and row["raw_url"] == web + "/raw"
        and row["http_url_to_repo"] == origin + "/" + git
        and row["ssh_url_to_repo"] == f"ssh://git@127.0.0.1:{PUBLIC_SSH}/{git}"
    )


def valid(req, raw, origin, ids, handles, *, save=False):
    if req["expected"] == 204:
        return raw == b"", None
    positive = req["expected"] in (200, 201)
    if positive and req["action"] in ("raw", "file"):
        return raw == content(req["ref"], req["action"] == "file", req.get("edited", False)).encode(), None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if positive else None
    if req["expected"] == 400:
        return (
            isinstance(data, dict)
            and data.keys() == {"error"}
            and isinstance(data["error"], str)
            and all(field in data["error"].lower() for field in ("files", "content"))
        ), None
    if not positive:
        return (
            isinstance(data, dict)
            and data.keys() == {"message"}
            and isinstance(data["message"], str)
            and bool(data["message"].strip())
        ), None
    if "page" in req:
        page = req["page"]
        refs = req["visible"][page - 1 : page]
        checked = isinstance(data, list) and all(shape(x) for x in data)
        return checked and len(data) == len(refs) and all(
            entity(x, r, r != PUBLIC, origin, ids, handles) for x, r in zip(data, refs, strict=True)
        ), checked
    checked = shape(data)
    if save and req["action"] == "create":
        ledger.require(
            isinstance(data, dict)
            and type(data.get("id")) is int
            and data["id"] > 0
            and data["id"] not in handles.values()
            and req["ref"] not in handles,
            "ambiguous snippet ID",
        )
        handles[req["ref"]] = data["id"]
    return checked and entity(data, req["ref"], req.get("edited", False), origin, ids, handles), checked


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] and status in (200, 201) and req["action"] not in ("raw", "file")
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "invalid snippet shape verdict")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for req in requests(bool(handles)):
        method, path = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        if req["action"] == "create" and req["expected"] == 201:
            ledger.require(status == 201, "snippet fixture write")
        media = headers.get("content-type", "").split(";")[0]
        expected = (
            ""
            if req["expected"] == 204
            else "text/plain"
            if req["expected"] == 200 and req["action"] in ("raw", "file")
            else "application/json"
        )
        body, checked = valid(req, raw, origin.base, ids, handles, save=status == 201)
        fields = resource_pagination(dict(req, query={}), headers, origin.base, path, ids)
        rows.append(
            project(
                req, status, media == expected, fields, body, checked if status == req["expected"] else None
            )
        )
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))) :]
