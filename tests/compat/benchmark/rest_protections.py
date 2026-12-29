"""Private repository ref mutations, legacy branch controls and protected refs."""
import subprocess
import time
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_branches as branches
import rest_snippet_notes as common
from rest_client import resource_exchange as exchange
from rest_requests import DENIED

GROUP = "t02-protections"
PATH = GROUP + "/sample"
MODE = "single_engine_ref_protections"
FIXTURE = "private-ref-protections"
STATE = "merged-ancestor-and-protected-refs"
ADMINS = ("owner", "maintainer")
ROLES = (*ADMINS, "reporter", "outsider", "anonymous")
NAMES = ("guard/alpha", "guard/beta", "guard/temporary")
ALPHA, BETA, TEMP = NAMES
TIPS = {"branch": {ALPHA: "old", BETA: "tip", TEMP: "tip"},
        "tag": {ALPHA: "tip", BETA: "old", TEMP: "tip"}}
PREFIX = {"branch": "refs/heads/", "tag": "refs/tags/"}
LABEL = {30: "Developers + Maintainers", 40: "Maintainers"}
RULE = {"guard": "branch", "release": "tag"}
PINS = ledger.unique((path, sha) for sha, path in (
    ("cbe895e25d9e755adfc95d78ed444d09ae5b5ccd8cc05be36e5225ccc2a7f47f", "app/finders/protected_branches_finder.rb"),
    ("7c7f7f96598fb0cce1cfed7dfcb804ebea06db204c6aba0de9f88d60c1afdee0", "app/models/concerns/protected_ref.rb"),
    ("3793c3040fd26bdb455ad42293cea02c3bc651a24f3bb29820e8500194984171", "app/models/concerns/protected_ref_access.rb"),
    ("bd692a799617eaba1c5ac224da144501ed6bc5b5f3013a255facadcf1eceaf4e", "app/models/concerns/protected_ref_deploy_key_access.rb"),
    ("0b04537261d14b2c52b6b5f528fa333cb152e2049fa0cdada44fee2bc9c104a1", "app/models/protected_branch.rb"),
    ("72bed4bebf6bb024f881c70d9d960dac25469e9d8c9dd93273181441995287bd", "app/models/protected_branch/merge_access_level.rb"),
    ("f39964d21f2f1e8edcbfe9da258cd5a9a05fc0d1008c69b13c6f9e7caa01e3ca", "app/models/protected_branch/push_access_level.rb"),
    ("937e1b35d71792d2371c6e8d1d07b3bc77c36d7c3a785963ee3cf40e24f18196", "app/models/protected_tag.rb"),
    ("df462e7ffb0a67f1ed2021de8b27dea222d8b1aed63613c5fbd6cab29eb3b39d", "app/models/protected_tag/create_access_level.rb"),
    ("6179774767c024bc063f92bca7fb34a8974685d8d150f6363650ae25914f5ce4", "app/models/repository.rb"),
    ("fd207700b0818a9001de1f4d1966564f1af368a6642bc07b483af1ea252b5087", "app/services/branches/delete_merged_service.rb"),
    ("0d3377b1457adc78b21a8de260a7fa1d3a50c26aa20579f8537c6d5ed11e7bc1", "app/services/branches/validate_new_service.rb"),
    ("b9162c300a51110f079d544109169b95c7e45c573eee91e7f22e349054980a82", "app/services/protected_branches/legacy_api_create_service.rb"),
    ("bcd50f3d3c90ae1640e485126a635794a623dcf9d204514e6c1819c525a629ac", "app/services/protected_branches/legacy_api_update_service.rb"),
    ("22a105de8ba09c1612d208cf27bb8a6160e90c8b132a34d2c180fc08cfa8a0e2", "app/services/tags/create_service.rb"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("9f6e28d725f1a2fdcc00da09bd24dbf04b10c90fc0ead661ec053d4276736089", "doc/api/tags.md"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("f3fc04fc29d4f492b5814487f4468c7c373dabcbb0dbe96a3e303805d8b7fd74", "lib/api/branches.rb"),
    ("9a96f70ccbe7e57222e852f30e7609c274eabe48e9938ed551ac4a52ed07c870", "lib/api/entities/branch.rb"),
    ("1437ca5bdf08d0676387a1a860f0c7ba8f679e0da62d94ca63ef6677c6634104", "lib/api/entities/commit.rb"),
    ("22c9d22ed23aab9f838ebd261a689972612695448202dad4515b4b49dd8b1f52", "lib/api/entities/protected_branch.rb"),
    ("8eaf59a9974fd13068820fc5b3fb941a3cb5becc208146714d2b1b80097336bd", "lib/api/entities/protected_ref_access.rb"),
    ("a300b3bdc82ad31aa0de260164797ca7d243e27bdde6a9b893801eadb4924793", "lib/api/entities/protected_tag.rb"),
    ("70fb59eb58e7895ff2a22d58e265bad98f4cf4fbcfb51ce3c4dff9047dbcf89e", "lib/api/entities/tag.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("d6a3977b9b959525dd9202a9eadd2506ddc490c6832979a266121e128fb7ff5b", "lib/api/helpers/protected_branches_helpers.rb"),
    ("68607d3160104f00bbc18ecf46877f7d6e578e8cd24f970e96c7af9ef15a5fc3", "lib/api/protected_branches.rb"),
    ("e7cbe3472aa5bb18777268e97d597ec474d31e30094fca59a8c44aba5e130c53", "lib/api/protected_tags.rb"),
    ("f00e26a939bc3bdc600221dd1f3ec798f9945d75f3c30b8be30e1f046afffcaf", "lib/api/tags.rb"),
    ("f904796c4e984d82abfd66d10be8e76ab058ca343410e47c191315ddbc96dc5a", "lib/gitlab/git/tag.rb"),
    ("04da7d9354e905754c39fe946982455da17b5cc49d24f77565a3ffff2f986c07", "lib/gitlab/gitaly_client/operation_service.rb"),
    ("39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51", "lib/gitlab/pagination/offset_header_builder.rb"),
    ("c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25", "lib/gitlab/pagination/offset_pagination.rb"),
    ("fb307ce256e8c0dbe3e78e78330829168ad5af49df845a6100cd00dfea8ecf8e", "spec/fixtures/api/schemas/entities/protected_ref_access.json"),
    ("36ffd5b8d2499d526ddface5c773b260c7d5e40eb6578fe9946c45a478d84fdf", "spec/fixtures/api/schemas/protected_branch.json"),
    ("96e310c903aa1ba4e5676250b5767b37e74f9d8007ee152de7993437dca72a96", "spec/fixtures/api/schemas/protected_branches.json"),
    ("713dccf59d623b7f720370c2b86f3592be2b6fd58583f10e851d130da3aa0e9b", "spec/fixtures/api/schemas/protected_tag.json"),
    ("7626cf3e8913e509aaebf3e9d3f71dc5693c7bc82ee70cc01f7b032997c42fa7", "spec/fixtures/api/schemas/protected_tags.json"),
    ("55a5279681d7158ae8ba361baa281b77a6e438f7feff0dbd818aea0c2957b809", "spec/fixtures/api/schemas/public_api/v4/branch.json"),
    ("78158379b5962916d0e645eb974a903c900ac7ce9076e9592b7ca08cc4790bd1", "spec/fixtures/api/schemas/public_api/v4/tag.json"),
    ("61ca165917bd79b5aafed8070e290be0c3a30ebd92fc3faa286936514b5b4507", "spec/requests/api/branches_spec.rb"),
    ("27b9e7dcc9b009311b705a5e80bd5833ec11cce365f4ede9f29aecf2d1691982", "spec/requests/api/protected_branches_spec.rb"),
    ("902284e666e936f2ed1bb306f4ed1caaf8db5e5dd4a20c213b0309b6b1a224a4", "spec/requests/api/protected_tags_spec.rb"),
    ("a1da5eca86f01ec054f92bf0722fb70f730871c2ada9f1f8cde9e543d173079f", "spec/requests/api/tags_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed protected ref source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {255: "Branches", 372: "ProtectedBranches", 373: "ProtectedTags", 390: "Tags"}
            ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                           "missing CE ref route group")


def route(kind, action):
    path = "/projects/:id/"
    if action == "cleanup":
        return "DELETE " + path + "repository/merged_branches"
    resource = RULE.get(kind, kind)
    path += ("protected_" if kind in RULE else "repository/") + ("branches" if resource == "branch" else "tags")
    if action not in ("list", "create"):
        path += "/:" + dict(branch="branch", tag="tag_name").get(kind, "name")
    if action in ("protect", "unprotect"):
        path += "/" + action
    method = dict(create="POST", delete="DELETE", protect="PUT", unprotect="PUT", edit="PATCH").get(action, "GET")
    return method + " " + path


ACTIONS = {"branch": ("create", "delete", "protect", "unprotect", "cleanup"), "tag": ("create", "delete"),
           "guard": ("list", "show", "create", "edit", "delete"), "release": ("list", "show", "create", "delete")}
ROUTES = {route(kind, action): f"ref_protection.{kind}.{action}" for kind, actions in ACTIONS.items() for action in actions}


def item(kind, action, step, name=ALPHA, expected=200, role="owner", **args):
    if expected == 403:
        args["error"] = dict(message="403 Forbidden")
    if expected == 404:
        msg = dict(branch="404 Branch Not Found", tag="404 Tag Not Found").get(kind, "404 Not found")
        args["error"] = DENIED if step == "denied" else dict(message=msg)
    return dict(id=route(kind, action), kind=kind, action=action, step=step, name=name, role=role, expected=expected, **args)


def create(kind, name, tip, step, role="owner", expected=201, **kwargs):
    key = "branch" if kind == "branch" else "tag_name"
    return item(kind, "create", step, name, expected, role, payload={key: name, "ref": tip}, **kwargs)


def levels(kind, name):
    if kind == "guard":
        return dict(push_access_level=30 if name == BETA else 40, merge_access_level=30 if name == ALPHA else 40)
    return dict(create_access_level=30 if name == ALPHA else 40)


def denied(kind, action, name=ALPHA, payload=None):
    for role in ROLES[2:]:
        yield item(kind, action, "denied", name, 403 if role == "reporter" else 404, role, payload=payload)


def ref_writes(kind):
    for name, tip in TIPS[kind].items():
        yield create(kind, name, tip, name.split("/")[1], "maintainer" if name == BETA else "owner")
    duplicate = "Branch already exists" if kind == "branch" else f"Tag {ALPHA} already exists"
    yield create(kind, ALPHA, TIPS[kind][BETA], "duplicate", expected=400, error=dict(message=duplicate))
    key = "branch" if kind == "branch" else "tag_name"
    yield item(kind, "create", "missing.ref", expected=400, payload={key: "absent"}, error=dict(error="ref is missing"))
    invalid = "Branch name is invalid" if kind == "branch" else "Tag name invalid. Tag names cannot have spaces in them."
    yield create(kind, "bad name", "tip", "invalid", expected=400, error=dict(message=invalid))
    yield from denied(kind, "create", "blocked", {key: "blocked", "ref": "tip"})
    yield from denied(kind, "delete", TEMP)
    for role in ADMINS:
        name = "discard/" + role
        yield create(kind, name, "old", "discard", role)
        yield item(kind, "delete", "remove", name, 204, role)
        yield item(kind, "delete", "retry", name, 404, role)


def rule_writes(kind):
    for name, role in ((ALPHA, "owner"), (BETA, "maintainer"), (TEMP, "owner"), ("guard/drop", "maintainer")):
        yield item(kind, "create", name.split("/")[1], name, 201, role, payload=dict(name=name, **levels(kind, name)))
    error = f"Protected branch '{ALPHA}' already exists" if kind == "guard" else ["Name has already been taken"]
    yield item(kind, "create", "duplicate", expected=409 if kind == "guard" else 422,
               payload=dict(name=ALPHA), error=dict(message=error))
    yield item(kind, "create", "missing.name", expected=400, payload={}, error=dict(error="name is missing"))
    yield from denied(kind, "create", "guard/denied", dict(name="guard/denied"))
    yield from denied(kind, "delete")
    if kind == "guard":
        for role, value in (("owner", True), ("maintainer", False), ("maintainer", True)):
            yield item(kind, "edit", "enable" if value else "disable", role=role, payload=dict(allow_force_push=value))
        yield from denied(kind, "edit", payload=dict(allow_force_push=False))
    for role, name in zip(ADMINS, (TEMP, "guard/drop")):
        yield item(kind, "delete", "remove", name, 204, role)
        yield item(kind, "delete", "retry", name, 404, role)


def writes():
    for kind in PREFIX:
        yield from ref_writes(kind)
    for role in ADMINS:
        opts = dict(developers_can_push=role == "owner", developers_can_merge=role == "maintainer")
        yield item("branch", "protect", "change", TEMP, role=role, payload=opts)
        yield item("guard", "show", "legacy", TEMP, role=role, legacy=opts)
    yield from denied("branch", "protect", TEMP, dict(developers_can_push=True))
    yield from denied("branch", "unprotect", TEMP)
    for role in ADMINS:
        yield item("branch", "unprotect", "clear", TEMP, role=role)
        yield item("guard", "show", "cleared", TEMP, 404, role)
    for action in ("protect", "unprotect"):
        yield item("branch", action, "missing", "absent", 404)
    for kind in RULE:
        yield from rule_writes(kind)
    for role in ADMINS:
        yield create("branch", "obsolete/" + role, "old", "obsolete", role)
        if role == "owner":
            yield create("branch", "obsolete/second", "old", "second")
            yield from denied("branch", "cleanup")
        yield item("branch", "cleanup", "prune", expected=202, role=role, error=dict(message="202 Accepted"))


def reads():
    for kind in RULE:
        for role in ROLES:
            if role in ("outsider", "anonymous") or (role == "reporter" and kind == "release"):
                for action in ("list", "show"):
                    yield item(kind, action, "denied", expected=403 if role == "reporter" else 404, role=role)
                continue
            query = dict(search="guard") if kind == "guard" else {}
            for page, size in ((1, 100), (1, 1), (2, 1), (3, 1)):
                yield item(kind, "list", "all" if size == 100 else f"page.{page}", page=page, per_page=size,
                           visible=[ALPHA, BETA], query=query, role=role)
            if kind == "guard":
                yield item(kind, "list", "filtered", page=1, per_page=1, visible=[BETA], query=dict(search="beta"), role=role)
                yield item(kind, "list", "empty", page=1, per_page=1, visible=[], query=dict(search="absent"), role=role)
            for name in NAMES:
                yield item(kind, "show", name.split("/")[1], name, 404 if name == TEMP else 200, role)


def requests(reloaded):
    refs = {"refs/heads/main": "tip"}
    for req in writes():
        kind, expected = req["kind"], req["expected"]
        if kind in PREFIX:
            key = PREFIX[kind] + req["name"]
            if expected == 201:
                refs[key] = req["payload"]["ref"]
            elif expected == 204:
                del refs[key]
            elif expected == 202:
                req["before"] = refs.copy()
                refs = {key: tip for key, tip in refs.items() if not key.startswith("refs/heads/obsolete/")}
            req["refs"] = refs.copy()
        if not reloaded:
            yield req
    for req in reads():
        if req["step"] == "all":
            req["refs"] = refs.copy()
        yield req


def digest():
    return ledger.digest(ledger.encode([PINS, PATH, ROUTES, TIPS, LABEL, list(requests(False)), list(requests(True))]))


def project_key(req, ids):
    return PATH if req["role"] in ("reporter", "maintainer") else str(ids["project"])


def target(req, ids):
    method, path = req["id"].split()
    path = path.replace(":id", quote(project_key(req, ids), safe=""))
    for key in (":branch", ":tag_name", ":name"):
        path = path.replace(key, quote(req["name"], safe=""))
    if "page" in req:
        path += "?" + urlencode(dict(page=req["page"], per_page=req["per_page"], **req["query"]))
    return method, "/api/v4" + path


def payload(req, handles):
    data = req.get("payload")
    return dict(data, ref=handles[data["ref"]]) if data and "ref" in data else data


def ref_entity(row, kind, name, tip, handles, base, *, protected=False, push=False, merge=False, can_push=True, readback=False):
    if not isinstance(row, dict) or not isinstance(row.get("commit"), dict):
        return False, False
    sha = handles[tip]
    commit = row["commit"]
    project = base + "/" + PATH
    matches = (row.get("name") == name and row.get("protected") is protected
               and commit.get("id") == sha and commit.get("short_id") == sha[:8]
               and commit.get("parent_ids") == ([] if tip == "old" else [handles["old"]])
               and commit.get("title") == f"Fixture {tip} [skip ci]"
               and commit.get("web_url") == project + "/-/commit/" + sha)
    if kind == "tag":
        # Creation documents null. Gitaly readback has an empty message.
        message = "" if readback else None
        matches = (matches and row.get("target") == sha and row.get("message", False) == message
                   and row.get("created_at", "") is None and row.get("release") is None)
        shape = (row.keys() <= {"name", "target", "commit", "release", "message", "created_at", "protected"}
                 and isinstance(row.get("name"), str) and isinstance(row.get("target"), str)
                 and isinstance(row.get("message", False), (str, type(None)))
                 and isinstance(row.get("created_at", False), (str, type(None)))
                 and type(row.get("protected")) is bool and row.get("release") is None
                 and branches.schema_valid(commit, "commit/basic.json"))
    else:
        matches = (matches and row.get("default") is False and row.get("merged") is (tip == "old")
                   and row.get("can_push") is can_push and row.get("developers_can_push") is push
                   and row.get("developers_can_merge") is merge and row.get("web_url") == project + "/-/tree/" + name)
        shape = branches.schema_valid(row, "branch.json")
    return matches, shape


def stable_id(row, kind, field, name, handles, save):
    value = row.get("id")
    if not common.numeric(value):
        return False
    key = kind, field, name
    if save:
        if any(isinstance(k, tuple) and k[:2] == key[:2] and v == value for k, v in handles.items()):
            return False
        handles[key] = value
    return handles.get(key) == value


def rule(row, req, name, handles):
    if not isinstance(row, dict):
        return False, False
    kind = req["kind"]
    saving = req["action"] == "create" or "legacy" in req
    if "legacy" in req:
        # Legacy PUT returns a Branch, so there is no prior rule ID for this GET.
        handles = {}
    shape = isinstance(row.get("name"), str)
    matches = row.get("name") == name
    if kind == "guard":
        force = req.get("payload", {}).get("allow_force_push", not saving and name == ALPHA)
        matches = matches and row.get("allow_force_push") is force
        shape = shape and type(row.get("allow_force_push")) is bool and stable_id(row, kind, "branch", name, handles, saving)
    policy = levels(kind, name)
    if "legacy" in req:
        policy = dict(push_access_level=30 if req["legacy"]["developers_can_push"] else 40,
                      merge_access_level=30 if req["legacy"]["developers_can_merge"] else 40)
    for field, expected in policy.items():
        values = row.get(field + "s")
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
            return False, False
        access = values[0]
        matches = (matches and type(access.get("access_level")) is int and access["access_level"] == expected
                   and access.get("access_level_description") == LABEL[expected] and access.get("deploy_key_id") is None)
        shape = (shape and stable_id(access, kind, field, name, handles, saving)
                 and ("deploy_key_id" in access) == (field != "merge_access_level")
                 and type(access.get("access_level", "")) in (int, type(None))
                 and isinstance(access.get("access_level_description", False), (str, type(None))))
    return matches, shape


def listing(req, rows, handles, orders):
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in rows):
        return False, False
    names = [row["name"] for row in rows]
    key = req["kind"], req["role"]
    if req["step"] == "all":
        # CE list endpoints do not promise a sort order. Lock each actor's
        # complete, independently checked set before walking single-item pages.
        if sorted(names) != sorted(req["visible"]):
            return False, False
        orders[key] = names
    elif req["step"].startswith("page."):
        if key not in orders or names != orders[key][req["page"] - 1:req["page"]]:
            return False, False
    elif names != req["visible"]:
        return False, False
    checks = [rule(row, req, row["name"], handles) for row in rows]
    return all(body for body, _ in checks), all(shape for _, shape in checks)


def valid(req, raw, handles, orders, base):
    if req["expected"] == 204:
        return raw == b"", None
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "error" in req else False
    if "error" in req:
        return row == req["error"], None
    if req["action"] == "list":
        return listing(req, row, handles, orders)
    if req["kind"] in RULE:
        return rule(row, req, req["name"], handles)
    if req["action"] == "create":
        return ref_entity(row, req["kind"], req["name"], req["payload"]["ref"], handles, base)
    options = req.get("payload", {})
    return ref_entity(row, "branch", req["name"], "tip", handles, base, protected=req["action"] == "protect",
                      push=options.get("developers_can_push", False), merge=options.get("developers_can_merge", False))


def cross_check(req):
    return req["action"] == "show" and req["name"] in NAMES and req["step"] in ("alpha", "beta", "temporary")


def alternate(origin, token, req, ids, handles):
    kind, name = RULE[req["kind"]], req["name"]
    path = "/api/v4/projects/" + quote(project_key(req, ids), safe="")
    path += "/repository/" + ("branches/" if kind == "branch" else "tags/") + quote(name, safe="")
    status, headers, raw = exchange(origin, token, "GET", path, None)
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    verdict = ref_entity(row, kind, name, TIPS[kind][name], handles, origin.base,
                         protected=name != TEMP, push=name == BETA, merge=name == ALPHA,
                         can_push=req["role"] in ADMINS, readback=True)
    ok = status == 200 and headers.get("content-type", "").split(";")[0] == "application/json" and all(verdict)
    return ok, [status, headers, ledger.digest(raw)]


def observe(read_refs, wanted, *, pending=None, timeout=10):
    """Wait only for the exact merged ancestors selected for asynchronous deletion."""
    deadline = time.monotonic() + timeout
    previous = pending
    fingerprint = None
    for _ in range(40):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            raw = read_refs(remaining)
        except subprocess.TimeoutExpired:
            break
        fingerprint = ledger.digest(raw.encode())
        pairs = [line.partition("\t") for line in raw.splitlines()]
        actual = {name: sha for sha, sep, name in pairs if sep}
        if len(actual) != len(pairs) or time.monotonic() > deadline:
            break
        if actual == wanted:
            return True, fingerprint
        if previous is None or not wanted.items() < actual.items() <= previous.items():
            break
        previous = actual
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    return False, fingerprint


def expected_refs(refs, handles):
    return {name: handles[tip] for name, tip in refs.items()}


def project(req, status, media, headers, body, schema_ok, refs_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    for key, value, needed in (("refs", refs_ok, "refs" in req), ("alternate", alternate_ok, cross_check(req))):
        ledger.require(type(value) is bool if needed else value is None, "invalid ref readback")
        if value is False:
            row["differences"].append(key)
    return dict(row, refs_ok=refs_ok, alternate_ok=alternate_ok)


def seed(api, origin, owner, ids, handles):
    for tip in ("old", "tip"):
        row = api(origin, owner, f"/projects/{ids['project']}/repository/commits",
                  dict(branch="main", commit_message=f"Fixture {tip} [skip ci]",
                       actions=[dict(action="create", file_path=tip + ".txt", content=tip + "\n")]))
        ledger.hexadecimal(row["id"], 40)
        ledger.require(row["id"] not in handles.values()
                       and row["parent_ids"] == ([] if tip == "old" else [handles["old"]]), "wrong ancestor fixture")
        handles[tip] = row["id"]


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    restart = "ready" in handles
    if not restart:
        ledger.require(observe(read_refs, {"refs/heads/main": handles["tip"]})[0], "unexpected initial refs")
        handles["ready"] = True
    rows, snapshots, orders = [], [], {}
    for req in requests(restart):
        method, path = target(req, ids)
        token = credentials[req["role"]]
        before = expected_refs(req["before"], handles) if "before" in req else None
        intact = before is None or observe(read_refs, before)[0]
        status, headers, raw = exchange(origin, token, method, path, payload(req, handles))
        body, shape = valid(req, raw, handles, orders, origin.base)
        expected = req["expected"]
        media = headers.get("content-type", "").split(";")[0]
        fields = branches.resource_pagination(dict(req, kind="project"), headers, origin.base, path,
                                              dict(project=project_key(req, ids)))
        refs_ok = fingerprint = None
        if "refs" in req:
            refs_ok, fingerprint = observe(read_refs, expected_refs(req["refs"], handles),
                                           pending=before if status == 202 else None)
            refs_ok = intact and refs_ok
        other, detail = alternate(origin, token, req, ids, handles) if cross_check(req) else (None, None)
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None, refs_ok, other))
        snapshots.append([status, headers, ledger.digest(raw), fingerprint, detail])
    return rows, snapshots[-len(list(requests(True))) :]
