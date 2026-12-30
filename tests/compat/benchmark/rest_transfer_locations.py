"""W02 group and project transfer destinations on private, read-only source trees."""

import re
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_branches as pages
import rest_client as client
import rest_hierarchy_fixture as tree
from pipelines_contract import matches, positive, stamp

MODE = "single_engine_transfer_locations"
FIXTURE = "private-transfer-destinations"
STATE = "owned-sibling-and-maintainer-target"
GROUP = "GET /groups/:id/transfer_locations"
PROJECT = "GET /projects/:id/transfer_locations"
ROUTES = {GROUP: "transfer.group", PROJECT: "transfer.project"}
GROUPS = {
    "parent": ("zulu", "Root", None, "owner"),
    "source": ("source", "Source", "parent", "owner"),
    "child": ("child", "Child", "source", "owner"),
    "delta": ("delta", "Zulu", "parent", "owner"),
    "mu": ("mu", "Alpha", None, "owner"),
    "lima": ("lima", "Lima", None, "maintainer"),
    "nova": ("nova", "Nova", None, "reporter"),
}
GRANTS = {"parent": ("developer", 30), "lima": ("owner", 40), "nova": ("owner", 10)}
DESTINATIONS = {GROUP: ["delta", "mu"], PROJECT: ["child", "delta", "lima", "mu", "source"]}
LOCAL_ORDER = {GROUP: ["mu", "delta"], PROJECT: ["lima", "mu", "delta", "source", "child"]}
MISSING = {GROUP: "404 Group Not Found", PROJECT: "404 Project Not Found"}
PINS = ledger.unique((path, sha) for sha, path in (
    ("4b00e7ceb53f9a847936eb728c0a3989fba5beb7bb257c4069cc2073dfa8c361", "app/finders/groups/accepting_group_transfers_finder.rb"),
    ("511154c159fee68d016c840e393c02bdbe0bbc7e7d2d1576ee8dd21ba54237e4", "app/finders/groups/accepting_project_transfers_finder.rb"),
    ("fd7a442f874dd5b8c0d3378e64c282223d2a0e7bd82216a06f0d6651423c1e38", "app/finders/groups/base.rb"),
    ("e2223941c99924b0152c6bf1de1b108c4c7d189d097e5d36bd1767a0bff821c5", "app/finders/groups/user_groups_finder.rb"),
    ("0271dc15c9dd1298ace70c873e92d1bba038af003de5fbdccf76e2c46f5c98e7", "app/finders/groups_finder.rb"),
    ("6c9ebe34d7c2561846ac7d991ed25941ea10b0ce6413ecf96cd3679e6767126d", "app/models/group.rb"),
    ("a43f6aa297470f400247d454f1d3265620a085652dda32b31da5a73aecb9ec07", "app/models/namespace.rb"),
    ("fc9c59badc53bacedb562bd058021fdaa370e5436e777b9b579f768384a2e79d", "app/models/user.rb"),
    ("d44898147ae0d6ca5848f0969e3639c47c472c3bac5619e6ef1d826792a5d94f", "app/policies/group_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("d99cb61e09263c3efacbcfe473ee27fc53e1d106048e2fd856802e97ab958add", "lib/api/entities/basic_group_details.rb"),
    ("6d37bef5f69a694a3591ed43044bdb88b2fc3ee5ebf7cfbfb77146af620e7bf1", "lib/api/entities/public_group_details.rb"),
    ("64e5c00c88eba185f6306c4e57e0143bbc686057ff549547e9e083b62bc6bfcb", "lib/api/groups.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("9d2b7b5c287a1b3a19e55cc20419ce7d649fda47718430f072c33e3d28e56b5d", "lib/api/helpers/pagination.rb"),
    ("5a87b34ae9979b532222140b0b47c66cdc29aeda8570fc134c81b0535406393b", "lib/api/pagination_params.rb"),
    ("8cdf9b83a08595d7dda01b64053e747222e2a79d8b5251bc8989724e3fc452e5", "lib/api/projects.rb"),
    ("39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51", "lib/gitlab/pagination/offset_header_builder.rb"),
    ("c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25", "lib/gitlab/pagination/offset_pagination.rb"),
    ("68e4293c4b303092c0c72be52c4009ae2955140ec3639cc4bd34efbc60d24acf", "lib/gitlab/sql/pattern.rb"),
    ("882bb56ab3ed9093d92ca45b20d566e30deeaabfc7e796a2d3416ec2530d7e25", "spec/lib/gitlab/sql/pattern_spec.rb"),
    ("e84fd37aca45a45bd1506a6f5d6ac193131c3147c7e9cc1fd9880c356a307a58", "spec/requests/api/groups_spec.rb"),
    ("d8d4494d7e45e59998db206f1c27655dbd9d254c2adc767c2f1e8be19d03eaaa", "spec/requests/api/projects_spec.rb"),
    ("f7521b3f2da4e6c0762e9cb349b80a7832cbc4cd2431f616a17a0353ec41f1e1", "spec/requests/api/search_spec.rb"),
))


def check_ce(repo):
    declarations = {"lib/api/api.rb": {259: "mount ::API::Groups", 371: "mount ::API::Projects"},
                    "lib/api/groups.rb": {730: "get ':id/transfer_locations',", 731: "authorize! :admin_group,"},
                    "lib/api/projects.rb": {1304: 'get ":id/transfer_locations",', 1305: "authorize! :change_namespace,"}}
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed transfer location source")
        for line, declaration in declarations.get(path, {}).items():
            ledger.require(raw.decode().splitlines()[line-1].strip().startswith(declaration),
                           "missing transfer location declaration")


def ancestry(key, *, names=False):
    path, name, parent, _ = GROUPS[key]
    prefix = ancestry(parent, names=names) + (" / " if names else "/") if parent else ""
    return prefix + (name if names else path)


def public(key, ids, base):
    full = ancestry(key)
    return dict(id=ids[key], full_path=full, name=GROUPS[key][1], full_name=ancestry(key, names=True),
                web_url=f"{base}/groups/{full}", avatar_url=None)


def group(key, ids, base, created):
    path, name, parent, _ = GROUPS[key]
    row = public(key, ids, base)
    del row["avatar_url"]
    return dict(row, path=path, kind="group", parent_id=ids[parent] if parent else None, visibility="private",
                access_level=50, created_at=created, description="Transfer " + name, archived=False,
                project_creation_level="maintainer", subgroup_creation_level="owner", lfs_enabled=True,
                require_two_factor_authentication=False, two_factor_grace_period=48,
                marked_for_deletion_on=None, pending_deletion=False, permanent_deletion_date=None)


def seed(api, origin, credentials, users):
    developer = api(origin, credentials["developer"], "/user")
    actors = dict(users, developer=developer["id"])
    ledger.require(users.keys() == {"owner", "reporter", "maintainer", "outsider"}
                   and all(map(positive, actors.values())) and len(set(actors.values())) == len(actors)
                   and developer["username"] == tree.DEVELOPER and developer.get("is_admin", False) is False,
                   "invalid transfer actors")
    ids = {}
    for key, (path, name, parent, creator) in GROUPS.items():
        data = dict(path=path, name=name, visibility="private", description="Transfer " + name,
                    project_creation_level="maintainer", subgroup_creation_level="owner", lfs_enabled=True,
                    require_two_factor_authentication=False, two_factor_grace_period=48)
        if parent:
            data["parent_id"] = ids[parent]
        row = api(origin, credentials[creator], "/groups", data)
        number = row["id"]
        ledger.require(positive(number) and number not in ids.values() and number != 2147483647
                       and matches(row, dict(full_path=ancestry(key), visibility="private")), "wrong transfer group")
        ids[key] = number
    for key, (role, level) in GRANTS.items():
        row = api(origin, credentials[GROUPS[key][3]], f"/groups/{ids[key]}/members",
                  dict(user_id=actors[role], access_level=level))
        ledger.require(matches(row, dict(id=actors[role], access_level=level, expires_at=None)), "wrong transfer grant")
    project = api(origin, credentials["owner"], "/projects",
                  dict(name="sample", path="sample", namespace_id=ids["parent"], visibility="private",
                       auto_devops_enabled=False, initialize_with_readme=False, builds_access_level="disabled"))
    ledger.require(positive(project["id"]) and project["id"] != 2147483647 and matches(
        project, dict(visibility="private", path_with_namespace=ancestry("parent")+"/sample")), "wrong transfer project")
    ids["project"] = project["id"]
    return ids, actors


def controls(api, origin, credentials, ids, actors):
    developer = api(origin, credentials["developer"], "/user")
    ledger.require(matches(developer, dict(id=actors["developer"], username=tree.DEVELOPER))
                   and developer.get("is_admin", False) is False, "changed transfer developer")
    rows, effective = {}, {}
    for key, (_, _, parent, creator) in GROUPS.items():
        path = f"/groups/{ids[key]}"
        token = credentials[creator]
        detail = api(origin, token, path)
        rows[key] = group(key, ids, origin.base, detail["created_at"])
        ledger.require(stamp(detail["created_at"]) and matches(detail, dict(rows[key], shared_with_groups=[])),
                       "changed transfer group")
        levels = dict(effective[parent]) if parent else {}
        levels[actors[creator]] = 50
        if key in GRANTS:
            role, level = GRANTS[key]
            levels[actors[role]] = level
        effective[key] = levels
        members = api(origin, token, path+"/members/all")
        pairs = sorted((m["id"], m["access_level"]) for m in members)
        ledger.require(ledger.encode(pairs) == ledger.encode(sorted(levels.items())), "changed transfer membership")
    project = f"/projects/{ids['project']}"
    ledger.require(matches(api(origin, credentials["owner"], project), dict(
        id=ids["project"], path_with_namespace=ancestry("parent")+"/sample", visibility="private",
        shared_with_groups=[])), "changed source")
    members = api(origin, credentials["owner"], project+"/members/all")
    levels = sorted((m["id"], m["access_level"]) for m in members)
    ledger.require(ledger.encode(levels) == ledger.encode(sorted(effective["parent"].items())),
                   "changed project membership")
    for actor, level in (("owner", 50), ("developer", 30)):
        grant = api(origin, credentials["owner"], f"{project}/members/all/{actors[actor]}")
        ledger.require(matches(grant, dict(id=actors[actor], access_level=level)), "wrong inherited project grant")
    return rows


def requests(_reloaded):
    for route in ROUTES:
        def item(step, *, role="owner", encoded=False, page=1, size=20, search=None, visible=None):
            expected = 403 if role == "developer" else 404 if role != "owner" or step == "missing" else 200
            return dict(id=route, role=role, step=step, encoded=encoded, page=page, size=size, search=search,
                        visible=DESTINATIONS[route] if visible is None and expected == 200 else visible or [],
                        expected=expected)

        yield item("full-id")
        yield item("full-path", encoded=True)
        for page in range(1, len(DESTINATIONS[route])+2):
            yield item("page-"+str(page), page=page, size=1)
        yield item("short", search="al", visible=[])
        yield item("substring", search="alp", visible=["mu"], encoded=True)
        yield item("exact", search="mu", visible=["mu"])
        yield item("sibling", search="delta", visible=["delta"], encoded=True)
        yield item("maintained", search="lima", visible=["lima"] if route == PROJECT else [])
        yield item("guest", search="nova", visible=[])
        yield item("missing")
        for role in ("developer", "outsider", "anonymous"):
            yield item("denied-id", role=role)
            yield item("denied-path", role=role, encoded=True)


def address(req, ids):
    if req["step"] == "missing":
        return "2147483647"
    if req["id"] == GROUP:
        return ancestry("source") if req["encoded"] else str(ids["source"])
    return ancestry("parent") + "/sample" if req["encoded"] else str(ids["project"])


def target(req, ids):
    path = req["id"].split()[1].replace(":id", quote(address(req, ids), safe=""))
    query = dict(page=req["page"], per_page=req["size"])
    if req["search"]:
        query["search"] = req["search"]
    return "/api/v4" + path + "?" + urlencode(query)


def visible(req, local):
    if local and req["step"] == "short":
        return ["mu"]
    if local and not req["search"]:
        return LOCAL_ORDER[req["id"]]
    return req["visible"]


def selection(req, local=False):
    start = (req["page"] - 1) * req["size"]
    return visible(req, local)[start:start+req["size"]]


def pagination(req, ids, local=False):
    params = {} if local else {"id": address(req, ids)}
    if req["search"]:
        params["search"] = req["search"]
    page = pages.page_fields(req["page"], len(visible(req, local)), per_page=req["size"], **params)
    fields = {k.removeprefix("/headers/"): v for k, v in page.items() if k.startswith("/headers/")}
    if req["page"] > 1 and not selection(req, local):
        fields["link"].pop("prev")
        fields["x-prev-page"] = ""
    return fields


def error_response(req, local=False):
    if local:
        if req["role"] == "anonymous":
            return 401, "Credentials required"
        if req["id"] == PROJECT:
            return (403, "Insufficient permissions") if req["expected"] == 403 else (404, "Not found")
    return req["expected"], "403 Forbidden" if req["expected"] == 403 else MISSING[req["id"]]


def digest():
    ids = {key: i for i, key in enumerate((*GROUPS, "project"), 31)}
    plan = [(req, target(req, ids), [pagination(req, ids, flag) if req["expected"] == 200 else error_response(req, flag)
                                    for flag in (False, True)]) for req in requests(False)]
    entities = [(public(key, ids, "base"), group(key, ids, "base", "created")) for key in GROUPS]
    return ledger.digest(ledger.encode([PINS, ROUTES, GROUPS, GRANTS, tree.DEVELOPER, LOCAL_ORDER, entities, plan]))


def classify(req, data, ids, base, controls):
    for local in (False, True):
        keys = selection(req, local)
        order = "local" if local else "ce"
        expected = [public(key, ids, base) for key in keys]
        if ledger.encode(data) == ledger.encode(expected):
            return order, "public" if keys else "empty"
        native = ([controls[key] for key in keys] if req["id"] == GROUP else
                  [dict(row, path=GROUPS[key][0]) for key, row in zip(keys, expected, strict=True)])
        if ledger.encode(data) == ledger.encode(native):
            return order, "local"
    return "unknown", "unknown"


def projection(req, status, media, headers, order, fields, navigation, denial):
    success = status == req["expected"] == 200
    if success:
        ledger.require(denial is None and order in ("ce", "local", "unknown")
                       and fields in ("public", "empty", "local", "unknown")
                       and navigation in ("ce", "local", "unknown"), "invalid transfer page")
        if order == "unknown":
            ledger.require(fields == "unknown", "unrecognized transfer fields")
        else:
            ledger.require(order == "ce" or selection(req) != selection(req, True), "spurious transfer difference")
            has_rows = bool(selection(req, order == "local"))
            ledger.require(fields in ("local", "public") if has_rows else fields == "empty", "wrong transfer shape")
        if navigation != "unknown":
            changed = ["link"]
            if req["step"] == "short":
                changed.append("x-total")
            ledger.require(headers == ([] if navigation == "ce" else changed), "inconsistent transfer navigation")
        body = order == "ce" and fields in ("public", "empty")
    else:
        ledger.require(order is fields is navigation is None and denial in ("ce", "local", "unknown"),
                       "invalid transfer denial")
        if denial != "unknown":
            ledger.require(req["expected"] != 200 and status == error_response(req, denial == "local")[0]
                           and (denial == "ce" or error_response(req) != error_response(req, True)),
                           "inconsistent transfer error")
        body = denial == "ce"
    row = client.resource_projection(req, status, media, headers, body)
    row.update(order=order, fields=fields, navigation=navigation, denial=denial)
    for name in ("order", "fields", "navigation", "denial"):
        if row[name] in ("local", "unknown"):
            row["differences"].append("search" if name == "order" and req["search"] else name)
    return row


def inspect(req, status, headers, raw, base, ids, controls):
    content_type = headers.get("content-type")
    media = isinstance(content_type, str) and bool(re.fullmatch(
        r"application/json(?: *; *charset=utf-8)?", content_type, re.IGNORECASE))
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = None
    order = fields = navigation = denial = None
    got = {k: v for k, v in headers.items() if k != "content-type"}
    gaps = sorted(got)
    if status == req["expected"] == 200:
        order, fields = classify(req, data, ids, base, controls)
        if "link" in got:
            got["link"] = pages.links(got["link"], base, target(req, ids).partition("?")[0])
        expected = pagination(req, ids)
        gaps = sorted(k for k in expected.keys() | got.keys() if k not in got or got[k] != expected.get(k))
        navigation = "ce" if got == expected else "local" if got == pagination(req, ids, True) else "unknown"
    else:
        denial = "unknown"
        if req["expected"] != 200:
            for local in (False, True):
                code, message = error_response(req, local)
                if status == code and data == {"message": message}:
                    denial = "local" if local else "ce"
                    break
    return projection(req, status, media, gaps, order, fields, navigation, denial)


def replay(req, row):
    return projection(req, row["status"], row["media_ok"], row["headers"], row["order"], row["fields"],
                      row["navigation"], row["denial"])


def require_reads(data):
    ledger.require(data["unchanged"] is True and ledger.encode(data["initial"]) == ledger.encode(data["reloaded"]),
                   "unstable transfer destinations")
    observed = {}

    def consistent(key, value):
        ledger.require(observed.setdefault(key, value) == value, "inconsistent transfer page walk")

    for req, row in zip(requests(False), data["initial"], strict=True):
        ledger.require(ledger.encode(replay(req, row)) == ledger.encode(row) and row["media_ok"]
                       and "unknown" not in (row["order"], row["fields"], row["navigation"], row["denial"]),
                       "unconfirmed transfer observation")
        route = req["id"]
        if req["expected"] != 200:
            ledger.require(not row["headers"], "unexpected transfer denial headers")
            consistent((route, req["role"], "denial"), row["denial"])
            continue
        consistent((route, "navigation"), row["navigation"])
        if row["fields"] != "empty":
            consistent((route, "fields"), row["fields"])
        if req["step"] == "short":
            ledger.require(row["order"] == row["navigation"], "wrong filtered transfer count")
        elif not req["search"] and selection(req) != selection(req, True):
            consistent((route, "order"), row["order"])


def read(origin, credentials, _commit, _pid, *, api, ids, actors):
    detail = controls(api, origin, credentials, ids, actors)
    signature = ledger.digest(ledger.encode(detail))
    rows, snapshots = [], [signature]
    for req in requests(False):
        path = target(req, ids)
        status, headers, raw = client.resource_exchange(origin, credentials[req["role"]], "GET", path, None)
        row = inspect(req, status, headers, raw, origin.base, ids, detail)
        rows.append(row)
        snapshots.append([row, headers, ledger.digest(raw)])
    after = controls(api, origin, credentials, ids, actors)
    ledger.require(signature == ledger.digest(ledger.encode(after)), "transfer fixture changed during reads")
    return rows, snapshots
