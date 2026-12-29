"""Private issue links, subscriptions and each actor's personal work queue."""

from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
import rest_issuable_awards as parents
import rest_snippet_notes as common
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange

GROUP = parents.GROUP
PATH = parents.PATH
KINDS = parents.KINDS
BROWSER_PATH = {"issues": "work_items", "merge_requests": "merge_requests"}
MODE = "single_engine_subscriptions"
FIXTURE = "private-subscriptions"
STATE = "related-issues-and-personal-queues"
USERS = dict(parents.USERS, maintainer="labmaint")
MEMBERS = ("owner", "maintainer", "reporter")
ROLES = (*MEMBERS, "outsider", "anonymous")
ISSUE, REVIEW = "issues", "merge_requests"
DONE = {"owner": [ISSUE], "maintainer": [REVIEW, ISSUE], "reporter": [REVIEW], "outsider": []}
PINS = ledger.unique((path, sha) for sha, path in (
    ("8eb7d74c60e197387cb4da695a4545ab886f7857cf8a48cc564ce18b9f3b541f", "app/finders/merge_requests_finder.rb"),
    ("75ba0e25de3980183ebf5290cd7f7bd4527c7b2cbdf4f7171bb2eb765e78f53b", "app/finders/todos_finder.rb"),
    ("03be9a4fd9c68a77bf8a307972221a08181cfc0573474eab7f2c56b424d47dc3", "app/helpers/routing/projects_helper.rb"),
    ("432edd9bbb005c97bd4387499a3c30f59819b78dd97c23776d2d6474d68c9e5b", "app/models/concerns/issuable.rb"),
    ("2cfc5c4bbdc6ad57655200d61c5971f96859bd9e4b5203ca5e371cd8859fa645", "app/models/concerns/subscribable.rb"),
    ("6c9ebe34d7c2561846ac7d991ed25941ea10b0ce6413ecf96cd3679e6767126d", "app/models/group.rb"),
    ("c79e3df00f62ea3e240cdca3085c5c1458065f5c41fe0aab31d1ebade26e1d03", "app/models/issue.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("c4d7c7a28c7220a62bc1039754a2b282d39fa3a279aa1878c63ca15bc19e1895", "app/models/todo.rb"),
    ("fc9c59badc53bacedb562bd058021fdaa370e5436e777b9b579f768384a2e79d", "app/models/user.rb"),
    ("d76aca75f9589df700c4459f0415a8c3cb89aefd6d00ab336a301700c9b49f90", "app/policies/issue_policy.rb"),
    ("fae16088f2c4404cb28bcfe1dc907c88bd4d93fa000ae36c2c68337ecb64ceb8", "app/policies/merge_request_policy.rb"),
    ("8a10789b1f00f558459706281d9fe3b431f3dfccbd060078a5e67ffda63b5e00", "app/services/issuable_links/create_service.rb"),
    ("55931de9df05f286592a0aba0adf3b1b18adc2f21c3c9c08e05894a79da8a827", "app/services/issue_links/create_service.rb"),
    ("03366c7915fca83fdbfdab394df40de8a2e864c22906079f9739ce7dc4ef2c1f", "app/services/issue_links/destroy_service.rb"),
    ("1025c30b9c9bf7667b4011c2826f60ebe5deee2b4a6c8d87dbf40f06ea2b4573", "app/services/todo_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("b3f069280045f2b0ab44f6a6bdb4de0be0334b6925e7dc3bbb62a2b8552d2308", "config/feature_flags/gitlab_com_derisk/work_item_legacy_url.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("33d0148fe4a6ea633ecf89c9cd95326b2a06cb4fb1ff14c5d6d22c8d65e386d6", "lib/api/entities/issue.rb"),
    ("1c1649c290e0a63b9671ff2c730c8028301ef2d7b60c034fe9d4183bff313f62", "lib/api/entities/issue_basic.rb"),
    ("2b74dd20a00428c99b951e6e1addee055ddbd0f9550f12eaeca62d6d771cab68", "lib/api/entities/issue_link.rb"),
    ("08d9c2439b0d8c881eac4d84b595dd5efe21cec54626e6cb01657fcebcebe2be", "lib/api/entities/merge_request.rb"),
    ("f25df097028a5466bf3093433702a46a6110a7bd619980897a264763ffdf11df", "lib/api/entities/merge_request_basic.rb"),
    ("adf207ac461607aee0358bc08412f33865a4572256228deee6544167949d734d", "lib/api/entities/project_identity.rb"),
    ("c9f6a41facda37d085e24cd2c1913eefd02f7ebcb4faeb6b0f6945c4035c789c", "lib/api/entities/related_issue.rb"),
    ("9f80209cb787a161433f288202b03c91b26957f55e137d1ba8cd17acf6243c44", "lib/api/entities/todo.rb"),
    ("ccea5d284e6633476f5bbacdaf167bbbe42c4a427d08cd9662b7bdffc0b8b0da", "lib/api/entities/user_basic.rb"),
    ("b1da5eae3c425be2b626364381af79ca47e94ca964aee6bd893e247802ed4538", "lib/api/entities/user_counts.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("20b3887c1f64bbbb56b8b807377ff7c9f3a02a09c4568112cfe587dccbd46cc0", "lib/api/issue_links.rb"),
    ("83b34068ffca42aa32cafb5ca8bd4e7129e7bf99b210f283f0fd268a80801d55", "lib/api/issues.rb"),
    ("f60cef2a5ff49a6cc3b7f4b2ff05f3dac1c25720c6e6ab441c387a54742b0db0", "lib/api/merge_requests.rb"),
    ("5a87b34ae9979b532222140b0b47c66cdc29aeda8570fc134c81b0535406393b", "lib/api/pagination_params.rb"),
    ("92c611f84e25a4a79927ea55aa8c3cd8112126dd74975d60ce3072efe9d2a5c3", "lib/api/subscriptions.rb"),
    ("2ee68adb7e17e43651bf6e4dcbeb2e4584916b87888084bfea50e666a2e285b8", "lib/api/todos.rb"),
    ("4d9169df8f312d1d393f66f003b7cad0cecd022d6763d8fdf1576be14c89cbdf", "lib/api/user_counts.rb"),
    ("39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51", "lib/gitlab/pagination/offset_header_builder.rb"),
    ("c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25", "lib/gitlab/pagination/offset_pagination.rb"),
    ("1e944d45bdf0c3eef80869f0a85902cd33f154a5a3066cc86e51a8aaa9561fbc", "lib/gitlab/url_builder.rb"),
    ("91f5b631645b0641c58c3866ff6485a0f7a687098add9c604a31919c1bb05ee0", "lib/gitlab/work_items/issuable_links/error_message.rb"),
    ("4fad2f3163fdc6b4cf55259a98a30554b3806c782a340503596d67c0336875ec", "spec/fixtures/api/schemas/public_api/v4/issue.json"),
    ("fc8a29e5477be5f0e7bcc4edc66ec59fd77d0655ed2cb1b11866cbfeb097190c", "spec/fixtures/api/schemas/public_api/v4/issue_link.json"),
    ("133c9c7e6a66d37657155838a87930465ff553173e898a1d6122c4d917503366", "spec/fixtures/api/schemas/public_api/v4/merge_request.json"),
    ("b9e9670741f25dad470db2479a5199e70caa812a47abd97aed6535b4851dda59", "spec/fixtures/api/schemas/public_api/v4/merge_request_author.json"),
    ("333cb546e302e732670430c307a5c2e8babb0ec59f486486a619a073c3e95675", "spec/fixtures/api/schemas/public_api/v4/user/basic.json"),
    ("d0c35c8a02decb6088e58094b4b5af5806bd6b75bf6aa4d3b34d62ae3475c57b", "spec/models/issue_spec.rb"),
    ("61ca165917bd79b5aafed8070e290be0c3a30ebd92fc3faa286936514b5b4507", "spec/requests/api/branches_spec.rb"),
    ("d4dde339d038d4e2376a8dd05cf086221a70b253ce10a71ffcb30879b9a23ca5", "spec/requests/api/issue_links_spec.rb"),
    ("024631f740c6fa3daa44e43898dbc66003c3e7923e078ec69e13e7aee8c8a8d4", "spec/requests/api/issues/issues_spec.rb"),
    ("60dd27bf422c64f65f77fc6414b8b3be4d37709d52961b917c211a008b62bbdb", "spec/requests/api/merge_requests_spec.rb"),
    ("69ee36d2aa9a8485511f5cbfa38213c298b2399c4797ea6ad5dbe2ac002914d3", "spec/requests/api/todos_spec.rb"),
    ("fa576d3f74065f8e87b7106d5ef49d3a24b92ef5267a7cb6c1235c81e2cc63c6", "spec/requests/api/user_counts_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed personal work source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {326: "IssueLinks", 327: "Issues", 334: "MergeRequests",
                      403: "UserCounts", 453: "Subscriptions", 456: "Todos"}
            ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                           "missing personal work mount")


LINKS = "/projects/:id/issues/:issue_iid/links"
OPERATIONS = {
    "list": "GET /todos", "finish": "POST /todos/:id/mark_as_done", "clear": "POST /todos/mark_as_done",
    "counts": "GET /user_counts", "related": "GET " + LINKS, "link": "POST " + LINKS,
    "show": "GET " + LINKS + "/:issue_link_id", "remove": "DELETE " + LINKS + "/:issue_link_id",
}
for kind in KINDS:
    for action in ("subscribe", "unsubscribe", "todo"):
        key = kind[:-1] + "_iid" if action == "todo" else "subscribable_id"
        OPERATIONS[kind + "." + action] = f"POST /projects/:id/{kind}/:{key}/{action}"
ROUTES = {route: "personal." + name for name, route in OPERATIONS.items()}
DOMAINS = {key: ("W04" if "/issues/" in key else "W05" if "/merge_requests/" in key else
                 "W01" if key == "GET /user_counts" else "W06") for key in ROUTES}


def item(name, role, step, expected=200, **args):
    if expected in (401, 403, 404, 409):
        missing = "404 Project Not Found" if step == "denied" else "404 Not found"
        args["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: missing,
                                     409: "Issue(s) already assigned"}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, **args)


def subscriptions():
    # The author participates by default. Subscriptions to a merge request
    # require update access, but marking it as a to-do only requires read access.
    for kind in KINDS:
        for role in ROLES:
            commands = ["subscribe", "unsubscribe"]
            if role == "owner":
                commands.reverse()
            if role not in MEMBERS or kind == REVIEW and role == "reporter":
                for action in commands:
                    status = {"anonymous": 401, "outsider": 404, "reporter": 403}[role]
                    yield item(kind + "." + action, role, "denied", status)
                continue
            for action in commands:
                name = kind + "." + action
                yield item(name, role, "change", 201)
                yield item(name, role, "repeat", 304)
                yield item(name, role, "absent", 404, absent=True)
            if kind == ISSUE:
                yield item(kind + "." + commands[0], role, "final", 201)


def page(role, step, visible, n=1, size=1, **filters):
    return item("list", role, step, page=n, per_page=size, visible=visible, filters=filters)


def work():
    for role in ROLES:
        yield item("clear", role, "empty", 401 if role == "anonymous" else 204)
        if role in MEMBERS:
            yield item("counts", role, "empty", count=0)
        for kind in KINDS:
            name = kind + ".todo"
            if role not in MEMBERS:
                yield item(name, role, "denied", 401 if role == "anonymous" else 404)
                continue
            yield item(name, role, "create", 201, kind=kind)
            yield item(name, role, "retry", 304)
            yield item(name, role, "absent", 404, absent=True)

    for role in ROLES:
        foreign = "maintainer" if role == "owner" else "owner"
        yield item("finish", role, "foreign", 401 if role == "anonymous" else 404, actor=foreign, kind=ISSUE)
    for role in MEMBERS:
        yield item("counts", role, "full", count=2)
        for n in (1, 2, 3):
            yield page(role, f"full.{n}", [REVIEW, ISSUE], n)
        yield page(role, "issue", [ISSUE], type="Issue")
        yield page(role, "review", [REVIEW], type="MergeRequest", action="marked")
        yield page(role, "combined", [REVIEW, ISSUE], size=100, project_id="$project",
                   group_id="$group", author_id="$" + role)
        yield page(role, "other.group", [], group_id="99999")
        yield page(role, "other.project", [], project_id="$other")
        other = "reporter" if role == "owner" else "owner"
        yield page(role, "other.author", [], author_id="$" + other)
        for step in ("single", "repeat"):
            yield item("finish", role, step, 201, actor=role, kind=DONE[role][0])
        yield item("counts", role, "one", count=1)
    yield item("clear", "maintainer", "remaining", 204)
    yield item("clear", "maintainer", "repeat", 204)
    yield item("list", "owner", "zero", 400, filters={"per_page": "0"},
               error={"error": "per_page has a value not allowed"})
    yield item("list", "owner", "malformed", 400, filters={"per_page": "a"},
               error={"error": "per_page is invalid"})
    for field in ("state", "type", "action"):
        yield item("list", "owner", "invalid." + field, 400, filters={field: "invalid"},
                   error={"error": field + " does not have a valid value"})


def relations():
    yield item("link", "owner", "missing", 400, error={"error": "target_issue_iid is missing"})
    yield item("link", "owner", "persistent", 201, ref="cross")
    yield item("link", "reporter", "temporary", 201, ref="temporary")
    for role in ROLES:
        if role not in MEMBERS:
            for name in ("link", "remove"):
                yield item(name, role, "denied", 401 if role == "anonymous" else 404, ref="cross")
        else:
            yield item("link", role, "conflict", 409, ref="cross")
            yield item("remove", role, "wrong.parent", 404, ref="cross", spare=True)
    yield item("show", "owner", "temporary", ref="temporary", spare=True)
    yield item("remove", "maintainer", "temporary", ref="temporary")
    yield item("remove", "maintainer", "retry", 404, ref="temporary")


def requests(reloaded):
    if not reloaded:
        yield from subscriptions()
        yield from work()
        yield from relations()
    for role in ROLES:
        if role == "anonymous":
            for name in ("list", "counts"):
                yield item(name, role, "denied", 401)
        else:
            pending = [k for k in (REVIEW, ISSUE) if role in MEMBERS and k not in DONE[role]]
            yield item("counts", role, "final", count=len(pending))
            for state, visible in (("pending", pending), ("done", DONE[role])):
                for n in range(1, len(visible) + 2):
                    yield page(role, f"{state}.{n}", visible, n, state=state)
            yield page(role, "default", pending, size=100)
        for name in ("show", "related"):
            if role in MEMBERS:
                yield item(name, role, "forward", ref="cross")
                yield item(name, role, "reverse", ref="cross", other=True)
            else:
                yield item(name, role, "denied", 401 if role == "anonymous" else 404, ref="cross")
    yield item("show", "owner", "wrong.parent", 404, ref="cross", spare=True)
    yield item("show", "owner", "gone", 404, ref="temporary")
    yield item("related", "owner", "empty", spare=True)


def digest():
    return ledger.digest(ledger.encode([PINS, ROUTES, DOMAINS, USERS, PATH, KINDS, BROWSER_PATH,
                                        list(requests(False)), list(requests(True))]))


def seed(api, origin, owner, ids):
    other = api(origin, owner, f"/projects/{ids['other']}/issues/1")
    spare = api(origin, owner, f"/projects/{ids['project']}/issues", dict(title="Spare"))
    for row, name, project, iid in ((other, "other_issue", "other", 1), (spare, "spare", "project", 2)):
        ledger.require(common.numeric(row["id"]) and row["iid"] == iid and row["project_id"] == ids[project]
                       and row["title"] == ("Issue" if iid == 1 else "Spare"), "wrong related issue")
        ids[name] = row["id"]
    ledger.require(len({ids[ISSUE], ids["spare"], ids["other_issue"]}) == 3, "ambiguous issue IDs")


def query(req, ids):
    return {k: str(ids[v[1:]]) if v.startswith("$") else v for k, v in req.get("filters", {}).items()}


def target(req, ids, handles):
    method, path = req["id"].split()
    payload = None
    if req["name"] == "finish":
        path = path.replace(":id", str(handles["todo", req["actor"], req["kind"]]))
    elif ":id" in path:
        path = path.replace(":id", quote(parents.project_key(req, ids), safe=""))
        iid = 99999 if req.get("absent") else 2 if req.get("spare") else ids["iid"]
        for key in (":issue_iid", ":merge_request_iid", ":subscribable_id"):
            path = path.replace(key, str(iid))
        if ":issue_link_id" in path:
            path = path.replace(":issue_link_id", str(handles["link", req["ref"]]))
        if req["name"] == "link":
            payload = dict(target_project_id=ids["other"])
            if req["step"] != "missing":
                payload["target_issue_iid"] = 1
            if req.get("ref") == "temporary":
                payload = dict(target_project_id=ids["project"], target_issue_iid=2, link_type="relates_to")
    params = query(req, ids)
    if "page" in req:
        params.update(page=req["page"], per_page=req["per_page"])
    return method, "/api/v4" + path + ("?" + urlencode(params) if params else ""), payload


def dates(row, prefix=""):
    try:
        return oracle.timestamp(row.get(prefix + "created_at"), "/created_at")[0] <= oracle.timestamp(
            row.get(prefix + "updated_at"), "/updated_at")[0]
    except oracle.Failure:
        return False


def actor(row, role, ids):
    return (isinstance(row, dict) and common.numeric(row.get("id")) and row["id"] == ids[role]
            and row.get("username") == USERS[role])


def basic(user):
    return (isinstance(user, dict) and common.numeric(user.get("id"))
            and all(isinstance(user.get(k), str) for k in ("name", "username", "state"))
            and parents.uri(user.get("web_url"))
            and (user.get("avatar_url", "") is None or parents.uri(user.get("avatar_url"))))


def parent_schema(row, kind, *, source_branch="reaction"):
    # Required public_api/v4 fields, restricted to unassigned open parents
    # without labels, milestones or votes. Issue and MR authors differ.
    if not (isinstance(row, dict) and dates(row) and basic(row.get("author"))
            and all(common.numeric(row.get(k)) for k in ("id", "iid", "project_id"))
            and all(isinstance(row.get(k), str) for k in ("state", "title"))
            and row.get("labels") == [] and row.get("milestone", "") is None and parents.uri(row.get("web_url"))
            and isinstance(row.get("description", False), (str, type(None)))
            and all(type(row.get(k)) is int and row[k] == 0 for k in ("user_notes_count", "upvotes", "downvotes"))):
        return False
    if kind == ISSUE:
        return (row.get("assignees") == [] and row.get("due_date", "") is None and row.get("confidential") is False
                and row["author"].get("locked") is False and parents.uri(row["author"].get("avatar_url")))
    return (row["author"].get("bot") is False and row.get("assignee", "") is None
            and row.get("source_branch") == source_branch and row.get("target_branch") == "main"
            and all(common.numeric(row.get(k)) and row[k] == row["project_id"]
                    for k in ("source_project_id", "target_project_id"))
            and all(type(row.get(k)) is bool for k in ("merge_when_pipeline_succeeds", "work_in_progress", "squash"))
            and all(isinstance(row.get(k, ""), (bool, type(None)))
                    for k in ("should_remove_source_branch", "force_remove_source_branch"))
            and row.get("merge_commit_sha", "") is None
            and all(isinstance(row.get(k), str) for k in ("sha", "merge_status")))


def parent(row, kind, ids, base):
    other = kind == "other_issue"
    resource = REVIEW if kind == REVIEW else ISSUE
    path = GROUP + "/other" if other else PATH
    iid = 2 if kind == "spare" else ids["iid"]
    expected = dict(id=ids[kind], project_id=ids["other" if other else "project"], iid=iid)
    return (isinstance(row, dict) and all(common.numeric(row.get(k)) and row[k] == v for k, v in expected.items())
            and row.get("title") == ("Spare" if iid == 2 else KINDS[resource])
            and row.get("state") == "opened" and actor(row.get("author"), "owner", ids)
            and row.get("web_url") == f"{base}/{path}/-/{BROWSER_PATH[resource]}/{iid}")


def todo_schema(row, kind):
    project = row.get("project")
    if not isinstance(project, dict):
        return False
    try:
        oracle.timestamp(project.get("created_at"), "/project/created_at")
    except oracle.Failure:
        return False
    return (row.keys() == {"id", "author", "body", "action_name", "target", "target_type", "target_url",
                           "project", "state", "created_at", "updated_at"}
            and common.numeric(row["id"]) and dates(row) and basic(row["author"])
            and row["state"] in ("done", "pending") and row["target_type"] == KINDS[kind]
            and parents.uri(row["target_url"]) and isinstance(row["body"], str)
            and project.keys() == {"id", "description", "name", "name_with_namespace", "path",
                                   "path_with_namespace", "created_at"}
            and isinstance(project["description"], (str, type(None)))
            and parent_schema(row["target"], kind))


def todo(row, role, kind, state, ids, handles, base):
    key = ("todo", role, kind)
    project = row.get("project")
    return (common.identity(row, key, handles) and row["created_at"] == handles["created", role, kind]
            and actor(row.get("author"), role, ids) and row.get("state") == state
            and row.get("body") == row.get("target_type") == KINDS[kind] and row.get("action_name") == "marked"
            and isinstance(project, dict) and common.numeric(project.get("id")) and project["id"] == ids["project"]
            and project.get("name") == project.get("path") == "sample" and project.get("path_with_namespace") == PATH
            and project.get("name_with_namespace") == GROUP + " / sample"
            and parent(row.get("target"), kind, ids, base) and row.get("target_url") == row["target"]["web_url"])


def remember(req, row, handles):
    if req["name"] == "link":
        key = ("link", req["ref"])
    else:
        key = ("todo", req["role"], req["kind"])
    ledger.require(isinstance(row, dict) and common.numeric(row.get("id")) and key not in handles
                   and all(value != row["id"] for old, value in handles.items() if old[0] == key[0]),
                   "missing or repeated personal resource handle")
    handles[key] = row["id"]
    if key[0] == "todo":
        handles["created", req["role"], req["kind"]] = row.get("created_at")


def links(req, obj, ids, handles, base):
    if req["name"] == "related":
        if req.get("spare"):
            return obj == [], isinstance(obj, list)
        if not isinstance(obj, list) or len(obj) != 1 or not isinstance(obj[0], dict):
            return False, False
        row = obj[0]
        other = ISSUE if req.get("other") else "other_issue"
        return (parent(row, other, ids, base) and common.numeric(row.get("issue_link_id"))
                and row["issue_link_id"] == handles["link", "cross"] and row.get("link_type") == "relates_to"
                and dates(row, "link_"), parent_schema(row, ISSUE))
    target = "spare" if req["ref"] == "temporary" else "other_issue"
    source_row, target_row = obj.get("source_issue"), obj.get("target_issue")
    return (common.numeric(obj.get("id")) and obj["id"] == handles["link", req["ref"]]
            and obj.get("link_type") == "relates_to" and parent(source_row, ISSUE, ids, base)
            and parent(target_row, target, ids, base),
            parent_schema(source_row, ISSUE) and parent_schema(target_row, ISSUE))


def valid(req, raw, ids, handles, base, *, save=False):
    if req["expected"] in (204, 304):
        return raw == b"", None
    try:
        obj = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "error" in req else False
    if "error" in req:
        return obj == req["error"], None
    name, role = req["name"], req["role"]
    if save:
        remember(req, obj, handles)
    if name not in ("list", "related") and not isinstance(obj, dict):
        return False, False
    if name == "counts":
        # Both authored merge requests are open with no reviewer (User#assigned_open_merge_requests_count).
        assigned = 2 if role == "owner" else 0
        counts = dict(todos=req["count"], merge_requests=assigned, assigned_issues=0, assigned_merge_requests=assigned,
                      review_requested_merge_requests=0)
        shape = obj.keys() == counts.keys() and all(type(v) is int for v in obj.values())
        return shape and obj == counts, shape
    if name in ("related", "link", "show", "remove"):
        return links(req, obj, ids, handles, base)
    if name == "list":
        if not isinstance(obj, list) or not all(isinstance(row, dict) for row in obj):
            return False, False
        size, n = req["per_page"], req["page"]
        visible = req["visible"][(n - 1) * size:n * size]
        state = req["filters"].get("state", "pending")
        correct = len(obj) == len(visible)
        return (correct and all(todo(row, role, k, state, ids, handles, base) for row, k in zip(obj, visible)),
                correct and all(todo_schema(row, k) for row, k in zip(obj, visible)))
    if name == "finish" or name.endswith(".todo"):
        state = "done" if name == "finish" else "pending"
        return todo(obj, role, req["kind"], state, ids, handles, base), todo_schema(obj, req["kind"])
    kind, action = name.split(".")
    return (parent(obj, kind, ids, base) and obj.get("subscribed") is (action == "subscribe"),
            parent_schema(obj, kind))


def cross_check(req):
    return req["name"] == "counts" and req["step"] == "final" and req["role"] in MEMBERS


def alternate(origin, token, req, ids):
    role = req["role"]
    checks, evidence = [], []
    for kind in KINDS:
        key = quote(parents.project_key(req, ids), safe="")
        path = f"/api/v4/projects/{key}/{kind}/{ids['iid']}"
        status, headers, raw = exchange(origin, token, "GET", path, None)
        expected = (role == "owner") == (kind == REVIEW)
        try:
            row = ledger.decode(raw)
        except (ValueError, RecursionError):
            row = None
        checks.append(status == 200 and headers.get("content-type", "").split(";")[0] == "application/json"
                      and parent(row, kind, ids, origin.base) and row.get("subscribed") is expected)
        evidence.append([status, headers, ledger.digest(raw)])
    return all(checks), evidence


def project(req, status, media, headers, body, schema_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(alternate_ok) is bool if cross_check(req) else alternate_ok is None, "invalid parent verdict")
    if alternate_ok is False:
        row["differences"].append("alternate")
    return dict(row, alternate_ok=alternate_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for req in requests(bool(handles)):
        method, path, payload = target(req, ids, handles)
        token = credentials[req["role"]]
        status, headers, raw = exchange(origin, token, method, path, payload)
        expected = req["expected"]
        save = expected == 201 and (req["name"] == "link" or req["name"].endswith(".todo"))
        ledger.require(not save or status == 201, "missing personal resource for later requests")
        body, shape = valid(req, raw, ids, handles, origin.base, save=save)
        fields = resource_pagination(dict(req, kind="personal", query=query(req, ids)), headers, origin.base, path, {})
        media = headers.get("content-type", "").split(";")[0]
        other, detail = alternate(origin, token, req, ids) if cross_check(req) else (None, None)
        rows.append(project(req, status, media == ("" if expected in (204, 304) else "application/json"),
                            fields, body, shape if status == expected else None, other))
        snapshots.append([status, headers, ledger.digest(raw), detail])
    return rows, snapshots[-len(list(requests(True))):]
