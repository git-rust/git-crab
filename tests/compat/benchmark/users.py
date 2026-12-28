"""W01 ordinary user and preferences contracts grounded in pinned CE examples."""

import re
import subprocess

import ce_sources
import ledger
import oracle
import rest

PINS = {
    "basic": "333cb546e302e732670430c307a5c2e8babb0ec59f486486a619a073c3e95675",
    "basics": "8c5743aa67cb02e3a0a980ca1627f050b4ef3340f2039d699c2da7e73f433fc7",
    "public": "7d628ba01879e64620a30d8d14676281f011c1f86574963bbae66935c69d599e",
}
USERS = "spec/requests/api/users_spec.rb"
PREFS = "spec/requests/api/users_preferences_spec.rb"
READ = "GET /user/preferences"
WRITE = "PUT /user/preferences"
TONES = ("default", "light", "medium_light", "medium", "medium_dark", "dark")
ACTORS = {"owner": "swapowner", "peer": "swapreader"}
DIFFS = dict(view_diffs_file_by_file=True, show_whitespace_in_diffs=False)
ERROR = "emoji_skin_tone does not have a valid value"
ACTIVE = ("seed", "restart")


def case(name, route, line, *, role="owner", status=200, schema=None, subject=None, payload=None,
         expected=None, stages=ACTIVE, uppercase=False):
    return dict(case_id="w01." + name, role=role, route=route, status=status, schema=schema,
                subject=subject, payload=payload, expected=expected or {}, stages=stages, uppercase=uppercase,
                selector=(PREFS if route in (READ, WRITE) else USERS) + "#L" + str(line))


def plan():
    rows = [
        case("self", "GET /user", 3673, schema="public", subject="owner"),
        case("self.anonymous", "GET /user", 3716, role="anonymous", status=401),
        case("detail", "GET /users/:id", 859, schema="basic", subject="owner"),
        case("directory.anonymous", "GET /users", 400, role="anonymous", status=403),
        case("exact", "GET /users", 579, schema="basics", subject="peer"),
        case("folded", "GET /users", 587, schema="basics", subject="peer", uppercase=True),
        case("exact.anonymous", "GET /users", 406, role="anonymous", schema="basics", subject="peer"),
        case("folded.anonymous", "GET /users", 415, role="anonymous", schema="basics", subject="peer", uppercase=True),
        case("absent.anonymous", "GET /users", 424, role="anonymous", schema="basics", subject="absent"),
        case("preferences.anonymous", READ, 17, role="anonymous", status=401),
        case("preferences.peer", READ, 9, role="peer", expected=dict(emoji_skin_tone="default")),
        case("preferences.initial", READ, 9, expected=dict(emoji_skin_tone="default"), stages=("seed",)),
        case("diff.write", WRITE, 27, payload=DIFFS, expected=DIFFS, stages=("seed",)),
        case("diff.read", READ, 27, expected=DIFFS),
        case("invalid.empty", WRITE, 71, status=400, payload={}, stages=("seed",)),
        case("invalid.key", WRITE, 87, status=400, payload=dict(jawn=True), stages=("seed",)),
        case("invalid.boolean", WRITE, 95, status=400, payload=dict(view_diffs_file_by_file=3), stages=("seed",)),
        case("invalid.tone", WRITE, 62, status=400, payload=dict(emoji_skin_tone="purple"),
             expected=dict(error=ERROR), stages=("seed",)),
        case("invalid.read", READ, 62, expected={**DIFFS, "emoji_skin_tone": "default"}, stages=("seed",)),
    ]
    for tone in TONES:
        value = {"emoji_skin_tone": tone}
        rows.append(case("tone." + tone, WRITE, 51, payload=value, expected=value, stages=("seed",)))
        rows.append(case("tone." + tone + ".read", READ, 51, expected=value, stages=("seed",)))
    rows += [
        case("saved", READ, 51, expected={**DIFFS, "emoji_skin_tone": "dark"}),
        case("restart.write", WRITE, 27, payload=dict(view_diffs_file_by_file=False),
             expected=dict(view_diffs_file_by_file=False, show_whitespace_in_diffs=False), stages=("restart",)),
        case("restart.read", READ, 27, expected=dict(view_diffs_file_by_file=False, show_whitespace_in_diffs=False),
             stages=("restart",)),
        case("peer.unchanged", READ, 9, role="peer", expected=dict(emoji_skin_tone="default")),
    ]
    return rows


def profile():
    return [dict(case_id=row["case_id"], role=row["role"], data_state="two-confirmed-users",
                 config="public-visibility", domain="W01", driver="contract", client="rest-v4",
                 legs=list(ledger.LEGS), steps=[dict(id=stage, kind="write" if row["route"] == WRITE
                                                    else "readback" if stage == "restart" else "read")
                                              for stage in row["stages"]]) for row in plan()]


def reviews():
    rows = plan()
    for route in sorted({r["route"] for r in rows}):
        matching = [r for r in rows if r["route"] == route]
        yield dict(kind="rest", id=route, domain="W01", fixture="two-confirmed-users",
                   clients=["rest-v4"], roles=sorted({r["role"] for r in matching}),
                   data_states=["two-confirmed-users"], scenario_ids=[r["case_id"] for r in matching])


def sources(checkout):
    head = subprocess.check_output([*ce_sources.git(checkout), "rev-parse", "HEAD"], text=True).strip()
    if head != ledger.CE or rest.git_blob(checkout, head, "VERSION").decode().strip() != ce_sources.VERSION:
        raise ValueError("unexpected CE revision")
    schemas = {}
    for kind, digest in PINS.items():
        raw = rest.git_blob(checkout, head, "spec/fixtures/api/schemas/public_api/v4/user/" + kind + ".json")
        if ledger.digest(raw) != digest:
            raise ValueError("changed user schema")
        schemas[kind] = ledger.decode(raw)
    specs = {path: rest.git_blob(checkout, head, path).decode().splitlines() for path in (USERS, PREFS)}
    model = rest.git_blob(checkout, head, "app/models/user_preference.rb").decode().splitlines()
    if model[14].strip() != "EMOJI_SKIN_TONES = { " + ", ".join(
            name + ": " + str(i) for i, name in enumerate(TONES)) + " }.freeze":
        raise ValueError("unexpected CE preference enum")
    for item in plan():
        path, n = item["selector"].split("#L")
        if not specs[path][int(n) - 1].strip().startswith(("it '", 'it "')):
            raise ValueError("wrong CE selector")
    registration = (ledger.ROOT / rest.CAPTURE).read_bytes()
    if ledger.digest(registration) != rest.CAPTURE_SHA or not {r["id"] for r in reviews()} <= {
            " ".join(x) for x in ledger.decode(registration)["routes"]}:
        raise ValueError("unregistered user route")
    return schemas


def schema_errors(body, rule, schemas, path=""):
    """Subset used by the three digest-locked CE schemas. Only schema paths may be reported."""
    if "$ref" in rule:
        if rule["$ref"] != "basic.json":
            raise ValueError("unsupported schema reference")
        return schema_errors(body, schemas["basic"], schemas, path)
    types = rule["type"]
    if isinstance(types, str):
        types = [types]
    actual = {bool: "boolean", int: "integer", float: "number", str: "string", type(None): "null",
              list: "array", dict: "object"}.get(type(body))
    if actual not in types and not (actual == "integer" and "number" in types):
        return [path + ":type"]
    if actual == "object":
        result = [path + "/" + key + ":missing" for key in rule.get("required", []) if key not in body]
        for key, child in rule["properties"].items():
            if key in body:
                result.extend(schema_errors(body[key], child, schemas, path + "/" + key))
        return result
    if actual == "array":
        return [err for value in body for err in schema_errors(value, rule["items"], schemas, path + "/*")]
    if actual == "string":
        if "enum" in rule and body not in rule["enum"]:
            return [path + ":enum"]
        if "pattern" in rule and not re.fullmatch(rule["pattern"], body):
            return [path + ":pattern"]
        if rule.get("format") == "date-time":
            try:
                oracle.timestamp(body, path)
            except oracle.Failure:
                return [path + ":date-time"]
    return []


def target(row, ids):
    method, path = row["route"].split(" ")
    if path == "/users/:id":
        path = "/users/" + str(ids[row["subject"]])
    elif path == "/users" and row["subject"]:
        name = ACTORS.get(row["subject"], "w01unused")
        path += "?username=" + (name.upper() if row["uppercase"] else name)
    return method, path


def assess(row, status, headers, body, ids, schemas):
    differences = []
    schema = row["schema"]
    result = dict(case_id=row["case_id"], expected_status=row["status"], status=status,
                  differences=differences, schema=schema, schema_valid=None)
    if type(status) is not int or status != row["status"]:
        differences.append("status")
    if headers.get("Content-Type") != "application/json":
        differences.append("media_type")
    if not differences and schema:
        errors = schema_errors(body, schemas[schema], schemas)
        result["schema_valid"] = not errors
        differences.extend(sorted(set(errors)))
        subject = row["subject"]
        if schema == "basics":
            length = int(subject != "absent")
            if not isinstance(body, list) or len(body) != length:
                differences.append("count")
                return result
            if row["role"] == "owner":
                if not all(name in headers for name in ("X-Page", "X-Total", "X-Per-Page",
                                                        "X-Total-Pages", "X-Next-Page", "X-Prev-Page", "Link")):
                    differences.append("pagination")
            if not length:
                return result
            body = body[0]
        if (not isinstance(body, dict) or type(body.get("id")) is not int or body["id"] != ids[subject]
                or body.get("username") != ACTORS[subject]):
            differences.append("identity")
    if row["route"] in (READ, WRITE) and status == 200 and (
            not isinstance(body, dict) or type(body.get("user_id")) is not int
            or body["user_id"] != ids.get(row["role"])):
        differences.append("preference_owner")
    for field, value in row["expected"].items():
        if not isinstance(body, dict) or type(body.get(field)) is not type(value) or body[field] != value:
            differences.append("field." + field)
    if type(status) is int and status >= 400 and isinstance(body, dict):
        result["error_shape"] = next((name for name in ("error", "message") if name in body), "other")
        result["diff_preferences_only"] = body == {"error": "Expected diff preferences"}
    return result
