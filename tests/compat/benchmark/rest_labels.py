"""T02. Inherited and promoted labels, subscriptions and legacy collection writes."""
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_branches as pages
from rest_client import resource_exchange as exchange, resource_projection as project

MODE = "single_engine_labels"
FIXTURE = "private-group-labels"
STATE = "promoted-labels"
GROUP = "t02-labels"
GUEST = "labelguest"
PATH = GROUP + "/sample"
ACTIONS = dict(list="GET ", show="GET /:name", edit="PUT /:name", remove="DELETE /:name",
               update="PUT ", delete="DELETE ", subscribe="POST /:subscribable_id/subscribe",
               unsubscribe="POST /:subscribable_id/unsubscribe")
KINDS = {"group": dict(ACTIONS, create="POST "),
         "project": dict(ACTIONS, promote="PUT /:name/promote", legacy="PUT /promote")}


def route(kind, action):
    method, suffix = KINDS[kind][action].split(" ")
    return f"{method} /{kind}s/:id/labels{suffix}"


ROUTES = {route(k, a): f"label.{k}.{a}" for k in KINDS for a in KINDS[k]}
INITIAL = {"project": "Original project", "project-drop": "Discard project", "project-old": "Legacy project",
           "move": "Coral shared", "move-old": "Delta shared", "archived": "Echo retired",
           "group": "Original group", "group-drop": "Discard group", "group-old": "Legacy group"}
FINAL = dict(INITIAL, group="Amber + team", project="Blue + team")
PROMOTIONS = {"move": "promoted", "move-old": "promoted-old"}
FINAL.update({target: INITIAL[key] for key, target in PROMOTIONS.items()})
GROUP_REFS = ["group", "promoted", "promoted-old"]
PROJECT_REFS = ["project", "archived"]
ALL = sorted(GROUP_REFS + PROJECT_REFS, key=FINAL.get)
SOURCES = {
    "spec/requests/api/group_labels_spec.rb": {614: "it 'does not let a guest create, update or delete a label'"},
    "lib/api/api.rb": {434: "mount ::API::GroupLabels", 437: "mount ::API::Labels",
                       453: "mount ::API::Subscriptions"},
    "lib/api/group_labels.rb": {9: "before { authenticate!", 50: "get ':id/labels'", 75: "get ':id/labels/:name'",
                                88: "post ':id/labels'", 104: "put ':id/labels'", 117: "delete ':id/labels'",
                                131: "put ':id/labels/:name'", 144: "delete ':id/labels/:name'"},
    "lib/api/labels.rb": {12: "before { authenticate!", 46: "get ':id/labels'", 61: "get ':id/labels/:name'",
                          75: "post ':id/labels'", 93: "put ':id/labels'", 110: "delete ':id/labels'",
                          125: "put ':id/labels/promote'", 141: "put ':id/labels/:name'",
                          155: "delete ':id/labels/:name'", 168: "put ':id/labels/:name/promote'"},
    "lib/api/helpers/label_helpers.rb": {44: "present paginate(", 61: "conflict!", 124: "render_api_error!",
                                        127: "authorize! :promote_label", 135: "present group_label"},
    "lib/api/subscriptions.rb": {36: "type: 'labels'", 47: "type: 'labels'", 83: "not_modified!",
                                 85: "resource.subscribe", 103: "not_modified!", 105: "resource.unsubscribe"},
    "app/services/labels/promote_service.rb": {14: "group_label = find_or_create_group_label",
                                              18: "destroy_project_labels", 103: "new_label = GroupLabel.create_with"},
    "lib/api/entities/label_basic.rb": {11: "expose :description_html", 19: "expose :archived"},
    "lib/gitlab/pagination/offset_header_builder.rb": {60: "query_params = params.merge(",
                                                       66: "@params || request_context.params"},
}


def schemas():
    fields = dict(id={"type": "integer"}, name={"type": "string"}, color={"type": "string"},
                  text_color={"type": "string"}, description={"type": ["string", "null"]}, subscribed={"type": "boolean"})
    count = dict.fromkeys(("open_issues_count", "closed_issues_count", "open_merge_requests_count"), {"type": "integer"})
    extra = dict(priority={"type": ["integer", "null"]}, is_project_label={"type": "boolean"})
    return {
        "label.json": dict(type="object", properties=fields),
        "project_label.json": dict(type="object", allOf=[{"$ref": "label.json"}, dict(type="object", properties=extra)]),
        "label_with_counts.json": dict(type="object", allOf=[{"$ref": "label.json"}, dict(type="object", properties=count)]),
        "project_label_with_counts.json": dict(type="object", allOf=[
            {"$ref": "project_label.json"}, {"$ref": "label_with_counts.json"}]),
    }


def check_ce(repo):
    for path, lines in SOURCES.items():
        source = rest.git_blob(repo, ledger.CE, path).decode().splitlines()
        ledger.require(all(source[n-1].strip().startswith(prefix) for n, prefix in lines.items()),
                       "changed CE label API")
    for name, schema in schemas().items():
        path = "spec/fixtures/api/schemas/public_api/v4/labels/" + name
        ledger.require(ledger.decode(rest.git_blob(repo, ledger.CE, path)) == schema, "changed CE label schema")


def create(ref):
    return dict(name=INITIAL[ref], color="#123456", description="Original", archived=ref == "archived")


def item(kind, action, role, step, expected, **extra):
    return dict(id=route(kind, action), kind=kind, action=action, role=role, step=step, expected=expected, **extra)


def writes():
    for ref in ("group", "group-drop", "group-old"):
        yield item("group", "create", "owner", ref, 201, ref=ref, payload=create(ref))
    yield item("group", "create", "guest", "forbidden", 403, payload=dict(name="Guest", color="#112233"))
    yield item("group", "create", "owner", "duplicate", 409, payload=create("group"))
    yield item("group", "create", "owner", "no-color", 400, payload={"name": "Broken"})
    for kind in KINDS:
        yield item(kind, "edit", "owner", "rename", 200, ref=kind, payload=dict(new_name=FINAL[kind]))
        yield item(kind, "update", "owner", "by-name", 200, ref=kind,
                   payload=dict(name=FINAL[kind], description="Updated"))
        yield item(kind, "edit", "guest", "forbidden", 403, ref=kind, payload=dict(description="Unauthorized"))
        yield item(kind, "edit", "owner", "empty", 400, ref=kind, payload={})
        yield item(kind, "edit", "outsider", "hidden", 404, ref=kind, payload=dict(description="Unauthorized"))
        for action, suffix in (("remove", "-drop"), ("delete", "-old")):
            ref = kind + suffix
            addressing = dict(ref=ref) if action == "remove" else dict(payload=dict(name=INITIAL[ref]))
            for role, step, status in (("outsider", "hidden", 404), ("guest", "forbidden", 403),
                                       ("owner", "remove", 204), ("owner", "retry", 404)):
                yield item(kind, action, role, step, status, **addressing)
        for action in ("subscribe", "unsubscribe"):
            yield item(kind, action, "anonymous", "anonymous", 401, ref=kind)
            yield item(kind, action, "outsider", "hidden", 404, ref=kind)
            yield item(kind, action, "reporter", "apply", 201, ref=kind)
            yield item(kind, action, "reporter", "repeat", 304, ref=kind)
        yield item(kind, "subscribe", "reporter", "persist", 201, ref=kind)
    for action, ref in (("promote", "move"), ("legacy", "move-old")):
        payload = dict(name=INITIAL[ref]) if action == "legacy" else {}
        for role, step, code in (("outsider", "hidden", 404), ("owner", "apply", 200), ("owner", "repeat", 404)):
            yield item("project", action, role, step, code, ref=ref, payload=payload)


def requests(reloaded):
    if not reloaded:
        yield from writes()
    for kind in KINDS:
        for role, status in (("anonymous", 401), ("outsider", 404)):
            yield item(kind, "list", role, "hidden", status)
            yield item(kind, "show", role, "hidden", status, ref=kind)
        yield item(kind, "show", "guest", "read", 200, ref=kind)
        yield item(kind, "show", "owner", "unsubscribed", 200, ref=kind)
        yield item(kind, "show", "reporter", "by-name", 200, ref=kind, by_name=True, encoded=True)
        for suffix in ("-drop", "-old"):
            yield item(kind, "show", "owner", "deleted"+suffix, 404, ref=kind+suffix)
        for ref in PROMOTIONS.values():
            yield item(kind, "show", "reporter", ref, 200, ref=ref, by_name=True)
        visible = GROUP_REFS if kind == "group" else ALL
        for page in range(1, len(visible)+2):
            yield item(kind, "list", "reporter", "page-"+str(page), 200, page=page, visible=visible,
                       query=dict(with_counts="true"))
        for step, search, matches in (("filtered", "SHARED", ["promoted", "promoted-old"]), ("empty", "none", [])):
            for page in range(1, len(matches)+2):
                yield item(kind, "list", "owner", step+str(page), 200, page=page, visible=matches,
                           query=dict(search=search))
    for ref in PROMOTIONS:
        yield item("project", "show", "owner", "old-"+ref, 404, ref=ref)
    for ref in GROUP_REFS:
        yield item("project", "show", "owner", "without-"+ref, 404, ref=ref, by_name=True,
                   query=dict(include_ancestor_groups="false"))
    for kind, step, query, refs in (
        ("project", "own", dict(include_ancestor_groups="false"), PROJECT_REFS),
        ("project", "archived", dict(archived="true"), ["archived"]),
        ("group", "combined", dict(only_group_labels="false"), ALL),
    ):
        for page in range(1, len(refs)+2):
            yield item(kind, "list", "owner", step+str(page), 200, page=page, visible=refs, query=query)


def digest():
    return ledger.digest(ledger.encode([INITIAL, FINAL, [create(k) for k in INITIAL],
                                        list(requests(False)), list(requests(True))]))


def target(req, ids, handles):
    method, url = req["id"].split()
    key = req["kind"]
    address = quote(PATH if key == "project" else GROUP, safe="") if req.get("encoded") else str(ids[key])
    url = "/api/v4" + url.replace(":id", address)
    if ":name" in url or ":subscribable_id" in url:
        ref = req["ref"]
        name = quote(FINAL[ref], safe="") if req.get("by_name") else str(handles[ref])
        url = url.replace(":name", name).replace(":subscribable_id", name)
    params = dict(req.get("query", {}))
    if "page" in req:
        params.update(page=req["page"], per_page=1)
    return method, url + ("?" + urlencode(params) if params else "")


def entity(req, ref, handles):
    action = req["action"]
    group = req["kind"] == "group" or action in ("promote", "legacy")
    subscribed = req["role"] == "reporter" and ref in KINDS and action != "unsubscribe"
    result = create(next((key for key, new in PROMOTIONS.items() if new == ref), ref))
    if ref in KINDS and action != "create":
        result.update(name=FINAL[ref])
        if action != "edit":
            result.update(description="Updated")
    result.update(id=handles[ref], text_color="#FFFFFF", description_html=result["description"], subscribed=subscribed)
    if not group:
        result.update(priority=None, is_project_label=ref not in GROUP_REFS)
    if req.get("query", {}).get("with_counts") == "true":
        result.update(open_issues_count=0, closed_issues_count=0, open_merge_requests_count=0)
    return result


def valid(req, raw, handles):
    status = req["expected"]
    if status in (204, 304):
        return raw == b""
    try:
        body = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False
    if status >= 400:
        key = "error" if status == 400 else "message"
        return (isinstance(body, dict) and body.keys() == {key} and isinstance(body[key], str) and bool(body[key])
                and (status != 400 or ("color" if req["action"] == "create" else "new_name") in body[key]))
    if req["action"] == "list":
        page = req["page"]
        visible = req["visible"][page-1:page]
        if any(ref not in handles for ref in visible):
            return False
        expected = [entity(req, ref, handles) for ref in visible]
    else:
        ref = req["ref"]
        if req["action"] in ("promote", "legacy"):
            new = PROMOTIONS[ref]
            if new not in handles or handles[new] == handles[ref]:
                return False
            ref = new
        if ref not in handles:
            return False
        expected = entity(req, ref, handles)
    return ledger.encode(expected) == ledger.encode(body)


def pagination(req, headers, base, path, ids):
    got = {key: value for key, value in headers.items() if key != "content-type"}
    if "page" not in req:
        return sorted(got)
    expected = pages.page_fields(req["page"], len(req["visible"]), per_page=1, id=str(ids[req["kind"]]), **req["query"])
    if "link" in got:
        got["link"] = pages.links(got["link"], base, path.partition("?")[0])
    values = {k.removeprefix("/headers/"): v for k, v in expected.items() if k.startswith("/headers/")}
    return sorted(k for k in got.keys() | values.keys() if k not in values or got.get(k) != values[k])


def remember(raw, handles, ref, *, prior=None):
    number = ledger.decode(raw)["id"]
    ledger.require(type(number) is int and number > 0 and ref not in handles
                   and all(k == prior or n != number for k, n in handles.items()), "invalid label identity")
    handles[ref] = number


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    rows, snapshots = [], []
    if not reloaded:
        for ref in PROJECT_REFS + ["project-drop", "project-old", *PROMOTIONS]:
            status, _, raw = exchange(origin, credentials["owner"], "POST",
                                      f"/api/v4/projects/{ids['project']}/labels", create(ref))
            ledger.require(status == 201, "project label setup")
            remember(raw, handles, ref)
            seed = dict(kind="project", action="create", role="owner")
            ledger.require(ledger.encode(entity(seed, ref, handles)) == ledger.encode(ledger.decode(raw)),
                           "wrong project label setup")
    for req in requests(reloaded):
        method, path = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        if req["action"] == "create" and req["expected"] == 201:
            ledger.require(status == 201, "group label setup")
            remember(raw, handles, req["ref"])
        if req["action"] in ("promote", "legacy") and req["expected"] == status == 200:
            remember(raw, handles, PROMOTIONS[req["ref"]], prior=req["ref"])
        mime = "" if req["expected"] in (204, 304) else "application/json"
        media = headers.get("content-type", "").split(";")[0]
        rows.append(project(req, status, media == mime, pagination(req, headers, origin.base, path, ids),
                            valid(req, raw, handles)))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))):]
