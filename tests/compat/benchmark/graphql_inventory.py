"""Reconcile F01 GraphQL IDs, CE source definitions and optional #42 evidence."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import ce_sources as ce
import ledger

FIXTURES = ledger.ROOT / "tests/fixtures/ce-19.6.2"
CONTROL = ledger.decode((FIXTURES / "ce-graphql-19.6.2.json").read_bytes())
CE_SOURCE = "1f17039d94992b390ad34a53d6b5a4e331fae8a0d25d9cc68edd812cb7fc84d9"
REGRESSION = {
    "Query.project": [728],
    "Query.namespace": [729],
    "Query.group": [730],
    "Query.wikiPage": [769],
    "Query.issues": [772],
    "Query.issue": [792],
    "Mutation.tagCreate": [825],
    "Mutation.tagDelete": [825],
}
USER_FIELDS = {"id", "avatarUrl", "name", "username", "webUrl", "webPath"}


def identities():
    source = ledger.decode((FIXTURES / "ce-19.6.2-contract-ids.json").read_bytes())
    result = {}
    for family, size in (("graphql_operations", 991), ("graphql_roots", 953)):
        values = source[family]
        ledger.require(len(values) == len(set(values)) == size, "fixture size drift")
        result[family] = set(values)
    return result


def require_ids(names, family):
    ledger.require(
        len(names) == len(set(names)) and set(names) == identities()[family],
        "incomplete GraphQL inventory",
    )


def reference(raw):
    ledger.require(ledger.digest(raw) == CE_SOURCE, "unexpected source introspection")
    return ledger.decode(raw)


def check_root(key, line):
    ledger.require(
        line == '              "name": "' + key.split(".", 1)[1] + '",', "wrong schema source line"
    )


def read_plan(directory, repo):
    scope = ledger.decode(ledger.read_file(directory, "scope.lock.json"))
    ledger.require(
        scope["ce_sha"] == ce.PIN
        and scope["ce_version"] == ce.VERSION
        and type(scope["format_version"]) is int
        and scope["format_version"] == 1
        and scope["approved"] is (not scope["blockers"]),
        "wrong CE scope",
    )
    ledger.hexadecimal(scope["gitcrab_sha"], 40)
    entries = ce.tree(repo)
    selected = {
        k: v
        for k, v in entries.items()
        if k == ce.SCHEMA
        or (
            k.endswith(".graphql")
            and k.startswith(("app/assets/javascripts/", "app/graphql/queries/"))
        )
    }
    files = dict(ce.blobs(repo, selected))
    raw = files.pop(ce.SCHEMA)
    schema = reference(raw)
    lines = raw.decode().splitlines()
    parents = {}
    parent = None
    for number, line in enumerate(lines, 1):
        if line.startswith('          "name": "'):
            parent = line.split('"')[3]
        if parent in ("Mutation", "Query", "Subscription") and line.startswith(
            '              "name": "'
        ):
            parents[number] = parent
    families = {family: {} for family in identities()}
    counts = Counter()
    checksum = hashlib.sha256()
    with (directory / "inventory.jsonl").open("rb") as stream:
        for raw in stream:
            checksum.update(raw)
            row = ledger.decode(raw)
            family = row["kind"]
            counts[family] += 1
            if family not in families:
                continue
            key = row["id"]
            path, location = row["ce_source"].rsplit("#L", 1)
            line = int(location)
            ledger.require(
                key not in families[family]
                and row["disposition"] == "required"
                and row["exclusion"] is None
                and line > 0
                and path in selected
                and row["ce_blob"] == selected[path],
                "unexpected source binding",
            )
            item = dict(
                source=path,
                line=line,
                blob=row["ce_blob"],
                domain=row["domain"],
                scenario_ids=row["scenario_ids"],
                required_legs=row["required_legs"],
            )
            if family == "graphql_roots":
                ledger.require(
                    path == ce.SCHEMA and parents.get(line) == key.split(".")[0],
                    "wrong root binding",
                )
                check_root(key, lines[line - 1])
                item["regressions"] = REGRESSION.get(key, [])
            else:
                item["document_mentions_client"] = row["document_mentions_client"]
            families[family][key] = item
    ledger.require(
        checksum.hexdigest() == scope["plan_sha256"] and dict(counts) == scope["counts"],
        "F01 drift",
    )
    for family, values in families.items():
        require_ids(values, family)
    return (
        scope,
        families["graphql_roots"],
        dict(
            upstream=str(repo.resolve()),
            schema=schema,
            files={path: data.decode() for path, data in files.items()},
            operations=families["graphql_operations"],
        ),
    )


def check_origin(report, candidate, run, binary):
    ledger.hexadecimal(binary)
    ledger.require(
        report["candidate"] == candidate
        and report["upstream"] == ce.PIN
        and report["run"] == run
        and report["binary_sha256"] == binary
        and report["page_queries"] == len(CONTROL["browser"]["observed_operations"]),
        "unrelated or partial #42 evidence",
    )


def observe(status, response, role, owner):
    ledger.require(role in ("owner", "anonymous"), "invalid role")
    data = response.get("data")
    found = isinstance(data, dict) and set(data) == {"currentUser"}
    value = data["currentUser"] if found else None
    errors = response.get("errors", [])
    ledger.require(isinstance(errors, list), "invalid errors")
    paths = []
    for error in errors:
        path = error.get("path") if isinstance(error, dict) else None
        paths.append(
            [key if key in USER_FIELDS | {"currentUser"} else "*" for key in path]
            if isinstance(path, list)
            else None
        )
    if role == "owner":
        valid = (
            isinstance(value, dict)
            and set(value) == USER_FIELDS
            and value["username"] == owner
            and isinstance(value["id"], str)
            and re.fullmatch(r"gid://gitlab/User/[1-9][0-9]*", value["id"])
            and all(v is None or isinstance(v, str) for v in value.values())
        )
    else:
        valid = value is None
    shape = (
        {
            k: ("null" if v is None else type(v).__name__)
            for k, v in value.items()
            if k in USER_FIELDS
        }
        if isinstance(value, dict)
        else None
    )
    ok = status == 200 and found and valid and not errors
    return dict(
        status="observed" if ok else "unexpected",
        http=status,
        role=role,
        present=found,
        shape=shape,
        error_paths=paths,
    )


def local_probe(repo, module):
    import_path = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(import_path))
    from run import disposable_server, smoke

    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / "docs.json"
        subprocess.run(
            [
                "node",
                import_path / "graphql_catalog.cjs",
                "--browser-operations",
                "--paired",
                "--graphql-module",
                module,
                "--upstream",
                repo,
                "--output",
                bundle,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=120,
            env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
        )
        docs = ledger.decode(bundle.read_bytes())
        ledger.require(
            len(docs) == len(CONTROL["browser"]["observed_operations"]) + 1, "two-document fallback"
        )
        operation = next(doc for doc in docs if doc["name"] == "currentUser")
        ledger.require(
            operation["variables"] == {} and "@client" not in operation["query"], "unexpected probe"
        )
    with Path(smoke.BINARY).open("rb") as stream:
        binary = hashlib.file_digest(stream, "sha256").hexdigest()
    with disposable_server(None, prefix="graphql-") as (_, _, base, owner, token):
        ledger.require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base), "nonlocal fixture")

        def post(query, role):
            auth = "Bearer " + token if role == "owner" else None
            status, raw = smoke.api(
                base, "/api/graphql", auth, "POST", {"query": query, "variables": {}}
            )
            return status, ledger.decode(raw)

        status, schema = post((import_path / "graphql_introspection.graphql").read_text(), "owner")
        ledger.require(
            status == 200 and not schema.get("errors") and schema["data"]["__schema"]["types"],
            "candidate introspection failed",
        )
        results = [
            observe(*post(operation["query"], role), role, owner) for role in ("owner", "anonymous")
        ]
        return schema, dict(
            binary_sha256=binary,
            schema_sha256=ledger.digest(ledger.encode(schema)),
            name=operation["name"],
            query_sha256=ledger.digest(operation["query"].encode()),
            phase="A",
            client="local.graphql",
            data_state="fresh_owner",
            results=results,
        )


def compile_report(args):
    scope, roots, payload = read_plan(args.scope, args.ce_source)
    if args.pair:
        ce_path, forge_path, run, binary = args.pair
        pair = dict(
            ce=ledger.decode(Path(ce_path).read_bytes()),
            forge=ledger.decode(Path(forge_path).read_bytes()),
            candidate=scope["gitcrab_sha"],
            run=run,
        )
        for side in ("ce", "forge"):
            check_origin(pair[side], pair["candidate"], run, binary)
        payload["pair"] = pair
    probe = None
    if args.local:
        payload["target"], probe = local_probe(args.ce_source, args.graphql_module)
    process = subprocess.run(
        ["node", Path(__file__).with_name("graphql_documents.cjs"), args.graphql_module],
        input=ledger.encode(payload),
        stdout=subprocess.PIPE,
        timeout=240,
        check=True,
        env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
    )
    result = ledger.decode(process.stdout)
    require_ids(result["operations"], "graphql_operations")
    require_ids([key for key, row in result["roots"].items() if row["ce"]], "graphql_roots")
    for key, entry in roots.items():
        result["roots"][key].update(entry)
    ledger.require(
        sum(entry["document_mentions_client"] for entry in result["operations"].values()) == 115,
        "source @client count changed",
    )
    if probe:
        ledger.require(
            probe["query_sha256"] == result["operations"]["currentUser"]["projected_sha256"],
            "probe document drift",
        )
    result.update(
        version=1,
        ce_sha=ce.PIN,
        scope_gitcrab_sha=scope["gitcrab_sha"],
        scope_sha256=ledger.digest(ledger.encode(scope)),
        requests_executed=(
            result["browser"]["requests_executed"]
            if result["browser"]
            else {"ce": 0, "forge": len(probe["results"]) if probe else 0}
        ),
        uncovered_roots=sorted(key for key in roots if not result["roots"][key]["selected_by"]),
        plan_sha256=scope["plan_sha256"],
        scope_approved=scope["approved"],
        source_schema_sha256=CE_SOURCE,
        archived_control_sha256=CONTROL["ce_schema_sha256"],
        local=probe,
        behavioral_passes=0,
    )
    return result


def failed(report):
    if report["browser"] is not None:
        return report["browser"]["differences"] != 0
    if report["local"] is not None:
        rows = report["local"]["results"]
        return len(rows) != 2 or any(row["status"] != "observed" for row in rows)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--graphql-module", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--local",
        action="store_true",
        help="start a disposable loopback candidate and local PostgreSQL",
    )
    mode.add_argument(
        "--pair", nargs=4, metavar=("CE_JSON", "FORGE_JSON", "RUN_ID", "BINARY_SHA256")
    )
    args = parser.parse_args()
    ledger.require(
        not args.out.exists() and not args.out.resolve().is_relative_to(ledger.ROOT),
        "choose new external output",
    )
    report = compile_report(args)
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(
        json.dumps(
            {
                k: report[k]
                for k in ("selection", "source_validation", "candidate_validation", "root_status")
            }
        )
    )
    return int(failed(report))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
