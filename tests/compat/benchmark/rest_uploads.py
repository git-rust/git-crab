"""T02 project and group Markdown uploads on the private local REST fixture."""
from datetime import datetime
import http.client
import re

import ledger
import rest
import rest_client

MODE = "single_engine_markdown_uploads"
FIXTURE = "private-project-uploads"
STATE = "two-deleted-one-retained"
BASE = "/projects/:id/uploads"
CREATE, LIST = "POST "+BASE, "GET "+BASE
BY_ID, BY_NAME = LIST+"/:upload_id", LIST+"/:secret/:filename"
DROP_ID, DROP_NAME = "DELETE "+BASE+"/:upload_id", "DELETE "+BASE+"/:secret/:filename"
ROUTES = {CREATE: "upload", LIST: "uploads", BY_ID: "download.id", BY_NAME: "download.name",
          DROP_ID: "delete.id", DROP_NAME: "delete.name"}
GROUP_MODE = "single_engine_group_uploads"
GROUP_FIXTURE = "private-group-uploads"
GROUP_IDS = {key: key.replace("/projects/", "/groups/") for key in ROUTES}
GROUP_OPERATIONS = {group: project for project, group in GROUP_IDS.items()}
GROUP_ROUTES = {GROUP_IDS[key]: "group."+alias for key, alias in ROUTES.items()}
ALIASES = ROUTES | GROUP_ROUTES
KEEP, LEFT, RIGHT = "keep.bin", "left.bin", "right.bin"
CONTENT = {KEEP: bytes(range(256))*2048+b"\x00", LEFT: b"\x00left\xff", RIGHT: b"\x00right\xfe"}
ADMIN, READER = "maintainer", "reporter"


def check_ce(checkout, *, group=False):
    sources = {
        "lib/api/api.rb": {331: "mount ::API::MarkdownUploads"},
        "lib/api/markdown_uploads.rb": {
            21: "before { authenticate_non_get! }", 43: "resource :projects,",
            83: "post ':id/uploads'", 85: "authorize! :upload_file, project",
            108: "get ':id/uploads'", 109: "authorize! :admin_upload, user_project",
            130: "get ':id/uploads/:upload_id'", 133: "authorize! :admin_upload, user_project",
            163: "get ':id/uploads/:secret/:filename'", 164: "authorize! :read_upload, user_project",
            186: "delete ':id/uploads/:upload_id'", 187: "authorize! :destroy_upload, user_project",
            215: "delete ':id/uploads/:secret/:filename'", 216: "authorize! :destroy_upload, user_project"},
        "lib/api/entities/markdown_upload_admin.rb": {10: "expose :uploaded_by_user, as: :uploaded_by"},
        "spec/requests/api/markdown_uploads_spec.rb": {
            192: "expect(response).to have_gitlab_http_status(:created)",
            197: "expect(json_response['full_path']).to start_with",
            274: "expect_paginated_array_response(uploads.reverse.map(&:id))",
            425: "expect(response).to have_gitlab_http_status(:no_content)",
            475: "expect(response).to have_gitlab_http_status(:no_content)"},
    }
    if group:
        sources["lib/api/markdown_uploads.rb"] = {
            21: "before { authenticate_non_get! }", 232: "resource :groups,",
            275: "post ':id/uploads'", 277: "authorize! :upload_file, group",
            303: "get ':id/uploads'", 304: "authorize! :admin_upload, user_group",
            325: "get ':id/uploads/:upload_id'", 328: "authorize! :admin_upload, user_group",
            359: "get ':id/uploads/:secret/:filename'", 360: "authorize! :read_upload, user_group",
            382: "delete ':id/uploads/:upload_id'", 383: "authorize! :destroy_upload, user_group",
            411: "delete ':id/uploads/:secret/:filename'", 412: "authorize! :destroy_upload, user_group"}
        sources["spec/requests/api/markdown_uploads_spec.rb"] = {
            548: "expect(response).to have_gitlab_http_status(:created)",
            553: "expect(json_response['full_path']).to start_with",
            606: "expect_paginated_array_response(uploads.reverse.map(&:id))",
            698: "expect(response).to have_gitlab_http_status(:not_found)",
            757: "expect(response).to have_gitlab_http_status(:no_content)",
            795: "expect(response).to have_gitlab_http_status(:no_content)"}
    for path, checks in sources.items():
        lines = rest.git_blob(checkout, ledger.CE, path).decode().splitlines()
        ledger.require(all(lines[n-1].strip().startswith(text) for n, text in checks.items()),
                       "wrong CE Markdown upload source")


def requests(reloaded, *, group=False):
    def call(route, role, step, expected, name=KEEP):
        return dict(id=GROUP_IDS[route] if group else route, role=role, step=step, expected=expected, file=name)

    if not reloaded:
        yield call(CREATE, "anonymous", "unsigned", 401)
        yield call(CREATE, "outsider", "private", 404)
        for name in CONTENT:
            yield call(CREATE, READER, "upload."+name, 201, name)
        yield call(LIST, ADMIN, "newest", 200)
        for route, name in ((DROP_ID, LEFT), (DROP_NAME, RIGHT)):
            yield call(route, READER, "denied", 403, name)
            yield call(BY_ID, ADMIN, "retained."+name, 200, name)
            yield call(BY_NAME, READER, "retained."+name, 200, name)
            yield call(route, ADMIN, "remove", 204, name)
            yield call(route, ADMIN, "repeat", 404, name)
        if group:
            for route in (DROP_ID, DROP_NAME):
                yield call(route, ADMIN, "sibling", 404)
    if group:
        for route in (BY_ID, BY_NAME):
            yield call(route, ADMIN, "sibling", 404)
        yield call(LIST, ADMIN, "sibling", 200)
    for route in (LIST, BY_ID, BY_NAME):
        for role, expected in ((ADMIN, 200), (READER, 200 if route == BY_NAME else 403),
                               ("outsider", 404), ("anonymous", 404)):
            yield call(route, role, "survivor", expected)
    for route in (BY_ID, BY_NAME):
        for name in (LEFT, RIGHT):
            yield call(route, ADMIN, "removed."+name, 404, name)


def digest(*, group=False):
    return ledger.digest(ledger.encode(dict(initial=list(requests(False, group=group)),
                                            reloaded=list(requests(True, group=group)),
                                            files={k: ledger.digest(v) for k, v in CONTENT.items()})))


def multipart(name):
    boundary = "T02-Markdown-Boundary"
    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
              'Content-Type: application/octet-stream\r\n\r\n')
    return "multipart/form-data; boundary="+boundary, prefix.encode()+CONTENT[name]+f"\r\n--{boundary}--\r\n".encode()


def exchange(origin, token, method, path, file):
    conn = http.client.HTTPConnection("127.0.0.1", rest_client.endpoint(origin), timeout=12)
    headers = {"PRIVATE-TOKEN": token} if token else {}
    body = None
    if method == "POST":
        headers["Content-Type"], body = multipart(file)
    try:
        try:
            conn.request(method, path, body, headers)
        except BrokenPipeError:
            # A private endpoint may answer before the entire multipart body is sent.
            # Read that response once. A partial write can never establish an upload.
            if method != "POST":
                raise
            response = conn.getresponse()
            ledger.require(response.status >= 400, "incomplete multipart upload")
        else:
            response = conn.getresponse()
        raw = response.read(1024*1024+1)
        ledger.require(response.length in (None, 0), "truncated upload response")
        ledger.require(len(raw) <= 1024*1024, "oversized upload response")
        return response.status, response.getheader("Content-Type", "").split(";")[0], raw
    finally:
        conn.close()


def handle(row, name):
    ledger.require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
                   and isinstance(row.get("url"), str), "missing upload identity")
    match = re.fullmatch(r"/uploads/([a-f0-9]{32})/"+re.escape(name), row["url"])
    ledger.require(match is not None, "invalid private upload reference")
    return row["id"], match[1]


def listed(item, name, files, actor):
    if not isinstance(item, dict) or not isinstance(item.get("created_at"), str):
        return False
    uploader = item.get("uploaded_by")
    return (set(item) == {"id", "size", "filename", "created_at", "uploaded_by"}
            and datetime.fromisoformat(item["created_at"]).tzinfo is not None
            and type(item["id"]) is int and item["id"] == files[name][0]
            and item["filename"] == name and type(item["size"]) is int and item["size"] == len(CONTENT[name])
            and isinstance(uploader, dict) and type(uploader.get("id")) is int
            and uploader["id"] == actor and uploader.get("username") == READER)


def body_ok(req, raw, files, pid, actor):
    route, name, expected = req["id"], req["file"], req["expected"]
    scope = "group" if route in GROUP_ROUTES else "project"
    route = GROUP_OPERATIONS.get(route, route)
    if expected == 204:
        return not raw
    if expected == 200 and route in (BY_ID, BY_NAME):
        return raw == CONTENT[name]
    try:
        data = ledger.decode(raw)
        if expected >= 400:
            return isinstance(data, dict) and isinstance(data.get("message"), str) and bool(data["message"])
        if route == CREATE:
            number, secret = files[name]
            url = f"/uploads/{secret}/{name}"
            return data == dict(id=number, url=url, alt=name, full_path=f"/-/{scope}/{pid}"+url,
                                markdown=f"[{name}]({url})")
        if req["step"] == "sibling":
            return data == []
        names = (RIGHT, LEFT, KEEP) if req["step"] == "newest" else (KEEP,)
        return isinstance(data, list) and len(data) == len(names) and all(
            listed(row, key, files, actor) for row, key in zip(data, names, strict=True))
    except (ValueError, RecursionError):
        return False


def project(req, status, media_ok, valid):
    ledger.require(type(status) is int and 200 <= status <= 599 and type(media_ok) is type(valid) is bool,
                   "bad T02 response")
    checks = {"status": status == req["expected"], "content-type": media_ok, "body": valid}
    return dict(id=req["id"], role=req["role"], step=req["step"], status=status, media_ok=media_ok,
                body_ok=valid, differences=[key for key, ok in checks.items() if not ok])


def read(origin, credentials, _commit, pid, *, actor, files, groups=None):
    reloaded = bool(files)
    ledger.require(not reloaded or files.keys() == CONTENT.keys(), "incomplete upload fixture")
    rows, snapshots = [], []
    for req in requests(reloaded, group=groups is not None):
        route, name, expected = req["id"], req["file"], req["expected"]
        method = route.split()[0]
        if groups is None:
            target = pid
            path = f"/api/v4/projects/{target}/uploads"
        else:
            target = groups[1] if req["step"] == "sibling" else groups[0]
            path = f"/api/v4/groups/{target}/uploads"
            route = GROUP_OPERATIONS[route]
        if route in (BY_ID, DROP_ID):
            path += "/"+str(files[name][0])
        elif route in (BY_NAME, DROP_NAME):
            path += "/"+files[name][1]+"/"+name
        status, media, raw = exchange(origin, credentials[req["role"]], method, path, name)
        if expected == 201:
            ledger.require(status == 201, "unable to establish upload fixture")
            number, secret = handle(ledger.decode(raw), name)
            ledger.require(all(number != i and secret != s for i, s in files.values()), "reused upload identity")
            files[name] = number, secret
        binary = route in (BY_ID, BY_NAME) and expected == 200
        mime = "application/octet-stream" if binary else "" if expected == 204 else "application/json"
        rows.append(project(req, status, media == mime, body_ok(req, raw, files, target, actor)))
        snapshots.append([status, media, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True, group=groups is not None))):]


def cases_and_links(data, *, group=False):
    mode, routes, fixture = (GROUP_MODE, GROUP_ROUTES, GROUP_FIXTURE) if group else (MODE, ROUTES, FIXTURE)
    ledger.require(type(data["format_version"]) is int and data["format_version"] == 1
                   and data["mode"] == mode and data["routes"] == list(routes)
                   and re.fullmatch(r"17\.[0-9]+", data["postgres"]) and type(data["unchanged"]) is bool,
                   "unexpected upload capture")
    cases, links = {}, []
    for phase in ("initial", "reloaded"):
        batch = data[phase]
        ledger.require(isinstance(batch, list), "missing upload requests")
        for index, (req, row) in enumerate(zip(requests(phase == "reloaded", group=group), batch, strict=True)):
            ledger.require(row == project(req, row["status"], row["media_ok"], row["body_ok"]),
                           "changed upload selector or projection")
            route, role = req["id"], req["role"]
            key = f"t02.markdown.{routes[route]}.{role}"
            case = cases.setdefault(key, dict(case_id=key, domain="W06", config=fixture, role=role,
                                              data_state=STATE, client="rest-v4", driver="contract",
                                              legs=list(ledger.LEGS), steps=[]))
            step = phase+"."+req["step"]
            kind = "readback" if phase == "reloaded" else "read" if route.startswith("GET ") else "write"
            case["steps"].append(dict(id=step, kind=kind))
            links.append(dict(case_id=key, phase=phase, index=index, step=step, route=route,
                              expected=req["expected"], status=row["status"], differences=row["differences"]))
    if data["unchanged"]:
        ledger.require(data["initial"][-len(data["reloaded"]):] == data["reloaded"], "changed upload replay")
    failed = any(row["differences"] for row in links) or not data["unchanged"]
    ledger.require(data["outcome"] == ("difference" if failed else "local_match"), "changed upload verdict")
    return list(cases.values()), links
