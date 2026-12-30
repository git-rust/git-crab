"""T02 direct and inherited group membership through update, removal and restart."""

import re
from urllib.parse import quote

import ledger
import rest
import rest_client as client
from pipelines_contract import matches, positive, stamp


MODE = "single_engine_group_members"
FIXTURE = "private-group-members"
STATE = "updated-term-and-inherited-fallback"
DIRECT = "GET /groups/:id/members/:user_id"
ALL = "GET /groups/:id/members/all/:user_id"
UPDATE = "PUT /groups/:id/members/:user_id"
REMOVE = "DELETE /groups/:id/members/:user_id"
ROUTES = {DIRECT: "group-member.direct", ALL: "group-member.effective",
          UPDATE: "group-member.update", REMOVE: "group-member.remove"}
ROOT = "t02-members"
PATHS = {"parent": ROOT, "child": ROOT + "/nested"}
NAMES = {"owner": "swap-lab", "reporter": "reporter", "maintainer": "labmaint", "outsider": "outsider"}
GRANTS = (("parent", "reporter", 20), ("child", "reporter", 40), ("child", "maintainer", 30))
EXPIRES = "2099-12-31"
ERRORS = {
    "anonymous": (401, "401 Unauthorized"),
    "forbidden": (403, "403 Forbidden"),
    "group": (404, "404 Group Not Found"),
    "member": (404, "404 Not found"),
    "inherited-only": (404, "404 Not found"),
    "past": (400, {"expires_at": ["cannot be a date in the past"]}),
    "lower": (400, {"access_level": [
        "should be greater than or equal to Reporter inherited membership from group " + ROOT]}),
}
LOCAL = {
    "anonymous": "Credentials required",
    "forbidden": "Insufficient permissions",
    "member": "Not found",
    "past": "Membership expiration cannot be in the past",
    "lower": "Access level cannot be lower than inherited membership",
}
PINS = ledger.unique((path, sha) for sha, path in (
    ("7d76d9a744af7e5975aed2f2403813a5d51d89e16ea88dc85ea5ddad978bafe2", "app/finders/group_members_finder.rb"),
    ("0d17007fbb6baf9e7bf8eeee9d14b28d5fa328305af3b0e9d9a56a150c8d2468", "app/models/member.rb"),
    ("9c4caba8a98d5ca9e7c70e649eb89a331082a166c01f32fbe37baa6719ddd4e1", "app/models/members/members/invited_private_group_accessibility_assigner.rb"),
    ("663981a2152efcd1743a38c635f2503cc6dc25ae89296d140f8c4f5242b4432e", "app/policies/group_member_policy.rb"),
    ("d44898147ae0d6ca5848f0969e3639c47c472c3bac5619e6ef1d826792a5d94f", "app/policies/group_policy.rb"),
    ("dff82cdc8c710bd92edf734ed909d19f990eaca0bcaf89bfd0fa1db3f9e2c5dc", "app/services/members/create_service.rb"),
    ("63fbf929e9f8b803fb78f37d5199903883d6a8e6ae8d12c2e1ec4606de760b19", "app/services/members/creator_service.rb"),
    ("fd2a07d0669e8e13d556d7c702cda61e663f3f111343be65863abf36b1b431e5", "app/services/members/groups/creator_service.rb"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("99aa2ab6b30201ce361bcbae6e3d56991fdebd3c3115c922d6ab8b5c2af358cc", "lib/api/entities/member.rb"),
    ("ccea5d284e6633476f5bbacdaf167bbbe42c4a427d08cd9662b7bdffc0b8b0da", "lib/api/entities/user_basic.rb"),
    ("6d323ca508a9bedd348d192ac28f6d9ec62d8a302c5cce8e9b3e585759dc498b", "lib/api/entities/user_safe.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("5c21f0f9cd31954c215996ae119b3dbbafc66f303f43c6ea8ce2005d92c3c27e", "lib/api/helpers/members_helpers.rb"),
    ("6ca8e9a5f88e9ed101ad87f0d6950d747ebf6df4137c092ad19f7e45984f6196", "lib/api/members.rb"),
    ("d8ecd4fb452ae5b984eff1b56117961443326dac79f3b07bf94250d9a84e1b23", "spec/requests/api/members_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed group membership source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[332].strip() == "mount ::API::Members", "missing members mount")
        if path == "lib/api/members.rb":
            lines = raw.decode().splitlines()
            ledger.require('"group" =>' in lines[13] and "resource source_type.pluralize" in lines[28],
                           "missing group loop")
            for route, line in zip(ROUTES, (99, 124, 188, 216), strict=True):
                method, suffix = route.split(" /groups/")
                ledger.require(lines[line-1].strip().startswith(f'{method.lower()} "{suffix}",'),
                               "changed group member endpoint")


def item(route, role, step, who, *, group="child", encoded=False, level=None, expires=None,
         inherited=False, error=None, payload=None):
    status = ERRORS[error][0] if error else 204 if route == REMOVE else 200
    return dict(id=route, role=role, step=step, who=who, group=group, encoded=encoded, level=level,
                expires=expires, grant="parent" if inherited else group, error=error, payload=payload, expected=status)


def changes():
    for route in (DIRECT, ALL):
        yield item(route, "owner", "before-grant", "reporter", level=40)
        yield item(route, "owner", "before-term", "maintainer", level=30, encoded=True)
    yield item(UPDATE, "owner", "past", "maintainer", error="past",
               payload=dict(access_level=40, expires_at="2000-01-01"))
    yield item(UPDATE, "owner", "lower", "reporter", error="lower", payload=dict(access_level=10))
    yield item(DIRECT, "owner", "kept-term", "maintainer", level=30)
    yield item(ALL, "owner", "kept-grant", "reporter", level=40)
    yield item(UPDATE, "owner", "promote", "maintainer", encoded=True, level=40, expires=EXPIRES,
               payload=dict(access_level=40, expires_at=EXPIRES))
    yield item(REMOVE, "owner", "revoke", "reporter")
    yield item(REMOVE, "owner", "retry", "reporter", encoded=True, error="inherited-only")
    yield item(UPDATE, "owner", "inherited-only", "reporter", error="inherited-only", payload=dict(access_level=30))
    for role, error in (("reporter", "forbidden"), ("outsider", "group"), ("anonymous", "anonymous")):
        yield item(UPDATE, role, "denied", "maintainer", error=error, payload=dict(access_level=20))
        yield item(REMOVE, role, "denied", "maintainer", error=error, encoded=True)


def requests(reloaded):
    if not reloaded:
        yield from changes()
    yield from readbacks()


def readbacks():
    for route in (DIRECT, ALL):
        for role in ("owner", "reporter", "maintainer"):
            for address in ("id", "path"):
                encoded = address == "path"
                yield item(route, role, "term-"+address, "maintainer", level=40, expires=EXPIRES, encoded=encoded)
                yield item(route, role, "fallback-"+address, "reporter", encoded=encoded,
                           level=20 if route == ALL else None, inherited=True,
                           error="member" if route == DIRECT else None)
            yield item(route, role, "absent", "outsider", error="member")
            if role == "maintainer":
                yield item(route, role, "parent", "reporter", group="parent", error="forbidden")
            else:
                yield item(route, role, "parent", "reporter", group="parent", level=20)
        for role in ("outsider", "anonymous"):
            for address in ("id", "path"):
                yield item(route, role, "denied-"+address, "maintainer", encoded=address == "path",
                           error="group" if role == "outsider" else "anonymous")
        yield item(route, "owner", "missing", "reporter", group="missing", error="group")


def target(req, ids, actors):
    group = req["group"]
    key = quote(PATHS[group], safe="") if req["encoded"] else str(ids[group])
    method, path = req["id"].split()
    return method, "/api/v4" + path.replace(":id", key).replace(":user_id", str(actors[req["who"]]))


def profile(role, actors, base):
    user, name = actors[role], NAMES[role]
    return dict(id=user, username=name, name=name, public_email=None, state="active", locked=False,
                web_url=f"{base}/{name}", avatar_url=f"{base}/api/v4/users/{user}/avatar")


def digest():
    ids = dict(parent=21, child=22, missing=2147483647)
    actors = dict(owner=11, reporter=12, maintainer=13, outsider=14)
    plan = [[(r, target(r, ids, actors)) for r in requests(phase)] for phase in (False, True)]
    profiles = [profile(role, actors, "origin") for role in NAMES]
    return ledger.digest(ledger.encode([PINS, ROUTES, PATHS, NAMES, GRANTS, ERRORS, LOCAL, profiles, plan]))


def projection(req, status, media, headers, shape, creator, two_factor):
    member = req["expected"] == 200
    if member:
        ledger.require(shape in ("member", "unknown") and creator in ("owner", "absent", "invalid")
                       and two_factor in ("off", "absent", "invalid"), "invalid member observation")
        complete = shape == "member" and creator == "owner" and (
            two_factor == ("off" if req["role"] == "owner" else "absent"))
    else:
        ledger.require(creator is None and two_factor is None, "unexpected profile evidence")
        if req["expected"] == 204:
            ledger.require(shape in ("empty", "unknown"), "invalid deletion observation")
            complete = shape == "empty"
        else:
            ledger.require(shape in ("error", "unknown")
                           or (shape == "local" and req["error"] in LOCAL)
                           or (shape == "hidden-parent" and req["step"] == "parent" and req["role"] == "maintainer"
                               and status == 404), "invalid group error observation")
            complete = shape == "error"
    row = client.resource_projection(req, status, media, headers, complete)
    row.update(shape=shape, creator=creator, two_factor=two_factor)
    if member:
        if shape != "member":
            row["differences"].append("member")
        if creator != "owner":
            row["differences"].append("created_by")
        if two_factor != ("off" if req["role"] == "owner" else "absent"):
            row["differences"].append("two_factor_enabled")
    return row


def inspect(req, status, headers, raw, base, actors, created):
    content_type = headers.get("content-type")
    media = "content-type" not in headers if req["expected"] == 204 else (
        isinstance(content_type, str) and bool(re.fullmatch(
            r"application/json(?: *; *charset=utf-8)?", content_type, re.IGNORECASE)))
    try:
        body = ledger.decode(raw) if raw else None
    except (ValueError, RecursionError):
        body = None
    shape, creator, two_factor = "unknown", None, None
    if req["expected"] == 200:
        fields = profile(req["who"], actors, base)
        fields.update(access_level=req["level"], expires_at=req["expires"],
                      created_at=created[req["grant"], req["who"]])
        data = body if isinstance(body, dict) else {}
        if matches(data, fields) and data.keys() <= fields.keys() | {"created_by", "two_factor_enabled"}:
            shape = "member"
        creator = "absent" if "created_by" not in data else "invalid"
        if ledger.encode(data.get("created_by")) == ledger.encode(profile("owner", actors, base)):
            creator = "owner"
        two_factor = "absent" if "two_factor_enabled" not in data else "invalid"
        if data.get("two_factor_enabled") is False:
            two_factor = "off"
    elif req["expected"] == 204:
        if not raw:
            shape = "empty"
    else:
        error = req["error"]
        if body == {"message": ERRORS[error][1]}:
            shape = "error"
        elif error in LOCAL and body == {"message": LOCAL[error]}:
            shape = "local"
        elif (req["step"] == "parent" and req["role"] == "maintainer" and status == 404
              and body == {"message": ERRORS["group"][1]}):
            shape = "hidden-parent"
    return projection(req, status, media, sorted(set(headers) - {"content-type"}), shape, creator, two_factor)


def replay(req, row):
    return projection(req, row["status"], row["media_ok"], row["headers"], row["shape"],
                      row["creator"], row["two_factor"])


def require_reads(data):
    tail = data["initial"][-len(data["reloaded"]):]
    ledger.require(data["unchanged"] is True and ledger.encode(tail) == ledger.encode(data["reloaded"]),
                   "unstable group membership")
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(phase == "reloaded"), data[phase], strict=True):
            ledger.require(ledger.encode(replay(req, row)) == ledger.encode(row), "changed group member projection")
            ledger.require(row["media_ok"] and not row["headers"] and row["shape"] != "unknown"
                           and row["creator"] != "invalid" and row["two_factor"] != "invalid"
                           and (req["role"] == "owner" or row["two_factor"] != "off")
                           and (row["status"] == req["expected"] or row["shape"] == "hidden-parent"),
                           "unconfirmed membership observation")


def seed(api, origin, credentials, actors):
    ledger.require(actors.keys() == NAMES.keys() and all(map(positive, actors.values()))
                   and len(set(actors.values())) == len(actors), "invalid membership actors")
    owner = credentials["owner"]
    ids = dict(missing=2147483647)
    for group, path in PATHS.items():
        name = path.split("/")[-1]
        data = dict(path=name, name=name, visibility="private")
        if group == "child":
            data["parent_id"] = ids["parent"]
        row = api(origin, owner, "/groups", data)
        number = row["id"]
        ledger.require(positive(number) and number not in ids.values()
                       and matches(row, dict(full_path=path, visibility="private")), "invalid membership group")
        ids[group] = number
    created = {}
    for group, who, level in GRANTS:
        row = api(origin, owner, f"/groups/{ids[group]}/members", dict(user_id=actors[who], access_level=level))
        ledger.require(matches(row, dict(id=actors[who], access_level=level, expires_at=None))
                       and stamp(row["created_at"]), "invalid direct grant")
        created[group, who] = row["created_at"]
    project = api(origin, owner, "/projects",
                  dict(name="sample", path="sample", namespace_id=ids["child"], visibility="private",
                       auto_devops_enabled=False, initialize_with_readme=False, builds_access_level="disabled"))
    ledger.require(positive(project["id"]) and matches(project, dict(visibility="private",
                   path_with_namespace=PATHS["child"] + "/sample")), "wrong membership project")
    ids["project"] = project["id"]
    return dict(ids=ids, created=created, phase="initial")


def controls(api, origin, owner, actors, handles, *, changed):
    ids, created = handles["ids"], handles["created"]
    term = (40, EXPIRES) if changed else (30, None)
    root = {"owner": (50, None), "reporter": (20, None)}
    direct = {"owner": (50, None), "maintainer": term}
    if not changed:
        direct["reporter"] = (40, None)
    effective = root | direct
    for group, suffix, grants in (("parent", "", root), ("child", "", direct), ("child", "/all", effective)):
        members = api(origin, owner, f"/groups/{ids[group]}/members{suffix}")
        ledger.require(isinstance(members, list) and len(members) == len(grants), "wrong member count")
        for role, (level, expiry) in grants.items():
            fields = dict(id=actors[role], username=NAMES[role], access_level=level, expires_at=expiry)
            if role != "owner":
                source = "parent" if role == "reporter" and (changed or group == "parent") else "child"
                fields["created_at"] = created[source, role]
            ledger.require(sum(matches(row, fields) for row in members) == 1, "wrong membership list")
    for role in ("reporter", "maintainer"):
        row = api(origin, owner, f"/projects/{ids['project']}/members/all/{actors[role]}")
        ledger.require(matches(row, dict(id=actors[role], username=NAMES[role], access_level=effective[role][0])),
                       "wrong child project access")


def read(origin, credentials, _commit, _pid, *, api, actors, handles):
    phase = handles["phase"]
    ledger.require(phase in ("initial", "reloaded"), "repeated membership writes")
    handles["phase"] = "running"
    owner = credentials["owner"]
    rows = []

    def observe(req):
        method, path = target(req, handles["ids"], actors)
        status, headers, raw = client.resource_exchange(origin, credentials[req["role"]], method, path, req["payload"])
        row = inspect(req, status, headers, raw, origin.base, actors, handles["created"])
        rows.append(row)
        return [row, headers, ledger.digest(raw)]

    if phase == "initial":
        controls(api, origin, owner, actors, handles, changed=False)
        for req in changes():
            observe(req)
    controls(api, origin, owner, actors, handles, changed=True)
    snapshots = [observe(req) for req in readbacks()]
    controls(api, origin, owner, actors, handles, changed=True)
    handles["phase"] = "reloaded" if phase == "initial" else "finished"
    return rows, snapshots
