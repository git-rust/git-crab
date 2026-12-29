"""Private merge requests, review decisions and immutable Git objects."""

from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
import rest_branches as pages
import rest_issuable_awards as parents
import rest_protections as refs
import rest_snippet_notes as common
import rest_subscriptions as personal
from rest_client import resource_exchange as exchange

GROUP = parents.GROUP
PATH = parents.PATH
MODE = "single_engine_approvals"
FIXTURE = "private-merge-reviews"
STATE = "changed-head-and-context-commits"
ROLES = personal.ROLES
MEMBERS = personal.MEMBERS
REVIEW = "merge_requests"
VOTERS = ("owner", "maintainer")
DESCRIPTION = "Closes #1"
PINS = {key: personal.PINS[key] for key in (
    "app/models/concerns/issuable.rb", "app/policies/merge_request_policy.rb",
    "config/authz/roles/reporter.yml", "config/authz/roles/maintainer.yml",
    "lib/api/api.rb", "lib/api/entities/issue_basic.rb", "lib/api/entities/merge_request.rb",
    "lib/api/entities/merge_request_basic.rb", "lib/api/entities/user_basic.rb", "lib/api/helpers.rb",
    "lib/api/merge_requests.rb", "lib/api/pagination_params.rb", "lib/gitlab/url_builder.rb",
    "lib/gitlab/pagination/offset_header_builder.rb", "lib/gitlab/pagination/offset_pagination.rb",
    "spec/fixtures/api/schemas/public_api/v4/merge_request.json", "spec/fixtures/api/schemas/public_api/v4/issue.json",
    "spec/fixtures/api/schemas/public_api/v4/merge_request_author.json",
    "spec/fixtures/api/schemas/public_api/v4/user/basic.json", "spec/requests/api/merge_requests_spec.rb",
)}
PINS.update(ledger.unique((path, sha) for sha, path in (
    ("ebf855ddf57a4129832f095cf857e441c833ac71e87d6a6f58596c99ee36ae3b", "app/models/concerns/approvable.rb"),
    ("519e64dde3f1721b3688c7ef4873fa93fe04b3f6b84520501d2e7ca66f0818da", "app/models/concerns/participable.rb"),
    ("f52f0c2733397bba7b565d90515dd0b9b130c70c8a1280d66623e50a749b3542", "app/models/merge_request.rb"),
    ("aeebfd293ed425ca945bf806ccc90e7879046f24d004b9f091925b046b8adbfa", "app/models/merge_request_context_commit.rb"),
    ("6ba8e3cace927d8569899f390bfea4cab55ba837b1945e1564b5bf03fae849b3", "app/models/merge_request_reviewer.rb"),
    ("cb96d2fe81fd917a2ede0c0937124f5e04f729047ae546d1e5104e3e1d7149c4", "app/services/merge_requests/add_context_service.rb"),
    ("abacb8db11b9f27c6d14617d82f34d76c9d0f986755277fadb89026858cf205d", "app/services/merge_requests/approval_service.rb"),
    ("04ca32d9cd01b11e264de7025e3ebd8e6abff005725cfe44028f77075a978984", "app/services/merge_requests/refresh_service.rb"),
    ("c8ba24d1db37427293ebca2b3b23c87d4c0f6c1e2ff8d45d8c02080f13909291", "app/services/merge_requests/remove_approval_service.rb"),
    ("44fff857c06f5a03a0537d5b2b56746af3b37a9e13bf8439fc9f75d9f5dff25e", "app/services/merge_requests/update_reviewer_state_service.rb"),
    ("93dfc2398e28c74d391865345455e38dfbd568c08b9feb73c8d9f98186067f75", "app/services/merge_requests/update_service.rb"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("4069d68b0ad30710fc72b4905db56e67d60ac82ac69901c5e5c220d11b0223a4", "doc/user/project/merge_requests/approvals/settings.md"),
    ("01ad9958298e251c5a2fd8f8d29d3dde7bc20982028f85d376e3eb657a0ad160", "lib/api/entities/approvals.rb"),
    ("1437ca5bdf08d0676387a1a860f0c7ba8f679e0da62d94ca63ef6677c6634104", "lib/api/entities/commit.rb"),
    ("cb7bb98f7277ac860b38ca0fe1efadeff3acaf317ffb1fdad46170a134c84b7b", "lib/api/entities/commit_with_link.rb"),
    ("67e28631b0e77813f15a139f45e6eb794c5fcfc06d7b52ba4a29bd669e742987", "lib/api/entities/diff.rb"),
    ("4cc72c8bf862a36f8e5f61a6c08d4cae859aff0aaa4758c78ef5da3a30e6de36", "lib/api/entities/merge_request_approvals.rb"),
    ("0aa5723901afa7030a1f0b041f1c8055dbb329b5d7ee86607ee3087a8d646e25", "lib/api/entities/merge_request_changes.rb"),
    ("300b9f8b2d140f5118e359e6e924649ada83ef1463abea35ca07e1961a00a5f6", "lib/api/entities/merge_request_reviewer.rb"),
    ("998527628f4dafa606aa3e200150e28d6962ff4ab62ed5dbc7d1b828db16dece", "lib/api/helpers/merge_requests_helpers.rb"),
    ("08c9a54e07e85e503cdbc8efc006b6807c816d9f272d8afbefc99b30d014ee95", "lib/api/merge_request_approvals.rb"),
    ("a36be5455a177711f2a883fdf2f5b6fdb88a95e3526810d836957f843b338094", "lib/gitlab/git/diff.rb"),
    ("596a338a32532881d12ea0eb0171757d184503dab49fa964b3633f340f331a0a", "spec/fixtures/api/schemas/public_api/v4/commit/basic.json"),
    ("367e9cc46b406565f341a98982b54d6dc017c7361763bad135535e314450c52e", "spec/fixtures/api/schemas/public_api/v4/commits.json"),
    ("60a33a06a8268a761327258cee4756327be6bf33d974a0504a51f1cd6bc095c7", "spec/requests/api/merge_request_approvals_spec.rb"),
)))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed review source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {334: "MergeRequests", 335: "MergeRequestApprovals"}
            ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                           "missing CE review mount")


ROOT = "/projects/:id/merge_requests"
MR = ROOT + "/:merge_request_iid"
READS = ("approvals", "reviewers", "participants", "commits", "context_commits", "changes", "closes_issues")
OPERATIONS = {
    "list": "GET " + ROOT, "edit": "PUT " + MR, "delete": "DELETE " + MR,
    "approve": "POST " + MR + "/approve", "unapprove": "POST " + MR + "/unapprove",
    "add": "POST " + MR + "/context_commits", "remove": "DELETE " + MR + "/context_commits",
    **{name: "GET " + MR + "/" + name for name in READS},
}
ROUTES = {route: "mr_review." + name for name, route in OPERATIONS.items()}
MISSING = "f" * 40
CONTEXT = ("alpha", "beta", "temporary")
INITIAL = {"main": "main", "reaction": "old", "context": "temporary", "spare": "spare"}
FINAL = dict(INITIAL, reaction="new")


def item(name, role, step, expected=200, **args):
    if expected in (401, 403, 404):
        missing = "404 Project Not Found" if step == "denied" else "404 Not found"
        if name == "unapprove" and step == "retry":
            missing = "404 Not Found"
        args["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: missing}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, **args)


def page(name, role, step, visible, n=1, size=1, **args):
    return item(name, role, step, visible=visible, page=n, per_page=size, **args)


def mutations():
    for role, status in (("anonymous", 401), ("outsider", 404), ("reporter", 403)):
        for name in ("approve", "unapprove", "edit", "delete", "add", "remove"):
            yield item(name, role, "denied", status, spare=name == "delete")
    for name in ("approve", "unapprove", "edit", "delete", "add", "remove"):
        yield item(name, "owner", "absent", 404, absent=True)
    yield item("edit", "owner", "invalid", 400, error={"error": "state_event does not have a valid value"})
    yield page("reviewers", "maintainer", "empty", [])
    yield page("closes_issues", "reporter", "empty", [])
    yield item("edit", "owner", "assign", head="old")
    yield item("edit", "maintainer", "describe", head="old")
    yield page("reviewers", "reporter", "assigned", ["unreviewed"])
    for n in (1, 2, 3):
        yield page("list", "maintainer", f"pair.{n}", ["old", "spare"], n)
    yield page("list", "owner", "spare", ["spare"], branch="spare")
    # Keep a separate MR with the same IID in the other private project.
    yield item("delete", "maintainer", "other", 403, other=True)
    yield item("delete", "owner", "spare", 204, spare=True)
    yield item("delete", "owner", "retry", 404, spare=True)


def context():
    yield page("context_commits", "reporter", "empty", [])
    for name in ("add", "remove"):
        yield item(name, "owner", "missing", 400, error={"error": "commits is missing"})
        yield item(name, "owner", "invalid", 400,
                   error={"message": "One or more context commits' sha is not valid."})
    yield item("add", "owner", "limit", 400,
               error={"message": "Context commits array size should not be more than 20"})
    yield item("add", "owner", "pair", 201, visible=["alpha", "beta"])
    yield item("add", "maintainer", "temporary", 201, visible=["temporary"])
    yield item("add", "owner", "duplicate", 400,
               error={"message": 'Context commits: ["$alpha"] are already created'})
    yield page("context_commits", "owner", "before", list(CONTEXT), size=100)
    yield item("remove", "maintainer", "temporary", 204)
    yield item("remove", "owner", "retry", 204)


def decisions():
    yield item("approvals", "owner", "empty", voters=[])
    yield item("approve", "maintainer", "first", 201, voters=["maintainer"], sha="old")
    yield item("approve", "maintainer", "duplicate", 401, sha="old")
    yield item("approve", "owner", "second", 201, voters=["owner", "maintainer"], sha="old")
    yield item("approvals", "reporter", "pair", voters=["owner", "maintainer"])
    yield page("reviewers", "owner", "approved", ["approved"])
    yield item("unapprove", "maintainer", "withdraw", 201, voters=["owner"])
    yield item("unapprove", "maintainer", "retry", 404)
    yield page("reviewers", "reporter", "withdrawn", ["unapproved"])
    # The CE association stores approvals on the MR. Resetting them on
    # a push is a licensed option. Check this separately from stale writes.
    yield item("approvals", "owner", "advance", voters=["owner"], advance=True, head="new")
    yield item("approve", "maintainer", "stale", 409, sha="old",
               error={"message": "SHA does not match HEAD of source branch: $new"})
    yield item("unapprove", "owner", "withdraw", 201, voters=[])
    yield item("approvals", "reporter", "after", voters=[])
    yield item("approve", "maintainer", "current", 201, voters=["maintainer"], sha="new")


def requests(reloaded):
    if not reloaded:
        yield from mutations()
        yield from context()
        yield from decisions()
    for role in ROLES:
        if role not in MEMBERS:
            for name in ("list", *READS):
                yield item(name, role, "denied", 404)
            continue
        yield item("approvals", role, "final", voters=["maintainer"], head="new")
        yield item("changes", role, "default")
        yield item("changes", role, "raw", raw=True)
        for name, visible in (("list", ["new"]), ("commits", ["new", "old"]),
                              ("context_commits", ["alpha", "beta"]), ("reviewers", ["approved"]),
                              ("participants", ["owner", "maintainer"]), ("closes_issues", ["issue"])):
            yield page(name, role, "all", visible, size=100)
            for n in range(1, len(visible) + 2):
                yield page(name, role, f"page.{n}", visible, n)
    yield page("list", "owner", "gone", [], branch="spare")
    yield item("approvals", "owner", "gone", 404, spare=True)
    yield item("approvals", "owner", "other", other=True, voters=[])
    for name in READS:
        yield item(name, "owner", "absent", 404, absent=True)


def digest():
    # Render concrete inputs with distinct placeholders so an edited body
    # or a switch from the old to the new SHA invalidates the plan.
    ids = dict(project=42, other=43, maintainer=12, iid=1)
    handles = {key: str(i) * 40 for i, key in enumerate(("old", "new", *CONTEXT), 1)}
    plan = list(requests(False))
    return ledger.digest(ledger.encode([PINS, ROUTES, personal.USERS, PATH, DESCRIPTION, INITIAL, FINAL,
                                        [commit_input(k) for k in (*CONTEXT, "spare", "new")],
                                        [target(r, ids, handles) for r in plan], plan, list(requests(True))]))


def commit_input(key):
    if key == "new":
        return dict(branch="reaction", commit_message="Revised [skip ci]",
                    actions=[dict(action="update", file_path="reaction.txt", content="revised\n")])
    branch = "spare" if key == "spare" else "context"
    payload = dict(branch=branch, commit_message=f"Fixture {key} [skip ci]",
                   actions=[dict(action="create", file_path=key + ".txt", content=key + "\n")])
    if key in ("alpha", "spare"):
        payload["start_branch"] = "main"
    return payload


def record(row, key, handles):
    ledger.hexadecimal(row["id"], 40)
    parent = {"old": "main", "new": "old", "alpha": "main", "beta": "alpha",
              "temporary": "beta", "spare": "main"}
    title = "Setup [skip ci]" if key in ("old", "main") else commit_input(key)["commit_message"]
    ledger.require(row["id"] != MISSING and row["id"] not in handles.values()
                   and row["parent_ids"] == ([handles[parent[key]]] if key in parent else [])
                   and row["title"] == title, "wrong fixture history")
    handles[key] = row["id"]
    handles["metadata", key] = {field: row[field] for field in (
        "title", "message", "author_name", "author_email", "committer_name", "committer_email",
        "authored_date", "committed_date", "parent_ids")}


def seed(api, origin, owner, ids, handles):
    project = f"/projects/{ids['project']}"
    for branch, name in (("main", "main"), ("reaction", "old")):
        record(api(origin, owner, project + "/repository/commits/" + branch), name, handles)
    for name in (*CONTEXT, "spare"):
        record(api(origin, owner, project + "/repository/commits", commit_input(name)), name, handles)
    spare = api(origin, owner, project + "/merge_requests",
                dict(source_branch="spare", target_branch="main", title="Spare"))
    ledger.require(common.numeric(spare["id"]) and spare["id"] != ids[REVIEW] and spare["iid"] == 2
                   and spare["sha"] == handles["spare"] and spare["project_id"] == ids["project"],
                   "ambiguous spare review")
    ids["spare"] = spare["id"]


def filters(req):
    if req["name"] == "list":
        params = dict(order_by="created_at", sort="asc", state="opened",
                      with_labels_details="false", with_merge_status_recheck="false")
        if "branch" in req:
            params["source_branch"] = req["branch"]
        return params
    return dict(unidiff="true", access_raw_diffs="true") if req.get("raw") else {}


def payload(req, ids, handles):
    name, step = req["name"], req["step"]
    if name == "edit":
        if step == "invalid":
            return dict(state_event="invalid")
        if step == "describe":
            return dict(description=DESCRIPTION)
        return dict(reviewer_ids=[ids["maintainer"]])
    if name == "approve":
        return dict(sha=handles[req.get("sha", "old")])
    if name not in ("add", "remove"):
        return None
    if step == "missing":
        return {}
    if step == "limit":
        return dict(commits=[handles["alpha"]] * 21)
    if step == "invalid":
        return dict(commits=[handles["alpha"], MISSING])
    if step == "pair":
        return dict(commits=[handles["alpha"], handles["beta"]])
    if step in ("temporary", "retry"):
        return dict(commits=handles["temporary"])
    return dict(commits=[handles["alpha"]])


def target(req, ids, handles):
    method, path = req["id"].split()
    iid = 99999 if req.get("absent") else 2 if req.get("spare") else ids["iid"]
    path = path.replace(":id", quote(parents.project_key(req, ids), safe=""))
    path = path.replace(":merge_request_iid", str(iid))
    params = filters(req)
    if "page" in req:
        params.update(page=req["page"], per_page=req["per_page"])
    return method, "/api/v4" + path + ("?" + urlencode(params) if params else ""), payload(req, ids, handles)


def stamp(value):
    try:
        oracle.timestamp(value, "/timestamp")
        return True
    except oracle.Failure:
        return False


def approvals(row, req, ids, handles):
    if not isinstance(row, dict) or not isinstance(row.get("approved_by"), list):
        return False, False
    voters = req["voters"]
    role = req["role"]
    votes = row["approved_by"]
    if not all(isinstance(v, dict) for v in votes):
        return False, False
    flags = dict(approved=bool(voters), user_has_approved=role in voters,
                 user_can_approve=role in VOTERS and role not in voters)
    shape = (row.keys() == flags.keys() | {"approved_by"} and all(type(row[k]) is bool for k in flags)
             and all(v.keys() == {"user", "approved_at"} and personal.basic(v["user"]) and stamp(v["approved_at"])
                     for v in votes))
    if len(votes) != len(voters) or any(row.get(k) is not v for k, v in flags.items()):
        return False, shape
    for actor in voters:
        matching = [v for v in votes if personal.actor(v.get("user"), actor, ids)]
        if len(matching) != 1 or not stamp(matching[0].get("approved_at")):
            return False, shape
        time = matching[0]["approved_at"]
        if req["name"] == "approve" and actor == role:
            handles["vote", actor] = time
        if handles.get(("vote", actor)) != time:
            return False, shape
    return True, shape


def review(row, key, ids, handles, base, *, described=True):
    spare = key == "spare"
    iid = 2 if spare else ids["iid"]
    source = "spare" if spare else "reaction"
    reviewers = row.get("reviewers")
    team = (reviewers == [] if spare else isinstance(reviewers, list) and len(reviewers) == 1
            and personal.actor(reviewers[0], "maintainer", ids))
    identity = dict(id=ids["spare" if spare else REVIEW], iid=iid, project_id=ids["project"])
    return (team and all(common.numeric(row.get(k)) and row[k] == v for k, v in identity.items())
            and row.get("title") == ("Spare" if spare else "MergeRequest") and row.get("state") == "opened"
            and personal.actor(row.get("author"), "owner", ids)
            and (spare or not described or row.get("description") == DESCRIPTION)
            and row.get("source_branch") == source and row.get("target_branch") == "main"
            and row.get("sha") == handles[key] and row.get("web_url") == f"{base}/{PATH}/-/merge_requests/{iid}",
            personal.parent_schema(row, REVIEW, source_branch=source)
            and isinstance(reviewers, list) and all(map(personal.basic, reviewers)))


def changes(row, req, ids, handles, base):
    body, shape = review(row, "new", ids, handles, base)
    delta = "@@ -0,0 +1 @@\n+revised\n"
    if req.get("raw"):
        delta = "--- /dev/null\n+++ b/reaction.txt\n" + delta
    expected = dict(old_path="reaction.txt", new_path="reaction.txt", a_mode="0", b_mode="100644",
                    diff=delta, new_file=True, deleted_file=False, renamed_file=False,
                    collapsed=False, too_large=False, generated_file=False)
    files = row.get("changes")
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
        return False, False
    return (body and row.get("overflow") is False and files[0] == expected,
            shape and type(row.get("overflow")) is bool
            and all(type(files[0].get(k)) is type(v) for k, v in expected.items()))


def commit(row, key, handles, base, context):
    sha = handles[key]
    url = f"/{PATH}/-/commit/{sha}"
    expected = dict(handles["metadata", key], id=sha, short_id=sha[:8], web_url=base + url)
    shape = pages.schema_valid(row, "commit/basic.json") and stamp(row.get("created_at"))
    if context:
        # Cached context commits strip parents. CommitWithLink adds the
        # project URL, relative path and presentation fields on the GET only.
        expected.update(parent_ids=None, commit_url=base + url, commit_path=url)
        shape = (shape and {"commit_url", "commit_path", "author", "author_gravatar_url", "description_html",
                            "title_html", "signature_html", "prev_commit_id", "next_commit_id", "pipeline_status_path"}
                 <= row.keys())
    return (all(k in row and row[k] == v for k, v in expected.items())
            and row.get("created_at") == row.get("committed_date"), shape)


def entity(row, req, key, ids, handles, base):
    name = req["name"]
    if name == "list":
        return review(row, key, ids, handles, base)
    if name == "participants":
        return personal.actor(row, key, ids), personal.basic(row)
    if name == "reviewers":
        created = row.get("created_at")
        if req["step"] == "assigned" and stamp(created):
            handles["assignment"] = created
        return (personal.actor(row.get("user"), "maintainer", ids) and row.get("state") == key
                and created == handles.get("assignment"),
                row.keys() == {"user", "state", "created_at"} and stamp(created) and personal.basic(row["user"]))
    if name == "closes_issues":
        return personal.parent(row, "issues", ids, base), personal.parent_schema(row, "issues")
    return commit(row, key, handles, base, name == "context_commits")


def listing(req, rows, ids, handles, base, orders):
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False, False
    visible = req["visible"]
    if req["name"] == "participants":
        # CE traverses associations without a public sort key. Lock the
        # complete set before testing offsets against the returned order.
        role = req["role"]
        if req["step"] == "all":
            names = [next((key for key in visible if personal.actor(row, key, ids)), "") for row in rows]
            if sorted(names) != sorted(visible):
                return False, False
            orders[role] = names
        if role not in orders:
            return False, False
        visible = orders[role]
    if "page" in req:
        size, n = req["per_page"], req["page"]
        visible = visible[(n - 1) * size:n * size]
    if len(rows) != len(visible):
        return False, False
    checks = [entity(row, req, key, ids, handles, base) for row, key in zip(rows, visible)]
    return all(body for body, _ in checks), all(shape for _, shape in checks)


def valid(req, raw, ids, handles, base, orders):
    if req["expected"] == 204:
        return raw == b"", None
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "error" in req else False
    if "error" in req:
        expected = dict(req["error"])
        for k, value in expected.items():
            for key in ("alpha", "new"):
                if "$" + key in value:
                    expected[k] = value.replace("$" + key, handles[key])
        return row == expected, None
    if "visible" in req:
        return listing(req, row, ids, handles, base, orders)
    if not isinstance(row, dict):
        return False, False
    if req["name"] == "changes":
        return changes(row, req, ids, handles, base)
    if req["name"] == "edit":
        return review(row, "old", ids, handles, base, described=req["step"] == "describe")
    return approvals(row, req, ids, handles)


def alternate(origin, token, req, ids, handles):
    key = quote(parents.project_key(req, ids), safe="")
    path = f"/api/v4/projects/{key}/merge_requests/{ids['iid']}"
    status, headers, raw = exchange(origin, token, "GET", path, None)
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    ok = (status == 200 and headers.get("content-type", "").split(";")[0] == "application/json"
          and isinstance(row, dict) and all(review(row, req["head"], ids, handles, origin.base,
                                                   described=req["step"] != "assign")))
    return ok, [status, headers, ledger.digest(raw)]


def project(req, status, media, headers, body, schema_ok, refs_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    for name, value in (("refs", refs_ok), ("alternate", alternate_ok)):
        ledger.require(type(value) is bool if "head" in req else value is None, "invalid review readback")
        if value is False:
            row["differences"].append(name)
    return dict(row, refs_ok=refs_ok, alternate_ok=alternate_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    rows, snapshots, orders = [], [], {}
    for req in requests("new" in handles):
        if req.get("advance"):
            path = f"/api/v4/projects/{ids['project']}/repository/commits"
            status, _, raw = exchange(origin, credentials["owner"], "POST", path, commit_input("new"))
            ledger.require(status == 201, "missing new source commit")
            record(ledger.decode(raw), "new", handles)
        method, path, data = target(req, ids, handles)
        token = credentials[req["role"]]
        status, headers, raw = exchange(origin, token, method, path, data)
        body, shape = valid(req, raw, ids, handles, origin.base, orders)
        expected = req["expected"]
        params = filters(req)
        if "page" in req and req["name"] != "list":
            params["merge_request_iid"] = str(ids["iid"])
        fields = pages.resource_pagination(dict(req, kind="project", query=params), headers, origin.base, path,
                                           dict(project=parents.project_key(req, ids)))
        matched = observed = other = detail = None
        if "head" in req:
            tips = INITIAL if req["head"] == "old" else FINAL
            wanted = {"refs/heads/" + k: handles[v] for k, v in tips.items()}
            matched, observed = refs.observe(read_refs, wanted)
            other, detail = alternate(origin, token, req, ids, handles)
        media = headers.get("content-type", "").split(";")[0]
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None, matched, other))
        snapshots.append([status, headers, ledger.digest(raw), observed, detail])
    return rows, snapshots[-len(list(requests(True))):]
