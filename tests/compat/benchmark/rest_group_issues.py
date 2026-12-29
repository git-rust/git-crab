"""Private issue and merge request indexes, inherited visibility and statistics."""

from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
import rest_issuable_awards as parents
import rest_snippet_notes as common
import rest_subscriptions as personal
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange
from rest_variables import OPERATOR

GROUP = "t02-issue-index"
PATH = GROUP + "/sample"
GUEST = "indexguest"
MODE = "single_engine_group_issues"
FIXTURE = "nested-private-issues"
STATE = "visible-issues-and-reviews"
MEMBERS = (*personal.MEMBERS, "guest")
ROLES = (*MEMBERS, "outsider", "anonymous")
USERS = dict(personal.USERS, guest=GUEST)
ISSUE, REVIEW = personal.ISSUE, personal.REVIEW
PINS = ledger.unique((path, sha) for sha, path in (
    ("ea8fa08ae6eb56bb785edb7f8d046342d04f47a70940ce7788717a77fd9fc931", "app/finders/issuable_finder.rb"),
    ("2383b330058023bd6be5f934117b7b235915afaa1d145c5320bc4e5b6e3d1c78", "app/finders/issuables/assignee_filter.rb"),
    ("a176cb17c3c30313bca83c628a269c62ba0f93e41ee6798a6cfba3756a16b3a2", "app/finders/issuables/author_filter.rb"),
    ("1601b6fd1b998e9703824a9cb2cb8a15a9799ad5cd25ac39c337637939486704", "app/finders/issues/confidentiality_filter.rb"),
    ("8fa7d9276859e13028cbdb7989a1d9a54a9fa48c08b0829f817772f1dae82b77", "app/finders/issues_finder.rb"),
    ("8eb7d74c60e197387cb4da695a4545ab886f7857cf8a48cc564ce18b9f3b541f", "app/finders/merge_requests_finder.rb"),
    ("432edd9bbb005c97bd4387499a3c30f59819b78dd97c23776d2d6474d68c9e5b", "app/models/concerns/issuable.rb"),
    ("519e64dde3f1721b3688c7ef4873fa93fe04b3f6b84520501d2e7ca66f0818da", "app/models/concerns/participable.rb"),
    ("c79e3df00f62ea3e240cdca3085c5c1458065f5c41fe0aab31d1ebade26e1d03", "app/models/issue.rb"),
    ("f52f0c2733397bba7b565d90515dd0b9b130c70c8a1280d66623e50a749b3542", "app/models/merge_request.rb"),
    ("5778ff666dcef2abfed2834feeec7206a83d8fdd597801bb7a998beaea99c823", "app/models/merge_request_issue.rb"),
    ("d76aca75f9589df700c4459f0415a8c3cb89aefd6d00ab336a301700c9b49f90", "app/policies/issue_policy.rb"),
    ("fae16088f2c4404cb28bcfe1dc907c88bd4d93fa000ae36c2c68337ecb64ceb8", "app/policies/merge_request_policy.rb"),
    ("a19a4a4a63a66b6f67a85ca849072c70b74bb2fb587aba7ab02f80683c7ec413", "app/services/issues/destroy_service.rb"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("24870c909e804399c749e4dc6031cae315982a725a3459c5d5f2550e66bac8da", "lib/api/entities/issuable_entity.rb"),
    ("33d0148fe4a6ea633ecf89c9cd95326b2a06cb4fb1ff14c5d6d22c8d65e386d6", "lib/api/entities/issue.rb"),
    ("08d9c2439b0d8c881eac4d84b595dd5efe21cec54626e6cb01657fcebcebe2be", "lib/api/entities/merge_request.rb"),
    ("15315cdc69e45964b59bec17f6d3e0b21e00240669fb5c7adfc7254e763b558f", "lib/api/entities/merge_request_author.rb"),
    ("55c5172931792c12ca3df8af669851fca8a729796877eafabcb62564d3db2812", "lib/api/entities/merge_request_simple.rb"),
    ("64e5c00c88eba185f6306c4e57e0143bbc686057ff549547e9e083b62bc6bfcb", "lib/api/groups.rb"),
    ("372511deeee5e228e9563a5d56a083735ae5767fa85ef25101278d3b32f3a6c6", "lib/api/helpers/issues_helpers.rb"),
    ("998527628f4dafa606aa3e200150e28d6962ff4ab62ed5dbc7d1b828db16dece", "lib/api/helpers/merge_requests_helpers.rb"),
    ("5a87b34ae9979b532222140b0b47c66cdc29aeda8570fc134c81b0535406393b", "lib/api/pagination_params.rb"),
    ("48d5c0672193cd52288e500b34d38da1cec611b8fe214aa4058e3dd962b8f9c3", "lib/gitlab/issuables_count_for_state.rb"),
    ("1e944d45bdf0c3eef80869f0a85902cd33f154a5a3066cc86e51a8aaa9561fbc", "lib/gitlab/url_builder.rb"),
    ("4fad2f3163fdc6b4cf55259a98a30554b3806c782a340503596d67c0336875ec", "spec/fixtures/api/schemas/public_api/v4/issue.json"),
    ("133c9c7e6a66d37657155838a87930465ff553173e898a1d6122c4d917503366", "spec/fixtures/api/schemas/public_api/v4/merge_request.json"),
    ("b9e9670741f25dad470db2479a5199e70caa812a47abd97aed6535b4851dda59", "spec/fixtures/api/schemas/public_api/v4/merge_request_author.json"),
    ("333cb546e302e732670430c307a5c2e8babb0ec59f486486a619a073c3e95675", "spec/fixtures/api/schemas/public_api/v4/user/basic.json"),
    ("42a5054fe6e765adf1aafebc3654dc40f2c474c43ac6da0782ccfd8faebe7529", "spec/requests/api/issues/get_group_issues_spec.rb"),
    ("00c4b91e823b4095e1d89b2e7d8a3ad7095c449ca5454d32019b87da9fd1e3bc", "spec/requests/api/issues/get_project_issues_spec.rb"),
    ("024631f740c6fa3daa44e43898dbc66003c3e7923e078ec69e13e7aee8c8a8d4", "spec/requests/api/issues/issues_spec.rb"),
    ("60dd27bf422c64f65f77fc6414b8b3be4d37709d52961b917c211a008b62bbdb", "spec/requests/api/merge_requests_spec.rb"),
    ("eff3364b996f448852379f9d6751f31abe78b71123e07e8643485015d176075d", "spec/support/shared_examples/requests/admin_mode_shared_examples.rb"),
))


def check_ce(repo):
    parents.check_ce(repo)
    for path, digest in PINS.items():
        ledger.require(ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed issue index source")
    lines = rest.git_blob(repo, ledger.CE, "lib/api/api.rb").decode().splitlines()
    mounts = {259: "Groups", 327: "Issues", 334: "MergeRequests", 371: "Projects"}
    ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                   "missing issue index mount")


PROJECTS = {"outside": USERS["owner"] + "/unrelated", "project": PATH, "nested": GROUP + "/child/sample"}
# Creation order is deliberately interleaved. Each project's first item has
# the same IID, and two projects share a title. IDs must disambiguate both.
ISSUES = {
    "outside": ("outside", 1, "owner", "Shared work"),
    "linked": ("project", 1, "owner", "Shared work"),
    "private": ("nested", 1, "maintainer", "Confidential child"),
    "finished": ("project", 2, "maintainer", "Completed task"),
    "team": ("nested", 2, "reporter", "Shared work"),
    "restricted": ("project", 3, "owner", "Confidential root"),
}
SPARES = {
    "unused": ("project", 4, "owner", "Remove me"),
    "guest": ("project", 5, "guest", "Guest issue"),
    "reporter": ("project", 6, "reporter", "Reporter issue"),
}
REVIEWS = {
    "outside": ("outside", 1, "owner", "Shared review"),
    "linked": ("project", 1, "owner", "Shared review"),
    "sibling": ("project", 2, "maintainer", "Another review"),
    "child": ("nested", 1, "maintainer", "Nested review"),
}
CLOSED = ("private", "finished", "child")
CONFIDENTIAL = ("private", "restricted")
PARTICIPANTS = ["owner", "maintainer", "reporter"]
CLOSING = "Closes #1"
DESCRIPTION = "Group index"
COMMENT = "Review · принято"
PREFIX = "/projects/:id/issues/:issue_iid"
OPERATIONS = {
    "issues": "GET /issues", "group": "GET /groups/:id/issues",
    "statistics": "GET /issues_statistics", "totals": "GET /groups/:id/issues_statistics",
    "project": "GET /projects/:id/issues_statistics", "detail": "GET /issues/:id",
    "participants": "GET " + PREFIX + "/participants", "closing": "GET " + PREFIX + "/closed_by",
    "delete": "DELETE " + PREFIX, "reviews": "GET /merge_requests", "team": "GET /groups/:id/merge_requests",
}
ROUTES = {route: "index." + name for name, route in OPERATIONS.items()}
DOMAINS = {key: "W05" if key.endswith("/merge_requests") else "W04" for key in ROUTES}
GLOBAL = ("issues", "statistics", "reviews")
GROUPS = ("group", "totals", "team")
STATS = ("statistics", "totals", "project")
LISTS = ("issues", "group", "reviews", "team")
MR = ("reviews", "team", "closing")


def item(name, role, step, expected=200, **args):
    if expected in (401, 403, 404):
        missing = "404 Group Not Found" if name in GROUPS else "404 Project Not Found"
        if name == "detail":
            missing = "404 Not found"
        if name == "delete" and role in MEMBERS:
            missing = "404 Issue Not Found"
        args["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: missing}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, **args)


def deletions():
    for role in ("anonymous", "outsider", "guest", "reporter", "maintainer"):
        yield item("delete", role, "denied", {"anonymous": 401, "outsider": 404}.get(role, 403), ref="unused")
    for role, ref in (("owner", "unused"), ("guest", "guest"), ("reporter", "reporter")):
        yield item("delete", role, "own", 204, ref=ref)
        yield item("delete", role, "retry", 404, ref=ref)


def visible(name, role, child=False):
    reviews = name in MR
    for key, (project, _, _, _) in (REVIEWS if reviews else ISSUES).items():
        if role not in MEMBERS or reviews and role == "guest":
            continue
        if key in CONFIDENTIAL and role == "guest":
            continue
        if project == "outside" and (name not in GLOBAL or role != "owner"):
            continue
        if child and project != "nested" or name == "project" and project != "project":
            continue
        yield key


def sample(name, role, step, keys, *, page=1, size=100, child=False, **filters):
    if name in LISTS and step != "default":
        filters["order_by"] = "created_at"
    args = dict(visible=keys, query=filters, child=child)
    if name not in STATS:
        args.update(page=page, per_page=size)
    return item(name, role, step, **args)


def indexes(name, role):
    if role not in MEMBERS and name not in GLOBAL:
        yield item(name, role, "denied", 404)
        return
    rows = REVIEWS if name in MR else ISSUES
    keys = list(visible(name, role))
    own = [key for key in keys if rows[key][2] == role]
    if role == "anonymous":
        yield item(name, role, "default", 401)
    else:
        default = own if name in GLOBAL else keys
        yield sample(name, role, "default", default[::-1])
    yield sample(name, role, "all", keys, scope="all", sort="asc")
    if role not in MEMBERS:
        return
    if name in GROUPS:
        yield sample(name, role, "child", list(visible(name, role, True)), child=True, sort="asc")
    if name not in GLOBAL:
        yield sample(name, role, "own", own, scope="created_by_me", sort="asc")
    if name in LISTS:
        for i in range(1, len(keys) + 2):
            yield sample(name, role, f"page.{i}", keys, page=i, size=1, scope="all", sort="asc")
        for value, error in (("0", "has a value not allowed"), ("bad", "is invalid")):
            yield item(name, role, "invalid." + value, 400, query={"per_page": value},
                       error={"error": "per_page " + error})
    if role != "reporter":
        return
    # The CE statistics endpoint counts every state even with state=closed.
    closed = keys if name in STATS else [key for key in keys if key in CLOSED]
    yield sample(name, role, "closed", closed, state="closed", scope="all", sort="asc")
    by_author = [key for key in keys if rows[key][2] == "maintainer"]
    yield sample(name, role, "author", by_author, scope="all", author_id="$maintainer", sort="asc")
    match = [key for key in keys if "Shared" in rows[key][3]]
    if name in STATS:
        yield sample(name, role, "search", match, scope="all", search="shared", sort="asc")
    else:
        for i in range(1, len(match) + 2):
            yield sample(name, role, f"search.{i}", match, page=i, size=1, scope="all",
                         search="shared", sort="asc")
    if name in MR:
        yield sample(name, role, "simple", keys, scope="all", view="simple", sort="asc")
        yield sample(name, role, "reviewer", ["linked"], scope="all", reviewer_id="$maintainer")
    else:
        yield sample(name, role, "assigned", ["linked"], scope="assigned_to_me")
        yield sample(name, role, "confidential", [k for k in keys if k in CONFIDENTIAL],
                     scope="all", confidential="true", sort="asc")
        yield sample(name, role, "none", [], scope="all", search="missing item")
    yield item(name, role, "scope", 400, query=dict(scope="invalid"),
               error={"error": "scope does not have a valid value"})


def requests(reloaded):
    if not reloaded:
        yield from deletions()
    for role in ROLES:
        for name in (*LISTS, *STATS):
            yield from indexes(name, role)
        yield item("detail", role, "restricted", 401 if role == "anonymous" else 403, ref="linked")
        for name, keys in (("participants", PARTICIPANTS), ("closing", ["linked"])):
            if role not in MEMBERS:
                yield item(name, role, "denied", 404)
                continue
            available = [] if role == "guest" and name == "closing" else keys
            yield sample(name, role, "all", available)
            for i in range(1, len(available) + 2):
                yield sample(name, role, f"page.{i}", available, page=i, size=1)
    for ref in ISSUES:
        yield item("detail", "admin", ref, ref=ref)
    for ref in SPARES:
        yield item("detail", "admin", "gone." + ref, 404, ref=ref)


def project_id(req, ids):
    key = "nested" if req.get("child") else "project"
    return PROJECTS[key] if req["role"] == "reporter" else str(ids[key])


def address(req, ids):
    if req["name"] in GROUPS:
        if req["role"] == "reporter":
            return GROUP + "/child" if req.get("child") else GROUP
        return str(ids["child" if req.get("child") else "group"])
    return project_id(req, ids)


def query(req, ids):
    return {k: str(ids[v[1:]]) if v.startswith("$") else v for k, v in req.get("query", {}).items()}


def target(req, ids, handles):
    method, path = req["id"].split()
    if req["name"] == "detail":
        path = path.replace(":id", str(handles[ISSUE, req["ref"]]["id"]))
    elif ":id" in path:
        path = path.replace(":id", quote(address(req, ids), safe=""))
        if ":issue_iid" in path:
            iid = SPARES[req["ref"]][1] if req["name"] == "delete" else ISSUES["linked"][1]
            path = path.replace(":issue_iid", str(iid))
    params = query(req, ids)
    if "page" in req:
        params.update(page=req["page"], per_page=req["per_page"])
    return method, "/api/v4" + path + ("?" + urlencode(params) if params else ""), None


def pagination(req, ids, headers, base, path):
    name = req["name"]
    params = {}
    if name in LISTS:
        params.update(state="all", sort="desc", order_by="created_at", with_labels_details="false", non_archived="true")
        if name in GLOBAL:
            params.update(scope="created_by_me")
        if name in MR:
            params.update(with_merge_status_recheck="false", non_archived="false" if name in GLOBAL else "true")
    if name in ("closing", "participants"):
        params.update(issue_iid=str(ISSUES["linked"][1]))
    params.update(query(req, ids))
    kind = "instance" if name in GLOBAL else "project"
    return resource_pagination(dict(req, kind=kind, query=params), headers, base, path, dict(project=address(req, ids)))


def commit_input(key, branch):
    data = dict(branch=branch, commit_message=f"{key} {branch} [skip ci]",
                actions=[dict(action="create", file_path=branch + ".txt", content=key + "\n")])
    if branch != "main":
        data["start_branch"] = "main"
    return data


def create_input(kind, key, title, ids):
    payload = dict(title=title, description=DESCRIPTION)
    if kind == REVIEW:
        payload.update(source_branch="sibling" if key == "sibling" else "review", target_branch="main")
        if key == "linked":
            payload.update(description=CLOSING, reviewer_ids=[ids["maintainer"]])
    elif key == "linked":
        payload.update(assignee_ids=[ids["reporter"]])
    elif key in CONFIDENTIAL:
        payload.update(confidential=True)
    return payload


def digest():
    ids = dict(project=42, outside=43, nested=44, group=50, child=51, reporter=12, maintainer=13)
    handles = {(ISSUE, key): dict(id=n) for n, key in enumerate([*ISSUES, *SPARES], 101)}
    inputs = [create_input(kind, k, row[3], ids) for kind, rows in ((ISSUE, ISSUES | SPARES), (REVIEW, REVIEWS))
              for k, row in rows.items()]
    plan = list(requests(False))
    return ledger.digest(ledger.encode([parents.PINS, PINS, ROUTES, DOMAINS, USERS, OPERATOR, PROJECTS, ISSUES, SPARES,
                                        REVIEWS, CLOSED, PARTICIPANTS, CONFIDENTIAL, COMMENT, inputs,
                                        [commit_input(k, b) for k in PROJECTS for b in ("main", "review")],
                                        commit_input("project", "sibling"),
                                        [target(r, ids, handles) for r in plan], plan, list(requests(True))]))


def actor(row, role, ids):
    return (personal.basic(row) and row["id"] == ids[role] and row["username"] == USERS[role])


def seed(api, origin, credentials, ids, handles):
    owner = credentials["owner"]
    child = api(origin, owner, "/groups", dict(name="child", path="child", parent_id=ids["group"], visibility="private"))
    ledger.require(child["parent_id"] == ids["group"] and child["full_path"] == GROUP + "/child"
                   and child["visibility"] == "private" and common.numeric(child["id"]), "wrong child group")
    ids["child"] = child["id"]
    for name in ("outside", "nested"):
        path = PROJECTS[name].split("/")[-1]
        payload = dict(name=path, path=path, auto_devops_enabled=False, visibility="private")
        if name == "nested":
            payload.update(namespace_id=ids["child"])
        project = api(origin, owner, "/projects", payload)
        ledger.require(common.numeric(project["id"]) and project["visibility"] == "private"
                       and project["path_with_namespace"] == PROJECTS[name], "wrong private project")
        ids[name] = project["id"]
    ledger.require(len({ids[k] for k in PROJECTS}) == 3, "overlapping projects")
    for kind, rows in ((ISSUE, ISSUES | SPARES), (REVIEW, REVIEWS)):
        seen, previous = set(), None
        for key, (project, iid, author, title) in rows.items():
            path = f"/projects/{ids[project]}"
            if kind == REVIEW:
                branches = ("sibling",) if key == "sibling" else ("main", "review")
                for branch in branches:
                    commit = api(origin, owner, path + "/repository/commits", commit_input(project, branch))
                    ledger.hexadecimal(commit["id"], 40)
            obj = api(origin, credentials[author], path + "/" + kind, create_input(kind, key, title, ids))
            ledger.require(common.numeric(obj["id"]) and obj["id"] not in seen and common.numeric(obj["iid"])
                           and obj["iid"] == iid and obj["project_id"] == ids[project] and obj["title"] == title
                           and actor(obj["author"], author, ids) and obj["state"] == "opened", "wrong index fixture")
            created = oracle.timestamp(obj["created_at"], "/created_at")[0]
            ledger.require(previous is None or previous < created, "ambiguous creation order")
            previous = created
            seen.add(obj["id"])
            handles[kind, key] = dict(id=obj["id"], created_at=obj["created_at"])
            detail = f"{path}/{kind}/{iid}"
            if kind == REVIEW:
                ledger.require(obj["sha"] == commit["id"], "wrong review commit")
                handles[kind, key]["sha"] = obj["sha"]
            elif key == "linked":
                note = api(origin, credentials["maintainer"], detail + "/notes", dict(body=COMMENT))
                ledger.require(common.numeric(note["id"]) and note["body"] == COMMENT
                               and actor(note["author"], "maintainer", ids), "wrong participant")
                handles["note"] = note["id"]
            if key in CLOSED:
                status, _, _ = exchange(origin, owner, "PUT", "/api/v4" + detail, dict(state_event="close"))
                ledger.require(status == 200 and api(origin, owner, detail)["state"] == "closed", "wrong closed fixture")
    ledger.require(handles[ISSUE, "linked"]["id"] != ISSUES["linked"][1], "ambiguous issue ID")


def issue_schema(row):
    return (personal.basic(row.get("author")) and row.get("author", {}).get("locked") is False
            and parents.uri(row["author"].get("avatar_url")) and isinstance(row.get("assignees"), list)
            and all(personal.basic(u) for u in row["assignees"]) and type(row.get("confidential")) is bool
            and row.get("labels") == [] and row.get("milestone", "") is None and row.get("due_date", "") is None
            and all(type(row.get(k)) is int for k in ("user_notes_count", "upvotes", "downvotes")))


def entity(row, key, kind, ids, handles, base, *, simple=False):
    project, iid, author, title = (REVIEWS if kind == REVIEW else ISSUES)[key]
    fixture = handles[kind, key]
    core = {"id", "iid", "project_id", "title", "state", "description", "web_url", "created_at", "updated_at"}
    if not (isinstance(row, dict) and core <= row.keys() and personal.dates(row)
            and all(common.numeric(row[k]) for k in ("id", "iid", "project_id"))
            and all(isinstance(row[k], str) for k in ("title", "state", "description")) and parents.uri(row["web_url"])):
        return False, False
    expected = create_input(kind, key, title, ids)
    ok = (row["id"] == fixture["id"] and row["created_at"] == fixture["created_at"]
          and row["project_id"] == ids[project] and row["iid"] == iid and row["title"] == title
          and row["description"] == expected["description"] and row["state"] == ("closed" if key in CLOSED else "opened")
          and row["web_url"] == f"{base}/{PROJECTS[project]}/-/{personal.BROWSER_PATH[kind]}/{iid}")
    if simple:
        return ok, row.keys() == core
    ok = ok and actor(row.get("author"), author, ids)
    if kind == REVIEW:
        reviewers = row.get("reviewers")
        assigned = (isinstance(reviewers, list) and len(reviewers) == 1 and actor(reviewers[0], "maintainer", ids))
        return (ok and row.get("sha") == fixture["sha"] and (assigned if key == "linked" else reviewers == []),
                personal.parent_schema(row, REVIEW, source_branch=expected["source_branch"])
                and isinstance(reviewers, list) and all(map(personal.basic, reviewers)))
    users = row.get("assignees")
    assigned = isinstance(users, list) and len(users) == 1 and actor(users[0], "reporter", ids)
    return (ok and row.get("issue_type") == "issue" and row.get("confidential") is (key in CONFIDENTIAL)
            and (assigned if key == "linked" else users == []) and row.get("user_notes_count") == int(key == "linked")
            and row.get("upvotes") == row.get("downvotes") == 0, issue_schema(row))


def statistics(obj, keys):
    if not (isinstance(obj, dict) and obj.keys() == {"statistics"} and isinstance(obj["statistics"], dict)
            and obj["statistics"].keys() == {"counts"}):
        return False, False
    counts = obj["statistics"]["counts"]
    closed = sum(key in CLOSED for key in keys)
    shape = (isinstance(counts, dict) and counts.keys() == {"all", "opened", "closed"}
             and all(type(value) is int and value >= 0 for value in counts.values()))
    return shape and counts == dict(all=len(keys), closed=closed, opened=len(keys)-closed), shape


def listing(req, obj, ids, handles, base):
    if not isinstance(obj, list):
        return False, False
    name = req["name"]
    visible, n, size = req["visible"], req["page"], req["per_page"]
    if name == "participants":
        key = ("participants", req["role"])
        shape = all(personal.basic(u) for u in obj)
        if req["step"] == "all":
            if not shape or len(obj) != len(visible) or {u["id"] for u in obj} != {ids[r] for r in visible}:
                return False, shape
            order = [next(r for r in visible if ids[r] == u["id"]) for u in obj]
            handles.setdefault(key, order)
        if key not in handles:
            return False, shape
        page = handles[key][(n - 1) * size:n * size]
        return len(obj) == len(page) and all(actor(u, r, ids) for u, r in zip(obj, page)), shape
    keys = visible[(n - 1) * size:n * size]
    if len(obj) != len(keys):
        return False, False
    results = [entity(row, ref, REVIEW if name in MR else ISSUE, ids, handles, base,
                      simple=req["query"].get("view") == "simple") for row, ref in zip(obj, keys)]
    return all(r[0] for r in results), all(r[1] for r in results)


def valid(req, raw, ids, handles, base):
    if req["expected"] == 204:
        return raw == b"", None
    try:
        obj = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "error" in req else False
    if "error" in req:
        return obj == req["error"], None
    if req["name"] in STATS:
        return statistics(obj, req["visible"])
    if req["name"] == "detail":
        return entity(obj, req["ref"], ISSUE, ids, handles, base)
    return listing(req, obj, ids, handles, base)


def cross_check(req):
    name = req["name"]
    return (name == "delete" or name in STATS and req["expected"] == 200
            or name in ("closing", "participants") and req["step"] == "all" and req["role"] in personal.MEMBERS
            or name == "group" and req["step"] == "all")


def verify_get(origin, token, path, check, status=200):
    code, headers, raw = exchange(origin, token, "GET", "/api/v4" + path, None)
    matched = code == status and headers.get("content-type", "").split(";")[0] == "application/json"
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        matched = False
        row = None
    return matched and check(row), [code, headers, ledger.digest(raw)]


def alternate(origin, credentials, req, ids, handles):
    token = credentials[req["role"]]
    name = req["name"]
    project = f"/projects/{ids['project']}"
    if name == "delete":
        ref = req["ref"]
        iid = SPARES[ref][1]
        gone = req["step"] != "denied"

        def checked(row):
            if gone:
                return row == {"message": "404 Not found"}
            return (isinstance(row, dict) and row.get("id") == handles[ISSUE, ref]["id"] and row.get("iid") == iid
                    and row.get("project_id") == ids["project"] and row.get("title") == SPARES[ref][3])
        return verify_get(origin, credentials["owner"], f"{project}/issues/{iid}", checked, 404 if gone else 200)
    if name == "group":
        checks, details = [], []
        for _, iid, _, _ in SPARES.values():
            ok, record = verify_get(origin, token, f"{project}/issues/{iid}",
                                    lambda row: row == {"message": "404 Not found"}, 404)
            checks.append(ok)
            details.append(record)
        return all(checks), details
    if name == "closing":
        path = project + "/merge_requests/1/closes_issues"
        return verify_get(origin, token, path, lambda rows: isinstance(rows, list) and len(rows) == 1
                          and all(entity(rows[0], "linked", ISSUE, ids, handles, origin.base)))
    if name == "participants":
        path = project + "/issues/1/notes/" + str(handles["note"])
        return verify_get(origin, token, path, lambda row: isinstance(row, dict) and row.get("id") == handles["note"]
                          and row.get("body") == COMMENT and actor(row.get("author"), "maintainer", ids)
                          and row.get("noteable_id") == handles[ISSUE, "linked"]["id"] and row.get("system") is False)
    paths = dict(statistics="/issues", totals="/groups/" + quote(address(req, ids), safe="") + "/issues",
                 project=project + "/issues")
    params = query(req, ids)
    params.pop("state", None)
    params.update(page=1, per_page=100)
    path = paths[name] + "?" + urlencode(params)
    return verify_get(origin, token, path, lambda rows: all(listing(dict(req, page=1, per_page=100), rows,
                                                                   ids, handles, origin.base)))


def project(req, status, media, headers, body, schema_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(alternate_ok) is bool if cross_check(req) else alternate_ok is None, "invalid index control")
    if alternate_ok is False:
        row["differences"].append("alternate")
    return dict(row, alternate_ok=alternate_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = "started" in handles
    handles["started"] = True
    rows, snapshots = [], []
    for req in requests(reloaded):
        method, path, payload = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, payload)
        body, shape = valid(req, raw, ids, handles, origin.base)
        expected = req["expected"]
        fields = pagination(req, ids, headers, origin.base, path)
        media = headers.get("content-type", "").split(";")[0]
        other, detail = (alternate(origin, credentials, req, ids, handles) if cross_check(req) else (None, None))
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None, other))
        snapshots.append([status, headers, ledger.digest(raw), detail])
    return rows, snapshots[-len(list(requests(True))):]
