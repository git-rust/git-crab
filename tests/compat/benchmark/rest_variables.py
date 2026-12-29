"""Private T02 CI variable contracts at instance, group and project scope."""

from urllib.parse import quote, urlencode

import ledger
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-variables"
PATH = GROUP + "/sample"
OPERATOR = "t02-variable-operator"
MODE = "single_engine_ci_variables"
FIXTURE = "private-ci-variables"
STATE = "scoped-hidden-removed"
BASE = {
    "project": "/projects/:id/variables",
    "group": "/groups/:id/variables",
    "instance": "/admin/ci/variables",
}
METHODS = {"list": "GET", "show": "GET", "create": "POST", "edit": "PUT", "delete": "DELETE"}
KEY = "SHARED_KEY"
PROTECTED = "PROTECTED_FILE"
REMOVED = "REMOVED_KEY"
SCOPE = "review/green"
PINS = {
    "lib/api/ci/variables.rb": "3ef5c8eae9fc7863c49430487dfdf37ad8018d9c79ed9593a07f49cf1bcfed37",
    "lib/api/admin/ci/variables.rb": "caef2ed5434cb64bb64c8684cb36129c74dbcb9ff41a33abe24644e45ac4822e",
    "lib/api/group_variables.rb": "0f8295ac082f7c10af5899172b6ea0f713293bb894afa5a003d05757ed6edbee",
    "lib/api/helpers/variables_helpers.rb": "f61e2cf888b7bf94e5b6cfcd06eb845842ac57b8ad6baa428d7e313844b1fc86",
    "lib/api/entities/ci/variable.rb": "de15a5f4a01944e1aaabe028703cbf007bf5cbe7a2e215ae9156b05c95fb8d1b",
    "app/models/ci/variable_value.rb": "a9443d003a5a9df11e0a4f168d960785512dce822b22bd48dbaa37a54241c2c4",
    "app/finders/ci/variables_finder.rb": "feddecf443611f2ef2159e63461c0deb57afd400eeede8ea0680c4ed7c09338f",
    "app/models/ci/group_variable.rb": "a63fb65844dc39333c2ff545c455c2b683c5440b497ecafb03ad1ab26ee6113b",
    "app/models/ci/instance_variable.rb": "754ae5c329f56285227139b96e9f17436076ac693ef7958a9faace91c5c60e88",
    "app/models/ci/variable.rb": "a61e040aeeb6c218e4875f54a32fb9586ac8aaa036018a186322e65e5e825f64",
    "spec/requests/api/ci/variables_spec.rb": "14993666488022302b9c8f375d4111ba57fd55f7b58809757b2db6eca97fd1df",
    "spec/requests/api/group_variables_spec.rb": "6c5f5f440808c422bf0b3e1aa297b3f7c7716c24c9b7a38aa755d2f682334fa1",
    "spec/requests/api/admin/ci/variables_spec.rb": "0cd9a439d327dfba977263598badeba6c623906a05cac6fb5e04d1fa57758622",
    "spec/fixtures/api/schemas/variable.json": "69bda595a362c62d49fcf64f3c829755db2ff6f216a57c36917a2e596fa73a1d",
    "spec/fixtures/api/schemas/variables.json": "5714bfda62143e6f645ad531e247c2daef36284c3dadaa9346b24ced36d11457",
    "spec/support/shared_examples/requests/admin_mode_shared_examples.rb": "eff3364b996f448852379f9d6751f31abe78b71123e07e8643485015d176075d",
}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed CI variable source"
        )


def route(kind, action):
    return METHODS[action] + " " + BASE[kind] + ("" if action in ("list", "create") else "/:key")


ROUTES = {route(k, a): f"variables.{k}.{a}" for k in BASE for a in METHODS}
DOMAINS = {key: ("W11" if "/admin/" in key else "W07") for key in ROUTES}


def item(kind, action, step, *, expected=200, key=KEY, **options):
    return dict(
        id=route(kind, action),
        kind=kind,
        action=action,
        step=step,
        expected=expected,
        key=key,
        role="admin" if kind == "instance" else "owner",
        **options,
    )


def denied(req):
    roles = (
        {"owner": 403, "outsider": 403} if req["kind"] == "instance" else {"reporter": 403, "outsider": 404}
    )
    for role, status in (roles | {"anonymous": 401}).items():
        yield dict(req, role=role, expected=status, step="denied")


def variable(kind, key=KEY, *, scoped=False, edited=False):
    private = key == PROTECTED
    hidden = private and kind != "instance"
    value = f"synthetic-{kind}-" + ("scoped-" if scoped else "") + ("edited" if edited else key)
    row = dict(
        key=key,
        variable_type="file" if private else "env_var",
        value=None if hidden else value,
        protected=private,
        raw=True,
        masked=private,
        hidden=hidden,
        description="changed" if edited else None,
    )
    if kind != "instance":
        row["environment_scope"] = SCOPE if scoped else "*"
    return row


def create(kind, key, step, *, scoped=False):
    row = variable(kind, key, scoped=scoped)
    payload = {k: v for k, v in row.items() if k not in ("hidden", "description")}
    if row["hidden"]:
        del payload["masked"]
        payload.update(masked_and_hidden=True, value=f"synthetic-{kind}-hidden")
    return item(kind, "create", step, expected=201, key=key, payload=payload, row=row)


def writes(kind):
    yield item(kind, "list", "empty", visible=[], page=1)
    yield item(kind, "show", "missing", expected=404)
    yield item(kind, "create", "missing.value", expected=400, payload=dict(key=KEY))
    first = create(kind, KEY, "shared")
    yield from denied(first)
    yield first
    yield dict(first, expected=400, step="duplicate")
    yield create(kind, PROTECTED, "protected")
    yield create(kind, REMOVED, "temporary")
    edit = item(
        kind,
        "edit",
        "replace",
        row=variable(kind, edited=True),
        payload=dict(value=f"synthetic-{kind}-edited", description="changed"),
    )
    yield from denied(edit)
    yield edit
    delete = item(kind, "delete", "remove", key=REMOVED, expected=204)
    if kind != "instance":
        yield dict(delete, step="wrong.filter", scope="test/absent", expected=404)
        delete["scope"] = "*"
    yield from denied(delete)
    yield delete
    yield dict(delete, step="retry", expected=404)
    if kind != "instance":
        yield create(kind, KEY, "scoped", scoped=True)
        yield item(kind, "show", "ambiguous", expected=409)
        yield item(kind, "delete", "ambiguous", expected=409)
        if kind == "project":
            yield item(kind, "edit", "ambiguous", expected=409, payload=dict(value="synthetic-wrong"))
        yield item(
            kind,
            "edit",
            "scoped",
            payload=dict(
                value=f"synthetic-{kind}-scoped-edited",
                description="changed",
                filter=dict(environment_scope=SCOPE),
            ),
            row=variable(kind, scoped=True, edited=True),
        )


def reads(kind):
    shared = variable(kind, edited=True)
    protected = variable(kind, PROTECTED)
    visible = [shared, protected]
    if kind != "instance":
        visible.append(variable(kind, scoped=True, edited=True))
    yield from denied(item(kind, "list", "list"))
    for page in range(1, len(visible) + 2):
        yield item(kind, "list", f"page.{page}", visible=visible, page=page)
    show = item(kind, "show", "protected", key=PROTECTED, row=protected, encoded=True)
    yield from denied(show)
    yield show
    yield item(kind, "show", "gone", key=REMOVED, expected=404, encoded=True)
    if kind == "instance":
        yield item(kind, "show", "shared", row=shared)
    else:
        yield item(kind, "show", "wildcard", scope="*", row=shared)
        yield item(kind, "show", "filtered", scope=SCOPE, row=visible[-1], encoded=True)
        yield item(kind, "show", "wrong.filter", scope="test/absent", expected=404)
        yield item(kind, "show", "multiple", expected=409)


def requests(reloaded):
    if not reloaded:
        for kind in BASE:
            yield from writes(kind)
    for kind in BASE:
        yield from reads(kind)


def digest():
    return ledger.digest(ledger.encode([PINS, list(requests(False)), list(requests(True))]))


def target(req, ids):
    method, path = req["id"].split()
    if req["kind"] != "instance":
        full = PATH if req["kind"] == "project" else GROUP
        owner = quote(full, safe="") if req.get("encoded") else str(ids[req["kind"]])
        path = path.replace(":id", owner)
    path = path.replace(":key", req["key"])
    if "scope" in req:
        path += "?" + urlencode({"filter[environment_scope]": req["scope"]})
    if "page" in req:
        path += "?" + urlencode(dict(page=req["page"], per_page=1))
    return method, "/api/v4" + path


def shape(row, kind):
    if not isinstance(row, dict):
        return False
    flags = {"masked", "hidden", "protected", "raw"}
    keys = flags | {"key", "description", "value", "variable_type"}
    if kind != "instance":
        keys.add("environment_scope")
        if not isinstance(row.get("environment_scope"), str):
            return False
    return (
        row.keys() == keys
        and all(type(row[k]) is bool for k in flags)
        and isinstance(row["key"], str)
        and isinstance(row["description"], (str, type(None)))
        and row["variable_type"] in ("file", "env_var")
        and (row["value"] is None and row["masked"] if row["hidden"] else isinstance(row["value"], str))
    )


def error_body(req, data):
    if not isinstance(data, dict):
        return False
    if req["step"] == "missing.value":
        return (
            data.keys() == {"error"} and isinstance(data["error"], str) and "value" in data["error"].lower()
        )
    if data.keys() != {"message"}:
        return False
    message = data["message"]
    if req["step"] == "duplicate":
        return (
            isinstance(message, dict)
            and message.keys() == {"key"}
            and isinstance(message["key"], list)
            and len(message["key"]) == 1
            and isinstance(message["key"][0], str)
            and "already been taken" in message["key"][0]
        )
    if not isinstance(message, str) or not message.strip():
        return False
    return req["expected"] != 409 or "filter[environment_scope]" in message


def valid(req, raw):
    if req["expected"] == 204:
        return raw == b"", None
    success = req["expected"] in (200, 201)
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if success else None
    if not success:
        return error_body(req, data), None
    if req["action"] == "list":
        page = req["page"]
        expected = req["visible"][page - 1 : page]
        checked = isinstance(data, list) and all(shape(row, req["kind"]) for row in data)
    else:
        expected = req["row"]
        checked = shape(data, req["kind"])
    return checked and data == expected, checked


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] and status in (200, 201)
    ledger.require(
        type(schema_ok) is bool if checked else schema_ok is None, "invalid variable shape verdict"
    )
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for req in requests(bool(handles)):
        method, path = target(req, ids)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(req, raw)
        fields = resource_pagination(dict(req, query={}), headers, origin.base, path, ids)
        rows.append(
            project(
                req,
                status,
                media == ("" if req["expected"] == 204 else "application/json"),
                fields,
                body,
                checked if status == req["expected"] else None,
            )
        )
        snapshots.append([status, headers, ledger.digest(raw)])
    handles["initialized"] = True
    return rows, snapshots[-len(list(requests(True))) :]
