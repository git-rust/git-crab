"""T02. Private inactive pipeline schedules and inert variables through a restart."""
from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection

MODE = "single_engine_schedules"
FIXTURE = "private-inactive-schedules"
STATE = "edited-schedule-variable"
GROUP = "t02-schedules"
PATH = GROUP + "/sample"
BASE = "/projects/:id/pipeline_schedules"
ONE = BASE + "/:pipeline_schedule_id"
VARIABLES = ONE + "/variables"
ACTIONS = dict(list="GET "+BASE, show="GET "+ONE, history="GET "+ONE+"/pipelines",
               create="POST "+BASE, edit="PUT "+ONE, remove="DELETE "+ONE,
               take="POST "+ONE+"/take_ownership", play="POST "+ONE+"/play",
               add="POST "+VARIABLES, variable="GET "+VARIABLES+"/:key",
               change="PUT "+VARIABLES+"/:key", drop="DELETE "+VARIABLES+"/:key")
ROUTES = {route: "schedule."+key for key, route in ACTIONS.items()}
PINS = {
    "lib/api/ci/pipeline_schedules.rb": "f7b35666328028537198d738153fb3d38c6b128e0bcec4f62063ceaa2f445e31",
    "lib/api/entities/ci/variable.rb": "de15a5f4a01944e1aaabe028703cbf007bf5cbe7a2e215ae9156b05c95fb8d1b",
    "lib/api/entities/ci/pipeline_schedule.rb": "6df45a2be2c3bc8ae2cffabc40411202af4aec3fc52eeea6a43d166134f54cbc",
    "lib/api/entities/ci/pipeline_schedule_details.rb": "9676100a8c435c57db4ed0340cb941077a63f985c2df0b7604faa8a967ef2a54",
    "app/policies/ci/pipeline_schedule_policy.rb": "58545deee7faffe230f10e1de4942e7a071a331f6cbfba7db77e621057d256c5",
    "app/finders/ci/pipeline_schedules_finder.rb": "971fc0f49534213fc0f55bf0b81b6d885e5c7be1c7f24305d43665dd9e92a5f8",
    "spec/requests/api/ci/pipeline_schedules_spec.rb": "c39ff35c6873d76b65fa57c2f0ef684d365c9426240d25323121c675d043abe3",
    "spec/fixtures/api/schemas/pipeline_schedule.json": "9092729c51f21ebb4e679e30d6fed2d1a9b0c7e5f57362f9aefc6bfca44f1002",
    "spec/fixtures/api/schemas/pipeline_schedules.json": "8469cb25ab92c5f7a1c5177ea886fbf213b107b38277315c51df767dae35f5a7",
    "spec/fixtures/api/schemas/pipeline_schedule_variable.json":
        "80a571a851c4ab17b5ad1b680d52628dd9cdabd11c51e00fecea4df64c4a5e20",
}
VALUE = dict(key="T02_COLOR", value="blue", variable_type="env_var")
TEMP = dict(VALUE, key="T02_OLD", value="gray")
FINAL = dict(VALUE, value="green")
CONFIG = dict(ref="refs/heads/main", active=False, cron="7 6 1 1 *", cron_timezone="UTC")


def check_ce(repo):
    for path, expected in PINS.items():
        ledger.require(ledger.digest(rest.git_blob(repo, ledger.CE, path)) == expected, "changed CE schedule API")


def item(action, step, expected=200, role="owner", **options):
    return dict(id=ACTIONS[action], action=action, kind="project", step=step, role=role, expected=expected, **options)


def writes():
    for name in ("keep", "discard"):
        yield item("create", name, 201, ref=name, payload=dict(CONFIG, description=name))
    yield item("create", "missing-cron", 400, field="cron",
               payload=dict(description="Incomplete", ref=CONFIG["ref"], active=False))
    for action, payload in (("create", dict(CONFIG, description="Denied")), ("edit", dict(description="Denied")),
                            ("take", None), ("play", None), ("remove", None), ("add", TEMP)):
        yield item(action, "denied", 403, "reporter", payload=payload)
    yield item("take", "already-owner")
    yield item("edit", "renamed", payload=dict(description="changed"))
    yield item("add", "missing-value", 400, field="value", payload=dict(key="T02_EMPTY"))
    yield item("add", "first", 201, payload=VALUE, variable=VALUE)
    yield item("add", "second", 201, payload=TEMP, variable=TEMP)
    yield item("change", "denied", 403, "reporter", payload=dict(value="denied"))
    yield item("drop", "denied", 403, "reporter")
    yield item("change", "new-value", variable=FINAL, payload=dict(value=FINAL["value"]))
    yield item("drop", "removed", 202, variable=TEMP)
    yield item("drop", "repeat", 404, variable=TEMP)
    yield item("remove", "removed", 204, ref="discard")
    yield item("remove", "repeat", 404, ref="discard")
    yield item("play", "removed", 404, ref="discard")


def requests(reloaded):
    if not reloaded:
        for req in writes():
            yield req
            if req["role"] == "reporter":
                yield dict(req, role="outsider", expected=404)
                yield dict(req, role="anonymous", expected=401)
    for role in ("owner", "reporter", "outsider", "anonymous"):
        denied = {"outsider": 404, "anonymous": 401}.get(role)
        if denied:
            yield item("list", "denied", denied, role)
        else:
            for scope, visible in (("active", []), ("inactive", ["keep"])):
                for page in range(1, len(visible)+2):
                    yield item("list", scope+"-"+str(page), role=role, page=page, visible=visible, query=dict(scope=scope))
        yield item("show", "current", denied or 200, role, encoded=True)
        yield item("history", "empty", denied or 200, role, **({} if denied else dict(page=1, visible=[])))
        yield item("variable", "current", denied or (403 if role == "reporter" else 200), role, encoded=True, variable=FINAL)
    yield item("variable", "removed", 404, variable=TEMP)
    yield item("show", "removed", 404, ref="discard")
    yield item("list", "bad-scope", 400, query=dict(scope="unknown"), field="scope")


def digest():
    return ledger.digest(ledger.encode([PINS, list(requests(False)), list(requests(True))]))


def target(req, ids, handles):
    verb, path = req["id"].split()
    address = quote(PATH, safe="") if req.get("encoded") else str(ids["project"])
    path = "/api/v4" + path.replace(":id", address)
    if ":pipeline_schedule_id" in path:
        path = path.replace(":pipeline_schedule_id", str(handles[req.get("ref", "keep")]))
    path = path.replace(":key", req.get("variable", VALUE)["key"])
    query = dict(req.get("query", {}))
    if "page" in req:
        query.update(page=req["page"], per_page=1)
    return verb, path + ("?" + urlencode(query) if query else "")


def variable(row, expected):
    return isinstance(row, dict) and all(row.get(k) == v for k, v in expected.items())


def variable_schema(row):
    return (isinstance(row, dict) and VALUE.keys() <= row.keys() <= VALUE.keys() | {"raw"}
            and all(isinstance(row[k], str) for k in VALUE) and type(row.get("raw", False)) is bool)


def timestamp(value):
    try:
        oracle.timestamp(value, "/schedule")
        return True
    except oracle.Failure:
        return False


def schema(row):
    required = set(CONFIG) | {"id", "description", "owner", "next_run_at", "created_at", "updated_at"}
    if not isinstance(row, dict) or not required <= row.keys() <= required | {"inputs", "variables", "last_pipeline"}:
        return False
    user = row["owner"]
    return (type(row["id"]) is int and type(row["active"]) is bool and isinstance(user, dict)
            and type(user.get("id")) is int and all(isinstance(user.get(k), str)
                for k in ("name", "username", "state", "avatar_url", "web_url"))
            and all(isinstance(row[k], str) for k in ("cron", "cron_timezone", "ref", "description", "next_run_at"))
            and all(row[k] is None or timestamp(row[k]) for k in ("created_at", "updated_at"))
            and row.get("last_pipeline") is None and row.get("inputs", []) == []
            and isinstance(row.get("variables", []), list)
            and all(variable_schema(v) for v in row.get("variables", [])))


def schedule(req, row, ids, handles):
    name = req.get("ref", "keep")
    description = name if req["action"] in ("create", "take") else "changed"
    if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] != handles[name]
            or row.get("description") != description or row.get("active") is not False
            or any(row.get(k) != v for k, v in CONFIG.items()) or not timestamp(row.get("next_run_at"))
            or not all(timestamp(row.get(k)) for k in ("created_at", "updated_at"))):
        return False
    user = row.get("owner")
    if (not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] != ids["owner"]
            or user.get("username") != "swap-lab" or user.get("state") != "active"):
        return False
    if req["action"] == "list":
        inputs_ok = row.get("inputs") == [] if req["role"] == "owner" else "inputs" not in row
        return "last_pipeline" not in row and "variables" not in row and inputs_ok
    if "last_pipeline" not in row or row["last_pipeline"] is not None:
        return False
    if req["action"] != "show" or req["role"] != "owner":
        return "variables" not in row and "inputs" not in row
    values = row.get("variables")
    return row.get("inputs") == [] and isinstance(values, list) and len(values) == 1 and variable(values[0], FINAL)


def valid(req, raw, ids, handles):
    expected = req["expected"]
    if expected == 204:
        return raw == b"", None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if expected < 400 else None
    if expected >= 400:
        key = "error" if expected == 400 else "message"
        return (isinstance(data, dict) and data.keys() == {key} and isinstance(data[key], str)
                and bool(data[key].strip()) and req.get("field", "") in data[key].lower()), None
    if "variable" in req:
        return variable(data, req["variable"]), variable_schema(data)
    if req["action"] in ("list", "history"):
        if not isinstance(data, list):
            return False, False
        length = len(req["visible"][req["page"]-1:req["page"]])
        return (len(data) == length and all(schedule(req, v, ids, handles) for v in data),
                all(schema(v) for v in data) if req["action"] == "list" else not data)
    return schedule(req, data, ids, handles), schema(data)


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] and status in (200, 201, 202)
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "unexpected schedule schema result")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    rows, snapshots = [], []
    for req in requests(reloaded):
        method, path = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, req.get("payload"))
        if req["action"] == "create" and req["expected"] == 201:
            ledger.require(status == 201, "schedule fixture write")
            ident = ledger.decode(raw)["id"]
            ledger.require(type(ident) is int and ident > 0 and ident not in handles.values(), "schedule identity")
            handles[req["ref"]] = ident
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(req, raw, ids, handles)
        query = dict(req.get("query", {}))
        if req["action"] == "history":
            query["pipeline_schedule_id"] = str(handles["keep"])
        fields = resource_pagination(dict(req, query=query), headers, origin.base, path, ids)
        rows.append(project(req, status, media == ("" if req["expected"] == 204 else "application/json"),
                            fields, body, checked if status == req["expected"] else None))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))):]
