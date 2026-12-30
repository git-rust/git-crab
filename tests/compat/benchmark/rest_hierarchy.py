"""T02 private group hierarchy, project listing and shared-project readbacks."""

import re
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_boards as boards
import rest_branches as pages
import rest_client as client
import rest_hierarchy_fixture as fixture
import rest_requests as branches

MODE = "single_engine_group_hierarchy"
FIXTURE = "private-group-hierarchy"
STATE = "nested-and-shared-after-revocation"
ROLES = (*fixture.MEMBERS, "maintainer", "outsider", "anonymous")
GROUPS = "GET /groups"
SUBGROUPS = GROUPS + "/:id/subgroups"
DESCENDANTS = GROUPS + "/:id/descendant_groups"
PROJECTS = GROUPS + "/:id/projects"
SHARED = PROJECTS + "/shared"
ROUTES = {GROUPS: "tree.groups", SUBGROUPS: "tree.subgroups", DESCENDANTS: "tree.descendants",
          PROJECTS: "tree.projects", SHARED: "tree.shared"}
PINS = ledger.unique((path, sha) for sha, path in (
    ("f86c8ef5fac270f638f6e37510ccda5c3f0baf56ce0e988edfd98f8f25ea5590", "app/finders/group_projects_finder.rb"),
    ("0271dc15c9dd1298ace70c873e92d1bba038af003de5fbdccf76e2c46f5c98e7", "app/finders/groups_finder.rb"),
    ("93ae638429606e36718aa98800d0e7c5a8e10411b2f96fae9b7a7ca74f55cb02", "app/finders/namespaces/groups_finder.rb"),
    ("d44898147ae0d6ca5848f0969e3639c47c472c3bac5619e6ef1d826792a5d94f", "app/policies/group_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("64e5c00c88eba185f6306c4e57e0143bbc686057ff549547e9e083b62bc6bfcb", "lib/api/groups.rb"),
    ("d99cb61e09263c3efacbcfe473ee27fc53e1d106048e2fd856802e97ab958add", "lib/api/entities/basic_group_details.rb"),
    ("172989b5df6cbbc458afb53a464899032d84fc8f33022ca32d46aea8f234805f", "lib/api/entities/group.rb"),
    ("36e6045705ee99ede092f016800e24962e2d8568833917f8acb9b8fa07f8b8d1", "lib/api/entities/basic_project_details.rb"),
    ("adf207ac461607aee0358bc08412f33865a4572256228deee6544167949d734d", "lib/api/entities/project_identity.rb"),
    ("0b01715962f0f744dcfa41f6a9fdee3365a7526a08ab7231dc7416841c321059", "lib/api/entities/namespace_basic.rb"),
    ("5a87b34ae9979b532222140b0b47c66cdc29aeda8570fc134c81b0535406393b", "lib/api/pagination_params.rb"),
    ("9d2b7b5c287a1b3a19e55cc20419ce7d649fda47718430f072c33e3d28e56b5d", "lib/api/helpers/pagination.rb"),
    ("c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25", "lib/gitlab/pagination/offset_pagination.rb"),
    ("39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51", "lib/gitlab/pagination/offset_header_builder.rb"),
    ("e84fd37aca45a45bd1506a6f5d6ac193131c3147c7e9cc1fd9880c356a307a58", "spec/requests/api/groups_spec.rb"),
    ("7f0074b3df6d3f081b6c9c95fb540bc92f9c5314769dd7fa0ff70c530250e0bf", "spec/fixtures/api/schemas/public_api/v4/project/identity.json"),
))
LOCAL_ERRORS = {"zero": "page must be positive; per_page must be between 1 and 100",
                "malformed": "Invalid per_page"}
NOT_FOUND = {"message": "404 Group Not Found"}
GROUP_ATTRIBUTES = ("avatar_url", "organization_id", "share_with_group_lock", "request_access_enabled",
                    "shared_runners_setting", "default_branch_protection", "default_branch_protection_defaults")


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed hierarchy source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[258].strip() == "mount ::API::Groups", "missing groups mount")
        if path == "lib/api/groups.rb":
            lines = raw.decode().splitlines()
            for route, line in zip(ROUTES, (320, 672, 688, 614, 655), strict=True):
                suffix = route.removeprefix(GROUPS + "/")
                declaration = 'get "' + suffix + '",' if route != GROUPS else "get feature_category:"
                ledger.require(lines[line-1].strip().startswith(declaration), "changed hierarchy route")


def item(route, role, step, visible=(), *, home="root", encoded=False, page=1, size=20, **options):
    query = dict(order_by="id", sort="asc")
    if route in (PROJECTS, SHARED):
        query["simple"] = "true"
    query.update(options)
    allowed = fixture.SEPARATE if home == "vault" else fixture.MEMBERS
    denied = route != GROUPS and (home == "missing" or role not in allowed)
    status = 404 if denied else 400 if step in LOCAL_ERRORS else 200
    return dict(id=route, role=role, step=step, home=home, encoded=encoded, page=page, size=size,
                expected=status, query=query, visible=list(visible) if status == 200 else [])


def traverse(route, role, rows, **options):
    for page in range(1, len(rows)+2):
        yield item(route, role, "page-"+str(page), rows, page=page, size=1, **options)


def requests(_reloaded):
    visible = ("root", "alpha", "leaf", "zulu")
    shared = fixture.SHARED
    direct = ("direct", *shared)
    nested = ("direct", "nested", "deep", "sibling")
    roots = {SUBGROUPS: ("alpha", "zulu"), DESCENDANTS: ("alpha", "leaf", "zulu"),
             PROJECTS: direct, SHARED: shared}
    branch = {SUBGROUPS: ("leaf",), DESCENDANTS: ("leaf",), PROJECTS: ("nested",), SHARED: ()}
    for role in ROLES:
        groups = (visible if role in fixture.MEMBERS else ()) + (("vault",) if role in fixture.SEPARATE else ())
        yield item(GROUPS, role, "all", groups)
        yield item(GROUPS, role, "top", [k for k in groups if not fixture.GROUPS[k][2]], top_level_only="true")
        yield item(GROUPS, role, "owned", groups if role == "owner" else (), owned="true")
        if groups:
            yield from traverse(GROUPS, role, groups)
        for route, rows in roots.items():
            yield item(route, role, "root", rows)
            yield item(route, role, "branch", branch[route], home="alpha", encoded=True)
            yield item(route, role, "vault", ("other", *shared) if route == PROJECTS else (), home="vault")
            if role in fixture.MEMBERS:
                yield from traverse(route, role, rows)
                yield item(route, role, "absent", search="unrelated")
        if role in fixture.MEMBERS:
            yield item(SUBGROUPS, role, "direct", ("zulu",), search="EaSt", size=1)
            yield item(SUBGROUPS, role, "no-grandchild", search="leaf")
            yield item(DESCENDANTS, role, "grandchild", ("leaf",), search="LeAf", size=1)
            yield item(PROJECTS, role, "no-shares", ("direct",), with_shared="false")
            yield item(PROJECTS, role, "nested", nested, include_subgroups="true", with_shared="false")
            yield item(PROJECTS, role, "combined", (*nested, *shared), include_subgroups="true", size=100)
            yield item(PROJECTS, role, "filtered", nested, include_subgroups="true", search="sample", page=2, size=2)
            yield item(PROJECTS, role, "child-projects", ("nested", "deep"), home="alpha", encoded=True,
                       include_subgroups="true")
            yield item(SHARED, role, "last-share", ("extra",), search="SECOND", size=1)
    for route in ROUTES:
        if route != GROUPS:
            yield item(route, "owner", "missing", home="missing")
        yield item(route, "owner", "zero", page=0)
        yield item(route, "owner", "malformed", size="a")


def address(req, ids):
    key = req["home"]
    if key == "missing":
        return "2147483647"
    return fixture.ancestry(key) if req["encoded"] else str(ids[key])


def target(req, ids):
    path = req["id"].split()[1].replace(":id", quote(address(req, ids), safe=""))
    query = dict(page=req["page"], per_page=req["size"], **req["query"])
    return "/api/v4" + path + "?" + urlencode(query)


def digest():
    ids = {key: i for i, key in enumerate((*fixture.GROUPS, *fixture.PROJECTS), 37)}
    groups = [fixture.group(key, ids, "origin", "created", 50) for key in fixture.GROUPS]
    projects = [fixture.project(key, ids, "origin", "created", "activity") for key in fixture.PROJECTS]
    plan = [(r, target(r, ids)) for r in requests(False)]
    return ledger.digest(ledger.encode([PINS, ROUTES, fixture.GROUPS, fixture.PROJECTS, fixture.MEMBERS,
                                        fixture.SEPARATE, fixture.SHARED, fixture.SHARE, boards.PUBLIC_SSH,
                                        fixture.DEVELOPER, GROUP_ATTRIBUTES, LOCAL_ERRORS, NOT_FOUND, branches.INVALID,
                                        groups, projects, plan]))


def selected(req):
    start = (req["page"] - 1) * req["size"]
    return req["visible"][start:start + req["size"]]


def expected_rows(req, controls):
    rows = []
    for key in selected(req):
        row = controls[key]
        if key in fixture.GROUPS:
            levels = fixture.SEPARATE if key == "vault" else fixture.MEMBERS
            row = dict(row, access_level=levels[req["role"]])
        rows.append(row)
    return rows


def pagination(req, headers, base, ids):
    got = {k: v for k, v in headers.items() if k != "content-type"}
    if "link" in got:
        got["link"] = pages.links(got["link"], base, target(req, ids).partition("?")[0])
    path_param = {} if req["id"] == GROUPS else {"id": address(req, ids)}

    def fields(**extra):
        page = pages.page_fields(req["page"], len(req["visible"]), per_page=req["size"], **extra, **req["query"])
        return {k.removeprefix("/headers/"): v for k, v in page.items() if k.startswith("/headers/")}

    expected = fields(**path_param)
    gaps = sorted(k for k in expected.keys() | got.keys() if k not in got or got[k] != expected.get(k))
    # GitCrab keeps the parent in the URL path and drops prev beyond the last page.
    local = fields()
    if not selected(req) and req["page"] > 1:
        local["link"].pop("prev")
        local["x-prev-page"] = ""
    return gaps, got in (expected, local)


def project(req, status, media, headers, body, selection, fields, navigation, error):
    row = client.resource_projection(req, status, media, headers, body)
    matched = status == req["expected"]
    success = matched and status == 200
    for key, verdict in (("selection", selection), ("fields", fields), ("navigation", navigation), ("error", error)):
        applicable = matched and status != 200 if key == "error" else success
        ledger.require(type(verdict) is bool if applicable else verdict is None, "invalid hierarchy verdict")
        row[key + "_ok"] = verdict
        if verdict is False:
            row["differences"].append(key)
    ledger.require(not body or matched, "wrong hierarchy status")
    if success:
        ledger.require(body == (selection and fields), "inconsistent hierarchy entity")
        if selection and (req["id"] in (PROJECTS, SHARED) or not selected(req)):
            ledger.require(fields, "unexpected simple project or empty page fields")
        if navigation:
            outside = not selected(req) and req["page"] > 1
            variant = [] if req["id"] == GROUPS else ["link"]
            if outside:
                variant = ["link", "x-prev-page"]
            ledger.require(headers in ([], variant), "inconsistent hierarchy navigation")
    elif matched:
        ledger.require(not body or error, "inconsistent hierarchy error")
        if status == 404:
            ledger.require(body == error, "changed missing group")
    return row


def inspect(req, status, headers, raw, base, ids, controls):
    content_type = headers.get("content-type")
    media = isinstance(content_type, str) and bool(re.fullmatch(
        r"application/json(?: *; *charset=utf-8)?", content_type, re.IGNORECASE))
    selection = fields = navigation = error = None
    gaps = sorted(set(headers) - {"content-type"})
    body = False
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = None
    if status == req["expected"] == 200:
        expected = expected_rows(req, controls)
        selection = ledger.encode(data) == ledger.encode(expected)
        # Group exposes these unconditional fields in CE. A matching local
        # detail and list can still both lack them.
        fields = isinstance(data, list) and all(
            isinstance(row, dict) and (boards.project_schema(row) if req["id"] in (PROJECTS, SHARED)
                                       else set(GROUP_ATTRIBUTES) <= row.keys())
            for row in data)
        body = selection and fields
        gaps, navigation = pagination(req, headers, base, ids)
    elif status == req["expected"] == 404:
        body = error = data == NOT_FOUND
    elif status == req["expected"] == 400:
        body = data == {"error": branches.INVALID[req["step"]][1]}
        error = body or data == {"message": LOCAL_ERRORS[req["step"]]}
    return project(req, status, media, gaps, body, selection, fields, navigation, error)


def read(origin, credentials, _commit, _pid, *, api, ids, actors):
    controls = fixture.controls(api, origin, credentials, ids, actors)
    signature = ledger.digest(ledger.encode(controls))
    rows, snapshots = [], [signature]
    for req in requests(False):
        path = target(req, ids)
        status, headers, raw = client.resource_exchange(origin, credentials[req["role"]], "GET", path, None)
        row = inspect(req, status, headers, raw, origin.base, ids, controls)
        rows.append(row)
        snapshots.append([row, headers, ledger.digest(raw)])
    after = fixture.controls(api, origin, credentials, ids, actors)
    ledger.require(signature == ledger.digest(ledger.encode(after)), "hierarchy changed during reads")
    return rows, snapshots


def replay(req, row):
    return project(req, row["status"], row["media_ok"], row["headers"], row["body_ok"],
                   row["selection_ok"], row["fields_ok"], row["navigation_ok"], row["error_ok"])


def require_reads(data):
    ledger.require(data["unchanged"] is True and ledger.encode(data["initial"]) == ledger.encode(data["reloaded"]),
                   "unstable group hierarchy")
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(phase == "reloaded"), data[phase], strict=True):
            ledger.require(ledger.encode(replay(req, row)) == ledger.encode(row), "changed hierarchy projection")
            ledger.require(row["status"] == req["expected"] and row["media_ok"] is True,
                           "missing hierarchy response")
            if req["expected"] == 200:
                ledger.require(row["selection_ok"] is True and row["navigation_ok"] is True,
                               "wrong hierarchy page")
            else:
                ledger.require(row["error_ok"] is True and not row["headers"], "wrong hierarchy denial")
