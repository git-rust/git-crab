"""T02. Project and inherited group badges, including restart readback."""
import http.client
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_branches as pages
import rest_client as client

MODE = "single_engine_badges"
FIXTURE = "private-group-badges"
STATE = "inherited-badges"
GROUP = "t02-badges"
PATH = GROUP + "/sample"
KINDS = ("group", "project")
ACTIONS = {"list": "GET ", "preview": "GET /render", "show": "GET /:badge_id",
           "create": "POST ", "edit": "PUT /:badge_id", "delete": "DELETE /:badge_id"}


def route(kind, action):
    method, suffix = ACTIONS[action].split(" ")
    return f"{method} /{kind}s/:id/badges{suffix}"


ROUTES = {route(k, a): f"badge.{k}.{a}" for k in KINDS for a in ACTIONS}
SOURCES = {
    "lib/api/helpers/pagination.rb": {7: "Gitlab::Pagination::OffsetPagination.new(self)"},
    "lib/gitlab/pagination/offset_pagination.rb": {93: "Gitlab::Pagination::OffsetHeaderBuilder.new(",
                                                  117: "[paginated_data.total_pages, 1].max"},
    "lib/gitlab/pagination/offset_header_builder.rb": {60: "query_params = params.merge(",
                                                       66: "@params || request_context.params"},
    "lib/api/api.rb": {254: "mount ::API::Badges"},
    "lib/api/badges.rb": {
        24: "%w[group project].each", 49: 'get ":id/badges"', 54: "badges = badges.with_name(name)",
        74: 'get ":id/badges/render"', 106: 'get ":id/badges/:badge_id"', 128: 'post ":id/badges"',
        155: 'put ":id/badges/:badge_id"', 183: 'delete ":id/badges/:badge_id"'},
    "app/models/badge.rb": {10: "'project_path' => :full_path", 13: "'project_id' => :id",
                            30: "default_scope { order_created_at_asc }"},
    "lib/api/helpers/badges_helpers.rb": {12: "source.project_badges.find(badge_id)"},
    "lib/api/entities/basic_badge_details.rb": {9: "expose :rendered_link_url,", 13: "expose :rendered_image_url,"},
    "lib/api/entities/badge.rb": {6: "expose :id,", 7: "expose :kind,"},
    "spec/requests/api/badges_spec.rb": {140: "expect(response).to have_gitlab_http_status(:forbidden)",
                                         152: "expect(response).to have_gitlab_http_status(:created)",
                                         166: "expect(response).to have_gitlab_http_status(:bad_request)",
                                         304: "expect(response).to have_gitlab_http_status(:not_found)",
                                         343: "expect(json_response.keys).to contain_exactly"},
}


def check_ce(repo):
    for name, lines in SOURCES.items():
        source = rest.git_blob(repo, ledger.CE, name).decode().splitlines()
        ledger.require(all(source[n-1].strip().startswith(prefix) for n, prefix in lines.items()),
                       "changed CE badge contract")


def fields(name):
    return dict(name=name, link_url="https://example.invalid/%{project_path}/details",
                image_url="https://example.invalid/%{project_id}/badge.svg")


def requests(reloaded):
    def item(kind, action, role, step, status, **extra):
        return dict(id=route(kind, action), kind=kind, action=action, step=step,
                    role=role, expected=status, **extra)

    for k in (() if reloaded else KINDS):
        # The group is written first. Its badge appears in project lists even
        # though project detail and mutation routes must never own that ID.
        yield item(k, "create", "anonymous", "anonymous", 401, payload=fields("Denied"))
        yield item(k, "create", "reporter", "denied", 403, payload=fields("Denied"))
        yield item(k, "create", "owner", "incomplete", 400, payload={"link_url": fields(None)["link_url"]})
        yield item(k, "create", "owner", "create", 201, ref=k, payload=fields("Old"))
        yield item(k, "create", "owner", "temporary", 201, ref=k+"-temp", payload=fields("Temp"))
        yield item(k, "edit", "reporter", "denied", 403, ref=k, payload={"name": "Denied"})
        yield item(k, "delete", "reporter", "denied", 403, ref=k)
        yield item(k, "edit", "owner", "rename", 200, ref=k, payload={"name": "Build " + k})
        yield item(k, "edit", "owner", "retry", 200, ref=k, payload={"name": "Build " + k})
        yield item(k, "delete", "owner", "delete", 204, ref=k+"-temp")
        yield item(k, "delete", "owner", "retry", 404, ref=k+"-temp")
    if not reloaded:
        yield item("project", "edit", "owner", "inherited", 404, ref="group", payload={"name": "Wrong"})
        yield item("project", "delete", "owner", "inherited", 404, ref="group")
    for k in KINDS:
        other = "project" if k == "group" else "group"
        yield item(k, "preview", "owner", "preview", 200)
        yield item(k, "preview", "reporter", "denied", 403)
        yield item(k, "preview", "anonymous", "anonymous", 401)
        yield item(k, "show", "reporter", "detail", 200, ref=k)
        yield item(k, "show", "reporter", "path", 200, ref=k, encoded=True)
        yield item(k, "show", "owner", "deleted", 404, ref=k+"-temp")
        yield item(k, "show", "owner", "other", 404, ref=other)
        for role in ("anonymous", "outsider"):
            yield item(k, "list", role, "private", 404)
            yield item(k, "show", role, "private", 404, ref=k)
        visible = ["group"] if k == "group" else list(KINDS)
        for page in range(1, len(visible)+1):
            yield item(k, "list", "reporter", "page-"+str(page), 200, page=page, visible=visible)
        for step, name, refs in (("filter", "Build "+k, [k]), ("case", "build "+k, []),
                                 ("old", "Old", []), ("inherited", "Build group", ["group"])):
            yield item(k, "list", "reporter", step, 200, page=1, visible=refs, name=name)


def digest():
    return ledger.digest(ledger.encode([list(requests(False)), list(requests(True))]))


def target(req, ids, handles):
    kind, action = req["kind"], req["action"]
    key = quote(PATH if kind == "project" else GROUP, safe="") if req.get("encoded") else str(ids[kind])
    method, path = req["id"].split()
    path = "/api/v4" + path.replace(":id", key)
    if ":badge_id" in path:
        path = path.replace(":badge_id", str(handles[req["ref"]]))
    if action == "preview":
        query = fields(None)
        del query["name"]
        path += "?" + urlencode(query)
    if "page" in req:
        query = dict(page=req["page"], per_page=1)
        if "name" in req:
            query["name"] = req["name"]
        path += "?" + urlencode(query)
    return method, path


def exchange(origin, token, method, path, payload):
    headers = {"Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=15)
    try:
        conn.request(method, path, None if payload is None else ledger.encode(payload), headers)
        response = conn.getresponse()
        raw = response.read(client.BOUND+1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete badge response")
        observed = {k: response.getheader(k) for k in client.CONTRACT_HEADERS if response.getheader(k) is not None}
        return response.status, observed, raw
    finally:
        conn.close()


def entity(pid, name, kind=None, number=None):
    row = fields(name)
    row.update(rendered_link_url=row["link_url"].replace("%{project_path}", PATH),
               rendered_image_url=row["image_url"].replace("%{project_id}", str(pid)))
    if kind:
        row.update(id=number, kind=kind)
    return row


def valid(req, raw, pid, handles):
    if req["expected"] == 204:
        return raw == b""
    try:
        body = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False
    if req["expected"] >= 400:
        key = "error" if req["expected"] == 400 else "message"
        return (isinstance(body, dict) and set(body) == {key} and isinstance(body[key], str)
                and bool(body[key]) and (key != "error" or "image_url" in body[key]))
    action, k = req["action"], req["kind"]
    if action == "list":
        visible = req["visible"][req["page"]-1:req["page"]]
        expected = [entity(pid, "Build "+kind, kind, handles[kind]) for kind in visible]
    elif action == "preview":
        expected = entity(pid, None)
    else:
        name = req["payload"]["name"] if action == "create" else "Build "+k
        expected = entity(pid, name, k, handles[req["ref"]])
    return ledger.encode(body) == ledger.encode(expected)


def pagination(req, headers, base, path, ids):
    got = {k: v for k, v in headers.items() if k != "content-type"}
    if "page" not in req:
        return sorted(got)
    params = {"id": str(ids[req["kind"]])}
    if "name" in req:
        params.update(name=req["name"])
    expected = pages.page_fields(req["page"], len(req["visible"]), per_page=1, **params)
    if "link" in got:
        got["link"] = pages.links(got["link"], base, path.partition("?")[0])
    values = {k.removeprefix("/headers/"): v for k, v in expected.items() if k.startswith("/headers/")}
    return sorted(k for k in got.keys() | values.keys() if k not in got or k not in values or got[k] != values[k])


def project(req, status, media, headers, body):
    ledger.require(type(status) is int and 200 <= status <= 599 and type(media) is type(body) is bool
                   and isinstance(headers, list) and all(isinstance(k, str) for k in headers)
                   and headers == sorted(set(headers)) and set(headers) <= client.CONTRACT_HEADERS - {"content-type"},
                   "invalid badge observation")
    checks = {"status": status == req["expected"], "content-type": media, **dict.fromkeys(headers, False), "body": body}
    return dict(id=req["id"], role=req["role"], step=req["step"], status=status, media_ok=media,
                headers=headers, body_ok=body, differences=[k for k, v in checks.items() if not v])


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    rows, snapshots = [], []
    for req in requests(reloaded):
        method, path = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        if req["expected"] == 201:
            ledger.require(status == 201, "cannot seed badge")
            number = ledger.decode(raw)["id"]
            ledger.require(type(number) is int and number > 0 and number not in handles.values(), "invalid badge ID")
            handles[req["ref"]] = number
        media = headers.get("content-type", "").split(";")[0]
        mime = "" if req["expected"] == 204 else "application/json"
        rows.append(project(req, status, media == mime, pagination(req, headers, origin.base, path, ids),
                            valid(req, raw, ids["project"], handles)))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))):]
