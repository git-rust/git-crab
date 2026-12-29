"""T02 feature flag administration, strategy audiences and unauthenticated Unleash requests."""

from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-rollout"
PATH = GROUP + "/sample"
MODE = "single_engine_feature_audiences"
FIXTURE = "private-feature-audiences"
STATE = "owner-only-after-audience-change"
PINS = {
    "lib/api/helpers.rb": "90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e",
    "spec/fixtures/api/schemas/public_api/v4/feature_flags.json": "dd94b69f545b7f4b508bc3a83e83f0cabefd8899e0feeba3c723b693238e2843",
    "spec/fixtures/api/schemas/public_api/v4/feature_flag.json": "f6fac24de7f92a4d662ffcab5d67494957ed3190f35daa9d020fc9b402578cd5",
    "spec/fixtures/api/schemas/public_api/v4/feature_flag_scope.json": "1e0a98477bb4630b0606dab93337b02cc32e7eac2226d86963ecd533a12f9948",
    "spec/fixtures/api/schemas/public_api/v4/feature_flag_strategy.json": "eb52f34d08aca2747dbcf66ec5a45219927b1b819e7734c30b275135137c7b3b",
    "spec/fixtures/api/schemas/public_api/v4/operations/strategy.json": "4c019547d34e90fb9d04836f67240f17f69173efb3581da859172eeb13b1bd82",
    "spec/fixtures/api/schemas/public_api/v4/operations/user_list.json": "734d55ca432185eb663ae7aed4872f82d1d88608f9a45b0b4ae328bd61e9b84a",
    "spec/fixtures/api/schemas/public_api/v4/operations/scope.json": "a3ec30d572b4bca193586551b64e650914f4a0b52b3bd4938f694fbb0bf4cf3b",
    "app/finders/feature_flags_finder.rb": "5e50970f3a334b8b98bd7e912d6355182af95f3fa6e6da5fed7317cc1225b8e9",
    "app/finders/feature_flags_user_lists_finder.rb": "d5f562463dae0cf104678149a67ba652ebbc2b3ff478bef32fb9889819f8e791",
    "app/models/operations/feature_flag.rb": "979d6e074ba56779b80cdede0f81608674f6aeb1c0e4345d596be6df2ed5f633",
    "app/models/project_setting.rb": "58e8eb7c01b41512bda54209ff61214b650f934d527019c5dc6c48d45029f00d",
    "app/policies/project_policy.rb": "b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5",
    "app/services/feature_flags/create_service.rb": "3c0ffad659d508d3e40de4c01631a502589f797fd23ec42a86ab35f0fd04576f",
    "lib/api/entities/feature_flag.rb": "de5515bcea2a7e5c787a4442360649f771192e839fc3ea070ff83304baa90036",
    "lib/api/feature_flags.rb": "eeef5d833134ec4cd050a6a7a4db5d3dd455fcff4bc781745473f5e278e8b860",
    "spec/requests/api/feature_flags_spec.rb": "c822d63860da64b0a139a421c7f14c3cb223a4bf702f1eae5344c17218ee15b5",
    "lib/api/feature_flags_user_lists.rb": "bb42104b6a0627d5a0b2484362af5ab9bacf081a5c1618e639e89d326076bac0",
    "spec/requests/api/feature_flags_user_lists_spec.rb": "41fcba06e2ea96133860d8378b9d1526321bdb691bb06c6bf6a1c438a730052e",
    "lib/api/unleash.rb": "d6df445b3c9215bbcfc212d53eadd8470ea6becdae992f026fbf5ffe4de16ac3",
    "spec/requests/api/unleash_spec.rb": "c050e505ed302d9750e03cf97b1d6dccfd8d80e11c3018c5a0b75609cedaa3e7",
    "lib/api/entities/feature_flag/user_list.rb": "eb566302ae26bf52501af25d37c65fa92e02c8a8dba99d036bce759cb72d9c82",
    "lib/api/entities/feature_flag/basic_user_list.rb": "5491b7f495fd63c312325afc510f8fef5dc1f8800418c4faa82d561af24e5f1f",
    "lib/api/entities/feature_flag/settings.rb": "47373b0be7c47be9d19a62ff8444512c87a15db1f9bd45827454aa32161513db",
    "lib/api/entities/feature_flag/scope.rb": "81dc4c56a551bdac1fe96fc5a78807826768434a0f9e1923818dd998c768c855",
    "lib/api/entities/feature_flag/strategy.rb": "35cd05de304cf3ee8da27a5896f5a04b8895dc322d96fc6c30f312ff3e04d82e",
}
FLAGS = "/projects/:id/feature_flags"
LISTS = FLAGS + "_user_lists"
SETTING = FLAGS + "_settings"
CLIENT = "/feature_flags/unleash/:project_id"
PATHS = {
    "list": "GET " + FLAGS,
    "create": "POST " + FLAGS,
    "show": "GET " + FLAGS + "/:feature_flag_name",
    "edit": "PUT " + FLAGS + "/:feature_flag_name",
    "delete": "DELETE " + FLAGS + "/:feature_flag_name",
    "audiences": "GET " + LISTS,
    "add": "POST " + LISTS,
    "audience": "GET " + LISTS + "/:iid",
    "change": "PUT " + LISTS + "/:iid",
    "remove": "DELETE " + LISTS + "/:iid",
    "settings": "GET " + SETTING,
    "limit": "PUT " + SETTING,
    "unleash": "GET " + CLIENT,
    "legacy": "GET " + CLIENT + "/features",
    "features": "GET " + CLIENT + "/client/features",
    "register": "POST " + CLIENT + "/client/register",
    "metrics": "POST " + CLIENT + "/client/metrics",
}
ROUTES = {path: "rollout." + key for key, path in PATHS.items()}
DOMAINS = dict.fromkeys(ROUTES, "W10")
CLIENTS = ("unleash", "legacy", "features", "register", "metrics")
CONTROL = "control"
TARGET = "rollout"
OLD = "alpha"
NEW = "bravo"
AUDIENCES = {
    OLD: dict(name="Team Red", user_xids="one,two"),
    NEW: dict(name="Team Red", user_xids="two,three"),
    CONTROL: dict(name="Team Blue", user_xids="four"),
}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest,
            "changed CE feature contract",
        )


def req(action, step, expected=200, *, role="owner", **extra):
    return dict(
        id=PATHS[action],
        action=action,
        kind="project",
        step=step,
        role=role,
        expected=expected,
        **extra,
    )


def denied(r):
    # Both management APIs look up the private project before role authorization.
    for role, code in (("reporter", 403), ("outsider", 404), ("anonymous", 404)):
        yield dict(r, role=role, expected=code)


def pages(action, step, visible, **query):
    for page in range(1, len(visible) + 2):
        yield req(action, step + "." + str(page), visible=visible, page=page, query=query)


def writes():
    yield req("settings", "default", minimum="developer")
    yield req("limit", "invalid", 400, payload=dict(minimum_role="guest"))
    yield from pages("list", "empty", [])
    yield from pages("audiences", "empty", [])
    for alias in (CONTROL, OLD):
        add = req("add", alias, 201, slot=alias, payload=AUDIENCES[alias], role="maintainer")
        if alias == OLD:
            yield from denied(add)
        yield add
    yield from pages("audiences", "search", [OLD], search="red")
    yield req("audience", "lookup", slot=OLD, encoded=True)
    yield req(
        "create",
        "baseline",
        201,
        slot=CONTROL,
        payload=dict(name=CONTROL, active=False),
    )
    create = req(
        "create",
        "targeted",
        201,
        slot=TARGET,
        version=OLD,
        role="maintainer",
        payload=dict(
            name=TARGET,
            version="new_version_flag",
            description="rollout",
            strategies=[
                dict(
                    name="gitlabUserList",
                    parameters={},
                    user_list_id="$list",
                    scopes=[dict(environment_scope="production")],
                )
            ],
        ),
    )
    yield from denied(create)
    yield create
    yield dict(create, step="duplicate", expected=400)
    yield req("create", "version", 400, payload=dict(name="invalid", version="unknown"))
    yield req("remove", "referenced", 409, slot=OLD)
    change = req(
        "change",
        "replace",
        slot=NEW,
        payload=dict(user_xids=AUDIENCES[NEW]["user_xids"]),
        encoded=True,
    )
    yield from denied(change)
    yield change
    yield req("show", "updated", slot=TARGET, version=NEW)
    yield from pages("list", "all", [CONTROL, TARGET])
    yield from pages("list", "enabled", [TARGET], scope="enabled")
    yield from pages("list", "disabled", [CONTROL], scope="disabled")
    edit = req(
        "edit",
        "disable",
        slot=TARGET,
        version=NEW,
        encoded=True,
        payload=dict(active=False),
        off=True,
    )
    yield from denied(edit)
    yield edit
    delete = req("delete", "remove", slot=CONTROL)
    yield from denied(delete)
    yield delete
    yield dict(delete, step="again", expected=404)
    remove = req("remove", "spare", 204, slot=CONTROL)
    yield from denied(remove)
    yield remove
    yield dict(remove, step="again", expected=404)
    limit = req("limit", "tighten", minimum="owner", payload=dict(minimum_role="owner"))
    yield from denied(limit)
    yield limit
    yield req("limit", "lower", 403, role="maintainer", payload=dict(minimum_role="developer"))
    yield req(
        "edit",
        "reenable",
        403,
        role="maintainer",
        slot=TARGET,
        payload=dict(active=True),
    )
    yield req("change", "stale", 403, role="maintainer", slot=NEW, payload=AUDIENCES[OLD])
    for key in ("register", "metrics"):
        yield req(key, "no-instance", 401, role="anonymous", payload={})


def requests(reloaded):
    if not reloaded:
        yield from writes()
    yield from pages("list", "after", [TARGET], scope="disabled")
    yield from pages("list", "enabled.after", [], scope="enabled")
    yield from pages("audiences", "after", [NEW])
    yield from pages("audiences", "absent", [], search="blue")
    yield req("show", "removed", 404, slot=CONTROL)
    yield req("audience", "removed", 404, slot=CONTROL)
    for r in (
        req("settings", "retained", minimum="owner"),
        req("show", "retained", slot=TARGET, version=NEW, off=True),
        req("audience", "retained", slot=NEW),
    ):
        yield r
        yield dict(r, role="maintainer", expected=403 if r["action"] == "audience" else 200)
        yield from denied(r)
    for action in ("list", "audiences"):
        yield from denied(req(action, "denied"))
    for action in CLIENTS[:3]:
        yield req(action, "no-instance", 401, role="anonymous")


def digest():
    return ledger.digest(ledger.encode([PINS, list(requests(False)), list(requests(True))]))


def list_key(slot):
    return OLD if slot == NEW else slot


def target(r, ids, handles):
    verb, path = r["id"].split()
    parent = quote(PATH, safe="") if r.get("encoded") else str(ids["project"])
    path = path.replace(":id", parent).replace(":project_id", str(ids["project"]))
    if ":iid" in path:
        ledger.require(list_key(r["slot"]) in handles, "missing list handle")
        path = path.replace(":iid", str(handles[list_key(r["slot"])]["iid"]))
    if ":feature_flag_name" in path:
        path = path.replace(":feature_flag_name", r["slot"])
    if "page" in r:
        path += "?" + urlencode(dict(r["query"], page=r["page"], per_page=1))
    payload = r.get("payload")
    if payload and "strategies" in payload:
        ledger.require(OLD in handles, "missing audience for strategy")
        strategy = dict(payload["strategies"][0], user_list_id=handles[OLD]["id"])
        payload = dict(payload, strategies=[strategy])
    return verb, "/api/v4" + path, payload


def positive(n):
    return type(n) is int and n > 0


def remember(r, row, pid, handles):
    slot = r["slot"]
    if r["action"] == "add":
        if (
            row.get("name") != AUDIENCES[slot]["name"]
            or not positive(row.get("project_id"))
            or row["project_id"] != pid
            or slot in handles
            or row.get("id") == row.get("iid")
        ):
            return False
        for key in ("id", "iid"):
            if not positive(row.get(key)) or any(
                row[key] == handles[x][key] for x in (OLD, CONTROL) if x in handles
            ):
                return False
        handles[slot] = {"id": row["id"], "iid": row["iid"]}
    elif slot == TARGET:
        strategies = row.get("strategies")
        if row.get("name") != slot or not isinstance(strategies, list) or len(strategies) != 1:
            return False
        strategy = strategies[0]
        if not isinstance(strategy, dict) or not positive(strategy.get("id")):
            return False
        scopes = strategy.get("scopes")
        if (
            not isinstance(scopes, list)
            or len(scopes) != 1
            or not isinstance(scopes[0], dict)
            or not positive(scopes[0].get("id"))
        ):
            return False
        handles["strategy"] = strategy["id"]
        handles["scope"] = scopes[0]["id"]
    return True


def expected_row(slot, version, off, pid, handles):
    if slot in (OLD, NEW, CONTROL) and version is None:
        ids = handles[list_key(slot)]
        path = f"/{PATH}/-/feature_flags_user_lists/{ids['iid']}"
        return dict(AUDIENCES[slot], **ids, project_id=pid, path=path, edit_path=path + "/edit")
    flags = dict(
        name=slot,
        active=slot == TARGET and not off,
        description="rollout" if slot == TARGET else None,
        scopes=[],
        strategies=[],
        version="new_version_flag",
    )
    if slot == TARGET:
        audience = dict(AUDIENCES[version], **handles[OLD])
        flags["strategies"] = [
            dict(
                name="gitlabUserList",
                parameters={},
                id=handles["strategy"],
                user_list=audience,
                scopes=[dict(id=handles["scope"], environment_scope="production")],
            )
        ]
    return flags


def validate_row(r, row, slot, pid, handles):
    if not isinstance(row, dict):
        return False, False
    try:
        for key in ("created_at", "updated_at"):
            oracle.timestamp(row.get(key), "/rollout")
        flag = r["action"] in ("list", "show", "create", "delete", "edit")
        expected = expected_row(
            slot,
            r.get("version", NEW) if flag else None,
            r.get("off", r["step"].startswith("after.")),
            pid,
            handles,
        )
    except (oracle.Failure, KeyError):
        return False, False
    actual = {k: v for k, v in row.items() if k not in ("created_at", "updated_at")}
    return ledger.encode(actual) == ledger.encode(expected), same_shape(actual, expected)


def same_shape(value, expected):
    if type(value) is not type(expected):
        return False
    if isinstance(expected, dict):
        return value.keys() == expected.keys() and all(same_shape(value[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(value) == len(expected) and all(
            same_shape(a, b) for a, b in zip(value, expected, strict=True)
        )
    return True


def valid(r, raw, pid, handles, *, save=False):
    code = r["expected"]
    if code == 204:
        return raw == b"", None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if code in (200, 201) else None
    if code >= 400:
        if code == 400 and r["step"] == "invalid":
            return (
                isinstance(data, dict)
                and data.keys() == {"error"}
                and isinstance(data["error"], str)
                and "minimum_role" in data["error"]
            ), None
        if not isinstance(data, dict) or data.keys() != {"message"}:
            return False, None
        message = data["message"]
        if code == 409:
            return message == ["User list is associated with a strategy"], None
        if r["step"] == "duplicate":
            return message == ["Name has already been taken"], None
        if code == 400:
            return message == "Version is invalid", None
        if code == 404:
            missing = "404 Not found" if r["role"] == "owner" else "404 Project Not Found"
            return message == missing, None
        return message == {401: "401 Unauthorized", 403: "403 Forbidden"}[code], None
    if "minimum" in r:
        return (
            data == dict(minimum_role=r["minimum"]),
            isinstance(data, dict)
            and data.keys() == {"minimum_role"}
            and isinstance(data["minimum_role"], str),
        )
    if "page" in r:
        expected = r["visible"][r["page"] - 1 : r["page"]]
        if not isinstance(data, list) or len(data) != len(expected):
            return False, False
        return validate_row(r, data[0], expected[0], pid, handles) if data else (True, True)
    if code == 201 and save and (not isinstance(data, dict) or not remember(r, data, pid, handles)):
        return False, False
    return validate_row(r, data, r["slot"], pid, handles)


def project(r, status, media, headers, body, schema_ok):
    row = resource_projection(r, status, media, headers, body)
    checked = status == r["expected"] and status in (200, 201)
    ledger.require(
        type(schema_ok) is bool if checked else schema_ok is None,
        "invalid feature schema verdict",
    )
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for r in requests(bool(handles)):
        verb, path, payload = target(r, ids, handles)
        status, headers, raw = exchange(origin, credentials[r["role"]], verb, path, payload)
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(r, raw, ids["project"], handles, save=status == r["expected"])
        fields = resource_pagination(r, headers, origin.base, path, ids)
        rows.append(
            project(
                r,
                status,
                media == ("" if r["expected"] == 204 else "application/json"),
                fields,
                body,
                checked if status == r["expected"] else None,
            )
        )
        snapshots.append([status, headers, ledger.digest(raw)])
    handles["initialized"] = True
    return rows, snapshots[-len(list(requests(True))) :]
