"""T02 project-level package and container registry rule management."""

from urllib.parse import quote

import ledger
import rest
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-protection"
PATH = GROUP + "/sample"
MODE = "single_engine_registry_rules"
FIXTURE = "private-registry-rules"
STATE = "partial-update-and-deletion"
BASE = {
    "package": "packages/protection/rules",
    "tag": "registry/protection/tag/rules",
    "repository": "registry/protection/repository/rules",
}
NAMES = {
    "package": "package_name_pattern",
    "tag": "tag_name_pattern",
    "repository": "repository_path_pattern",
}
PUSH = "minimum_access_level_for_push"
DELETE = "minimum_access_level_for_delete"
LEVELS = ("maintainer", "owner", "admin")
MISSING = 2147483647
PINS = {
    "spec/support/shared_examples/requests/api/protection_rules_shared_examples.rb": "bcf56a5d9ebb0bcbc8a4d1f4e98b124ef572a624122b268d798115c03866406d",
    "config/feature_flags/gitlab_com_derisk/packages_protected_packages_delete.yml": "ae649a7c46228c03bd42a2a52a3f0de038646cb7b1ceb5092260d4fcddcda4a8",
    "lib/api/project_packages_protection_rules.rb": "dc29c06e3c864346c638fb2cb070f5d7f2faeda2f6b69958903e74cb2ac65619",
    "spec/requests/api/project_packages_protection_rules_spec.rb": "64e983fb29aab7c7657a94366d552da5cc33ba95e5a3ae710da134650279a87d",
    "lib/api/entities/projects/packages/protection/rule.rb": "f58f5e9de7d91fe4360290e5d54c9970aeea906a65652879b0f5be753eb729fb",
    "app/models/packages/protection/rule.rb": "aae3935b1d72d77a78681b5082f31a610b25d77aa6cf251af57a6fe1ad36f8df",
    "lib/api/project_container_registry_protection_rules.rb": "8618896ed2a9ee981b3d3ea14c2348caec848a5055372fde053033fd21afc48d",
    "spec/requests/api/project_container_registry_protection_rules_spec.rb": "9b83091fb130082be1b7452810de10055e16afc828e53963b35ec0927c392102",
    "lib/api/entities/projects/container_registry/protection/rule.rb": "1ea740047531bcd7f464b752bb75163e47e29c98c3035120700acab7e009ddbd",
    "app/models/container_registry/protection/rule.rb": "ed78b5f3a58523489d04e6c9f9d26698bca8e9d84c5e017af6abc84b07998582",
    "lib/api/project_container_registry_protection_tag_rules.rb": "d80721d243042f3a2d96e71fdfd6b796766b7304015cbd17efa2f0930d8c874b",
    "spec/requests/api/project_container_registry_protection_tag_rules_spec.rb": "e89133f4471446fc34c3ec63988deb48a11f0a6f948d936db6992796371ca824",
    "lib/api/entities/projects/container_registry/protection/tag_rule.rb": "df6ff6d05202a63ee209238b093a5855c77778e809bf36bd90ac4b5485ab0637",
    "app/models/container_registry/protection/tag_rule.rb": "28f5966685baaae09a6e08348cfb8765dafad6c01dec9efe62f979bff65bff40",
}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "different CE protection contract"
        )


def route(kind, verb):
    result = f"{verb} /projects/:id/{BASE[kind]}"
    if verb in ("PATCH", "DELETE"):
        result += "/:package_protection_rule_id" if kind == "package" else "/:protection_rule_id"
    return result


ROUTES = {
    route(k, v): f"protection.{k}.{v.lower()}" for k in BASE for v in ("GET", "POST", "PATCH", "DELETE")
}
DOMAINS = dict.fromkeys(ROUTES, "W08")


def rule(kind, slot, *, updated=False):
    pattern = {"package": "@t02-protection/", "tag": "", "repository": PATH + "/"}[kind] + slot + "-*"
    data = {NAMES[kind]: pattern, PUSH: "owner" if updated else "maintainer", DELETE: "owner"}
    if kind == "package":
        data["package_type"] = "npm"
    return data


def req(kind, verb, step, expected=200, **fields):
    return dict(id=route(kind, verb), kind=kind, step=step, role="owner", expected=expected, **fields)


def denied(r):
    for role, code in (("anonymous", 401), ("reporter", 403), ("outsider", 404)):
        yield dict(r, role=role, expected=code)


def writes(kind):
    yield req(kind, "GET", "empty", rows={})
    first = rule(kind, "release")
    create = req(kind, "POST", "create", 201, slot="release", payload=first)
    yield from denied(dict(create, step="denied"))
    yield req(kind, "POST", "invalid-role", 400, payload={**first, PUSH: "invalid"}, field=PUSH)
    yield req(
        kind,
        "POST",
        "missing-pattern",
        400,
        payload={k: v for k, v in first.items() if k != NAMES[kind]},
        field=NAMES[kind],
    )
    yield create
    yield dict(create, step="conflict", expected=422, encoded=True)
    yield req(kind, "GET", "created", rows={"release": first}, encoded=True)
    for verb in ("PATCH", "DELETE"):
        changes = dict(payload={PUSH: "owner"}) if verb == "PATCH" else {}
        missing = req(kind, verb, "missing", 404, number=MISSING, **changes)
        yield missing
        yield dict(
            missing,
            step="malformed",
            number="invalid",
            expected=400,
            field="package_protection_rule_id" if kind == "package" else "protection_rule_id",
        )
        # No successful repository rule creation is required to exercise these missing-ID probes.
        if kind == "repository":
            yield from denied(missing)
    if kind == "repository":
        return
    other = rule(kind, "candidate")
    yield req(kind, "POST", "second", 201, slot="candidate", payload=other, encoded=True)
    yield req(kind, "GET", "both", rows={"release": first, "candidate": other})
    edit = req(
        kind,
        "PATCH",
        "change",
        slot="release",
        payload={PUSH: "owner"},
        encoded=True,
        row=rule(kind, "release", updated=True),
    )
    yield from denied(dict(edit, step="denied"))
    yield edit
    yield dict(edit, step="retry")
    remove = req(kind, "DELETE", "remove", 204, slot="candidate", encoded=True)
    yield from denied(dict(remove, step="denied"))
    yield remove
    yield dict(remove, step="retry", expected=404)


def requests(reloaded):
    if not reloaded:
        for kind in BASE:
            yield from writes(kind)
    for kind in BASE:
        rows = {"release": rule(kind, "release", updated=kind != "repository")}
        listing = req(kind, "GET", "persisted", rows=rows, encoded=True)
        yield listing
        yield dict(listing, step="numeric", encoded=False)
        yield from denied(listing)


def digest():
    return ledger.digest(ledger.encode([PINS, list(requests(False)), list(requests(True))]))


def target(r, ids, handles):
    method, _ = r["id"].split()
    parent = quote(PATH, safe="") if r.get("encoded") else ids["project"]
    path = f"/api/v4/projects/{parent}/" + BASE[r["kind"]]
    if method in ("PATCH", "DELETE"):
        number = r["number"] if "number" in r else handles.get((r["kind"], r["slot"]))
        ledger.require(number == "invalid" or type(number) is int and number > 0, "no verified rule id")
        path += f"/{number}"
    return method, path


def record(r, data, pid, handles):
    kind = r["kind"]
    if not (
        isinstance(data, dict)
        and type(data.get("id")) is int
        and 0 < data["id"] < MISSING
        and data.get(NAMES[kind]) == r["payload"][NAMES[kind]]
        and ("project_id" not in data or (type(data["project_id"]) is int and data["project_id"] == pid))
    ):
        return False
    if any(k == kind and n == data["id"] for (k, _), n in handles.items()):
        return False
    handles[(kind, r["slot"])] = data["id"]
    return True


def entity(kind, row, expected, number, pid):
    if not isinstance(row, dict):
        return False, False
    wanted = dict(expected, id=number, project_id=pid)
    if kind == "package":
        # CE ships with packages_protected_packages_delete disabled.
        wanted[DELETE] = None
    shape = (
        row.keys() == wanted.keys()
        and type(row["id"]) is int
        and row["id"] > 0
        and type(row["project_id"]) is int
        and row["project_id"] > 0
        and isinstance(row[NAMES[kind]], str)
        and row[PUSH] in LEVELS
        and (row[DELETE] is None if kind == "package" else row[DELETE] in LEVELS)
        and (kind != "package" or isinstance(row["package_type"], str))
    )
    return number is not None and ledger.encode(row) == ledger.encode(wanted), shape


def valid(r, raw, pid, handles, *, save=False):
    code = r["expected"]
    if code == 204:
        return raw == b"", None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if code in (200, 201) else None
    if code >= 400:
        if code == 400:
            return (
                isinstance(data, dict)
                and data.keys() == {"error"}
                and isinstance(data["error"], str)
                and r["field"] in data["error"].split()
            ), None
        if code == 422:
            message = data.get("message") if isinstance(data, dict) else None
            return (
                isinstance(message, dict)
                and data.keys() == {"message"}
                and message.keys() == {"error"}
                and isinstance(message["error"], str)
                and bool(message["error"].strip())
            ), None
        return (
            isinstance(data, dict)
            and data.keys() == {"message"}
            and isinstance(data["message"], str)
            and data["message"].startswith(str(code) + " ")
        ), None
    kind = r["kind"]
    if code == 201 and save and not record(r, data, pid, handles):
        return False, False
    if "rows" not in r:
        expected = r["row"] if "row" in r else r["payload"]
        return entity(kind, data, expected, handles.get((kind, r["slot"])), pid)
    if not isinstance(data, list) or len(data) != len(r["rows"]):
        return False, False
    lookup = {handles.get((kind, key)): val for key, val in r["rows"].items()}
    if None in lookup or len(lookup) != len(data):
        return False, False
    ok = shape = True
    for row in data:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] not in lookup:
            return False, False
        same, typed = entity(kind, row, lookup.pop(row["id"]), row["id"], pid)
        ok = ok and same
        shape = shape and typed
    return ok, shape


def project(r, status, media, headers, body, schema_ok):
    row = resource_projection(r, status, media, headers, body)
    checked = status == r["expected"] and status in (200, 201)
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "invalid rule schema verdict")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for r in requests(bool(handles)):
        verb, path = target(r, ids, handles)
        status, headers, raw = exchange(origin, credentials[r["role"]], verb, path, r.get("payload"))
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(r, raw, ids["project"], handles, save=status == r["expected"])
        fields = sorted(set(headers) - {"content-type"})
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
    return rows, snapshots[-len(list(requests(True))) :]
