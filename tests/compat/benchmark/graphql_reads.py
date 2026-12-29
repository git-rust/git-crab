"""Extend the pinned T03 currentUser diagnostic with query-only reads on a fresh candidate."""
import argparse
from collections import Counter
from contextlib import chdir
import http.client
import os
from pathlib import Path
import subprocess
import tempfile

import coverage_audit
import graphql_plan as plan
import ledger
import projects_local as projects
import rest_client as client
import rest_local as lab

OPERATIONS = {
    "CurrentUserFrecentGroups": "frecentGroups",
    "CurrentUserFrecentProjects": "frecentProjects",
    "getApplicationInfo": "gitpodEnabled",
    "getKeepLatestArtifactApplicationSetting": "ciApplicationSettings",
    "getAccessTokenPermissions": "accessTokenPermissions",
    "getUser": "currentUser",
    "CanCreatePersonalSnippet": "currentUser",
    "getRunnerPlatforms": "runnerPlatforms",
    "getRunnerTags": "runners",
}
EXTRA = ("metadata", "designManagement", "queryComplexity", "restrictedVisibilityLevels",
         "spdxLicenses", "workItemTypeIconDefinitions")
MISSING = {"runnerPlatforms", "runners", *EXTRA[2:]}
ROLES = ("owner", "anonymous")
LIMIT = 1024 * 1024
DENIED = ("The resource that you are attempting to access does not exist "
          "or you don't have permission to perform this action")
# The same nine CE permissions and canonical ordering as tests/server/personal_access_tokens.rs.
CATALOG = {"download_code", "push_code", "read_branch", "read_group", "read_metadata",
           "read_project", "read_repository", "read_repository_tag", "read_user"}
PERMISSIONS = "f1c241c20d86991340dc3912e4484bdb5a1ab4e2715f693316e5534a2c3d62bf"


def documents(report):
    result = {}
    for name, field in OPERATIONS.items():
        row = report["operations"][name]
        query = row["projected"]
        ledger.require(row["selection"] == "server" and row["kind"] == "query" and row["source_validation"] == "valid"
                and row["roots"] == ["Query." + field] and row["variables"] == []
                and row["projected_sha256"] == ledger.digest(query.encode())
                and query.startswith("query " + name + " {") and "@client" not in query,
                "changed server operation")
        result[name] = dict(name=name, query=query, field=field)
    for field in EXTRA:
        key = "Query." + field
        generated = plan.probe(key, report["roots"][key]["ce"])
        ledger.require(not generated["variables"], "unexpected probe arguments")
        name, query = generated["name"], generated["query"]
        if field == "metadata":
            query = "query T03_Query_metadata { metadata { version revision enterprise plan } }"
        result[name] = dict(name=name, query=query, field=field)
    return result


def validate_documents(args, docs):
    # The validator takes one document per root. Two CE operations read currentUser.
    pending = list(docs.values())
    while pending:
        batch, deferred = {}, []
        for doc in pending:
            key = "Query." + doc["field"]
            if key in batch:
                deferred.append(doc)
            else:
                batch[key] = doc
        plan.validate_documents(args, batch)
        pending = deferred


def payload(doc):
    return ledger.encode(dict(operationName=doc["name"], query=doc["query"], variables={}))


def value_hash(field, value, owner):
    if field == "currentUser" and isinstance(value, dict):
        value = dict(value, id="owner" if value.get("id") == f"gid://gitlab/User/{owner}" else "other")
    if field == "accessTokenPermissions" and isinstance(value, list) and value:
        if all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in value):
            names = [row["name"] for row in value]
            if len(set(names)) == len(names) and CATALOG <= set(names) and "read_tag" not in names:
                selected = sorted((row for row in value if row["name"] in CATALOG), key=lambda row: row["name"])
                return ledger.digest(ledger.encode(selected).rstrip(b"\n"))
    return ledger.digest(ledger.encode(value))


def error_class(field, error):
    if not isinstance(error, dict):
        return dict(kind="other", path=None)
    message = error.get("message")
    unknown = f'Unknown field "{field}" on type "Query".'
    kind = "other"
    if message == DENIED:
        kind = "denied"
    elif isinstance(message, str) and (message == unknown or message.startswith(unknown + " Did you mean ")):
        kind = "unknown_field"
    path = error.get("path")
    if path is not None:
        path = [field if item == field else "*" for item in path] if isinstance(path, list) else ["*"]
    return dict(kind=kind, path=path)


def observe(field, status, media, body, owner):
    data, stamp, errors = "invalid", None, []
    if isinstance(body, dict) and set(body) <= {"data", "errors", "extensions"}:
        if "data" not in body:
            data = "absent"
        elif body["data"] is None:
            data = "null"
        elif isinstance(body["data"], dict) and body["data"].keys() == {field}:
            data = "present"
            stamp = value_hash(field, body["data"][field], owner)
        items = body.get("errors", [])
        errors = [error_class(field, item) for item in items] if isinstance(items, list) else [error_class(field, None)]
    return dict(http=status, json=media.partition(";")[0].strip().lower() == "application/json",
                data=data, value_sha256=stamp, errors=errors)


def expected(name, field, role):
    owner = role == "owner"
    if field == "accessTokenPermissions" and owner:
        return PERMISSIONS
    if field in ("frecentProjects", "frecentGroups", "accessTokenPermissions"):
        value = []
    elif field == "metadata":
        value = dict(version="19.6.2", revision=ledger.CE[:11], enterprise=False, plan="free") if owner else None
    elif field == "designManagement":
        value = dict(__typename="DesignManagement")
    elif field == "gitpodEnabled":
        value = False
    elif field == "ciApplicationSettings":
        value = dict(keepLatestArtifact=True)
    elif field == "currentUser":
        value = None
        if owner:
            value = (dict(id="owner", callouts=dict(nodes=[])) if name == "getUser" else
                     dict(id="owner", __typename="CurrentUser",
                          userPermissions=dict(__typename="UserPermissions", createSnippet=True)))
    else:
        return None
    return ledger.digest(ledger.encode(value))


def classify(name, field, role, seen):
    ledger.fields(seen, ("http", "json", "data", "value_sha256", "errors"))
    ledger.require(type(seen["http"]) is int and 100 <= seen["http"] <= 599 and type(seen["json"]) is bool
            and seen["data"] in ("absent", "null", "present", "invalid") and isinstance(seen["errors"], list),
            "invalid response record")
    if seen["data"] == "present":
        ledger.hexadecimal(seen["value_sha256"])
    else:
        ledger.require(seen["value_sha256"] is None, "unexpected response digest")
    for item in seen["errors"]:
        ledger.fields(item, ("kind", "path"))
        ledger.require(item["kind"] in ("denied", "unknown_field", "other") and (item["path"] is None or
                isinstance(item["path"], list) and set(item["path"]) <= {field, "*"}), "invalid error path")
    if seen["http"] != 200 or not seen["json"]:
        return "unexpected"
    if field in MISSING:
        ok = seen["data"] == "null" and seen["errors"] == [dict(kind="unknown_field", path=None)]
        return "missing_field" if ok else "unexpected"
    if field == "ciApplicationSettings" and role == "anonymous":
        ok = seen["data"] == "null" and seen["errors"] == [dict(kind="denied", path=[field])]
        return "denied" if ok else "unexpected"
    ok = seen["data"] == "present" and not seen["errors"] and seen["value_sha256"] == expected(name, field, role)
    return "observed" if ok else "unexpected"


def record(name, doc, role, seen):
    return dict(name=name, operation_id=name if name in OPERATIONS else None, root="Query." + doc["field"],
                role=role, phase="A", client="local.graphql", data_state="fresh_owner",
                document_sha256=ledger.digest(doc["query"].encode()), request_sha256=ledger.digest(payload(doc)),
                observation=seen)


def summarize(args, report, queue, docs, rows):
    selectors = [(name, role) for name in docs for role in ROLES]
    ledger.require(isinstance(rows, list) and len(rows) == len(selectors), "incomplete diagnostic")
    outcomes, differences = Counter(), []
    for (name, role), row in zip(selectors, rows, strict=True):
        doc, seen = docs[name], row["observation"]
        ledger.require(row == record(name, doc, role, seen), "wrong request or role")
        verdict = classify(name, doc["field"], role, seen)
        if verdict == "missing_field" and report["roots"][row["root"]]["status"] != "missing":
            verdict = "unexpected"
        outcomes[verdict] += 1
        if verdict in ("unexpected", "missing_field"):
            differences.append(dict(name=name, role=role, reason=verdict))
    roots = {"Query." + doc["field"] for doc in docs.values()} - {"Query.currentUser"}
    used = dict(graphql_roots=roots, graphql_operations=set(OPERATIONS))
    pending = {}
    for family, ids in used.items():
        names = queue["pending"][family]
        ledger.require(ids <= set(names), "overlapping or unknown requests")
        pending[family] = [name for name in names if name not in ids]
    failed = queue["counts"]["failed_requests"] + len(differences)
    counts = dict(new_operations=len(OPERATIONS), new_roots=len(roots), failed_requests=failed,
                  operations_without_requests=len(pending["graphql_operations"]),
                  roots_without_requests=len(pending["graphql_roots"]))
    return dict(version=1, mode="local_graphql_reads", ce_sha=ledger.CE, source_sha=args.source_sha,
                scope_receipt=queue["scope_receipt"], inventory_receipt=queue["inventory_receipt"],
                plan_sha256=queue["plan_sha256"], binary_sha256=args.binary_sha256,
                schema_sha256=report["local"]["schema_sha256"], driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                requests_executed=dict(ce=0, forge=queue["requests_executed"]["forge"] + len(rows)),
                rows=rows, outcomes=dict(outcomes), differences=differences, pending=pending, counts=counts,
                outcome="difference" if failed else "local_match", behavioral_passes=0,
                paired=False, blocked_legs=list(ledger.LEGS))


def post(origin, token, data, limit=LIMIT):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=15)
    try:
        conn.request("POST", "/api/graphql", data, headers)
        reply = conn.getresponse()
        ledger.require(not 300 <= reply.status < 400, "redirect on private fixture")
        raw = reply.read(limit + 1)
        ledger.require(len(raw) <= limit, "oversized response")
        try:
            body = ledger.decode(raw)
        except ValueError:
            body = None
        return reply.status, reply.getheader("Content-Type", ""), body
    finally:
        conn.close()


def collect(origin, token, docs, report):
    identity = lab.api(origin, token, "/user")
    owner = identity["id"]
    ledger.require(type(owner) is int and owner > 0 and identity["username"] == "tester"
            and identity.get("is_admin", False) is False, "wrong local actor")
    query = Path(__file__).resolve().parents[1] / "graphql_introspection.graphql"
    raw = ledger.read_file(query.parent, query.name)
    ledger.require(ledger.digest(raw) == "d1c4c95573a909b5f3947c3cc07fc9059640375e383a8fd4591b34e0f9e3c40d",
            "changed introspection")
    status, _, schema = post(origin, token, ledger.encode(dict(query=raw.decode(), variables={})), 16 * LIMIT)
    ledger.require(status == 200 and ledger.digest(ledger.encode(schema)) == report["local"]["schema_sha256"],
            "different candidate schema")
    rows = []
    for name, doc in docs.items():
        for role in ROLES:
            reply = post(origin, token if role == "owner" else "", payload(doc))
            seen = observe(doc["field"], *reply, owner)
            rows.append(record(name, doc, role, seen))
    return rows


def capture(binary, expected_binary, docs, report):
    ledger.require(not any(os.environ.get(key) for key in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
            "use an isolated process")
    binary = binary.resolve(strict=True)
    ledger.require(projects.binary_digest(binary) == expected_binary, "wrong binary")
    env = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if key in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    with tempfile.TemporaryDirectory(prefix="t03-") as work, chdir(work):
        root = Path(work)
        env.update(HOME=work, TMPDIR=work, LC_ALL="C", TZ="UTC", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with lab.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            token = lab.smoke.run(binary, "create-user", "tester", env=env).stdout.decode().strip()
            ledger.require(token and token.isprintable(), "invalid local token")
            with lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                ledger.require(projects.binary_digest(f"/proc/{child.pid}/exe") == expected_binary, "unexpected process")
                return collect(lab.Local(base, child), token, docs, report)


def run(args):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    live = args.mode == "capture"
    ledger.require(not args.out.is_symlink() and (not live or not args.out.exists()) and not any(
        args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source)),
        "use a fresh private output")
    ledger.require((args.binary is not None) == live and (args.receipt is None) == live, "inconsistent run mode")
    report, queue = plan.rebuild(args)
    ledger.require(report["local"] is not None and report["local"]["binary_sha256"] == args.binary_sha256
            and queue["requests_executed"] == dict(ce=0, forge=2), "need the pinned local currentUser baseline")
    docs = documents(report)
    validate_documents(args, docs)
    if live:
        rows = capture(args.binary, args.binary_sha256, docs, report)
    else:
        rows = coverage_audit.pinned(args.out.parent, args.out.name, args.receipt)["rows"]
    result = summarize(args, report, queue, docs, rows)
    raw = ledger.encode(result)
    if live:
        with args.out.open("xb") as target:
            target.write(raw)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == raw, "replay differs")
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("capture", "replay"))
    cli.set_defaults(pair=None)
    for name in ("scope", "ce-source", "graphql-module", "inventory", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "inventory-receipt", "binary-sha256", "source-sha"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--binary", type=Path)
    cli.add_argument("--receipt")
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.SubprocessError, http.client.HTTPException):
        cli.error("blocked T03 reads, check the reports, source, build and private fixture")
    print(ledger.encode(dict(result["counts"], outcomes=result["outcomes"],
                             receipt=ledger.digest(ledger.encode(result)))).decode().strip())
    return int(result["outcome"] == "difference")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
