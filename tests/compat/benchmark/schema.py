#!/usr/bin/env python3
"""Compare pinned FOSS DDL with a native SQLx bootstrap in a private PostgreSQL cluster."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from urllib.parse import quote

from snapshot import cluster, digest, require, sql

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
STRUCTURE = "3d3c22e67ba3c734aa181f7de0c762aff8cae0ee8279f3fd268dcbd619ae0aa8"
KEY = ("kind", "schema", "relation", "object")
# Candidates for data-level checks. These are not assertions of semantic equivalence.
MAPPING = (
    ("projects.id", "projects.id", "project lookup", "internal key type"),
    ("projects.id", "projects.api_id", "project lookup", "external id translation"),
    ("projects.path", "projects.name", "project routing", "namespace and slug reconstruction"),
    ("namespaces.path", "namespaces.path", "group routing", "ancestor scope"),
    ("users.id", "accounts.api_id", "author attribution", "user id translation"),
    ("issues.project_id", "issues.project_id", "issue lookup", "parent key type"),
    ("issues.author_id", "issues.author", "issue creation", "user id to username"),
    ("issues.iid", "issues.iid", "issue lookup", "project-local numbering"),
    ("resource_milestone_events.action", "resource_events.action", "milestone history", "enum encoding"),
)
PROBES = {
    "shared.project_id": "SELECT id FROM public.projects",
    "shared.issue_iid": "SELECT id,iid,title FROM public.issues",
    "B.projects.uuid": "SELECT id FROM public.projects WHERE id=$1::uuid",
    "B.projects.api_id": "SELECT api_id FROM public.projects",
    "B.issues.author": "SELECT author FROM public.issues",
    "B.resource_events": "SELECT author,action,milestone_state FROM public.resource_events",
    "C.projects.bigint": "SELECT id FROM public.projects WHERE id=$1::bigint",
    "C.projects.path": "SELECT path FROM public.projects",
    "C.issues.author_id": "SELECT author_id FROM public.issues",
    "C.resource_milestone_events": "SELECT user_id,action,state FROM public.resource_milestone_events",
}


def git(repo, *args, data=b""):
    env = dict(PATH=os.environ["PATH"], LC_ALL="C", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(["git", "--no-lazy-fetch", "--no-replace-objects", "-C", repo, *args],
                            env=env, input=data, capture_output=True, timeout=90)
    require(result.returncode == 0, "missing local Git objects")
    return result.stdout


def blobs(repo, revision, paths):
    entries = git(repo, "ls-tree", "-r", revision, "--", *paths).decode().splitlines()
    files = []
    for row in entries:
        mode, kind, oid, path = row.split(maxsplit=3)
        if path.endswith("/.gitkeep"):
            continue
        require(mode == "100644" and kind == "blob", "unexpected migration entry")
        files.append((oid, path))
    require(files, "no migration sources")
    result = git(repo, "cat-file", "--batch", data=b"".join(k.encode()+b"\n" for k, _ in files))
    offset = 0
    for oid, path in files:
        end = result.index(b"\n", offset)
        header = result[offset:end].decode().split()
        require(header[:2] == [oid, "blob"], "missing migration blob")
        offset = end + 1 + int(header[2])
        yield path, result[end+1:offset]
        offset += 1
    require(offset == len(result), "unexpected batch data")


def sources(ce_repo, candidate):
    require(re.fullmatch("[0-9a-f]{40}", candidate), "expected full candidate revision")
    structure = git(ce_repo, "cat-file", "blob", CE+":db/structure.sql")
    require(digest(structure) == STRUCTURE and git(ce_repo, "cat-file", "blob", CE+":VERSION").strip()
            == b"19.6.2", "unexpected CE release or structure")
    rails = defaultdict(dict)
    for path, content in blobs(ce_repo, CE, ["db/migrate", "db/post_migrate", "db/schema_migrations"]):
        version = Path(path).name.split("_")[0]
        require(re.fullmatch("[0-9]{14}", version), "unknown migration file")
        row = rails[version]
        if path.startswith("db/schema_migrations/"):
            require("marker" not in row and re.fullmatch(rb"[0-9a-f]{64}", content.strip()), "invalid Rails marker")
            # GitLab::Database::SchemaMigrations::Migrations hashes the version, not the Ruby source.
            row["marker"] = content.strip().decode()
            require(row["marker"] == digest(version.encode()), "Rails marker drift")
        else:
            require("source" not in row, "duplicate Rails migration version")
            row.update(source=path, sha256=digest(content))
    require(rails and all(row.keys() == {"source", "marker", "sha256"} for row in rails.values()),
            "incomplete Rails source inventory")
    return structure, dict(rails), native_sources(candidate)


def native_sources(candidate):
    require(re.fullmatch("[0-9a-f]{40}", candidate), "expected full candidate revision")
    expected = {}
    for path, content in blobs(ROOT, candidate, ["migrations"]):
        version = int(Path(path).name.split("_")[0])
        require(path.endswith(".sql") and version not in expected, "unknown or duplicate SQLx version")
        expected[version] = dict(source=path, sha384=hashlib.sha384(content).hexdigest())
    return expected


def run_sql(env, statement, *, allow_failure=False):
    result = subprocess.run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate"],
                            input=statement, env=env, cwd=env["HOME"], capture_output=True, timeout=180)
    if result.returncode:
        code = re.search(rb"ERROR:\s+([0-9A-Z]{5})\b", result.stderr)
        require(code and allow_failure, "catalog query failed")
        return code[1].decode()
    return "prepared" if allow_failure else result.stdout


def inventory(env):
    raw = run_sql(env, (HERE / "schema_inventory.sql").read_bytes())
    indexed = {}
    for line in raw.splitlines():
        *path, facts = json.loads(line)
        key = tuple(path)
        require(len(key) == len(KEY) and key not in indexed and isinstance(facts, dict), "bad catalog identity")
        indexed[key] = facts
    require(("database", "", "", "") in indexed, "missing database facts")
    return indexed


def compare(ce, rust):
    totals = defaultdict(Counter)
    changes = []
    for key in sorted(ce.keys() | rust.keys()):
        left, right = ce.get(key), rust.get(key)
        if left is None or right is None:
            result = "ce_only" if right is None else "rust_only"
            fields = []
        else:
            fields = sorted(k for k in left.keys() | right.keys()
                            if k not in left or k not in right or type(left[k]) != type(right[k]) or left[k] != right[k])
            result = "changed" if fields else "same_projection"
        totals[key[0]][result] += 1
        if result != "same_projection":
            changes.append(dict(zip(KEY, key, strict=True)) | dict(status=result, fields=fields))
    return dict(totals=dict(totals), changes=changes)


def map_fields(ce, rust):
    def column(rows, name):
        return rows.get(("column", "public", *name.split(".")), {}).get("type")

    return [dict(ce=left, rust=right, ce_type=column(ce, left), rust_type=column(rust, right),
                 scenario=scenario, review=impact, state="unverified")
            for left, right, scenario, impact in MAPPING]


def check_history(expected, applied):
    actual = {}
    for version, success, checksum in applied:
        require(type(version) is int and version not in actual, "ambiguous SQLx history")
        actual[version] = (success, checksum)
    failures = []
    for version in sorted(expected.keys() | actual.keys()):
        if version not in actual or version not in expected:
            kind = "missing" if version not in actual else "unknown"
        elif actual[version][0] is not True:
            kind = "failed"
        elif actual[version][1] != expected[version]["sha384"]:
            kind = "checksum"
        else:
            continue
        failures.append(dict(version=version, problem=kind, scenario="SQLx bootstrap"))
    return failures


def probe(env):
    return {name: run_sql(env, f"BEGIN READ ONLY; PREPARE shape AS {query}; ROLLBACK;".encode(),
                           allow_failure=True) for name, query in PROBES.items()}


def sqlx_history(env):
    return json.loads(sql(env, """SELECT coalesce(json_agg(json_build_array(version,success,encode(checksum,'hex'))
                              ORDER BY version),'[]'::json) FROM public._sqlx_migrations"""))


def bootstrap(env, structure, binary):
    sql(env, "CREATE DATABASE ce_catalog TEMPLATE template0")
    sql(env, "CREATE DATABASE rust_catalog TEMPLATE template0")
    ce = dict(env, PGDATABASE="ce_catalog")
    rust = dict(env, PGDATABASE="rust_catalog")
    try:
        run_sql(ce, b"SET check_function_bodies=off; SET client_min_messages=warning;\n"+structure)
        dsn = "postgresql://lab_admin@localhost/rust_catalog?host="+quote(env["PGHOST"], safe="")+"&sslmode=disable"
        result = subprocess.run([binary, "create-user", "schematester"], env=dict(rust, DATABASE_URL=dsn),
                                cwd=env["HOME"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=180)
        require(result.returncode == 0, "clean SQLx bootstrap failed")
    finally:
        # Flush the local DDL before read-only inspection. Thousands of relation files
        # can exceed the tiny snapshot fixture's shutdown grace, even on a failed load.
        run_sql(env, b"CHECKPOINT;")
    for item in (ce, rust):
        sql(env, f"ALTER DATABASE {item['PGDATABASE']} SET default_transaction_read_only TO on")
        require(sql(item, "SHOW transaction_read_only").strip() == b"on", "catalog is writable")
    return ce, rust


def scope(env, field):
    """Check project-scoped IDs without calling nextval or treating empty data as tested."""
    require(field in ("id", "api_id"), "unknown project key")
    facts = json.loads(sql(env, f"""
        WITH scopes AS (SELECT project_id,iid,count(*) AS n FROM public.issues
                        WHERE iid IS NOT NULL GROUP BY project_id,iid)
        SELECT json_build_object(
            'projects',(SELECT count(*) FROM public.projects),
            'issues',(SELECT count(*) FROM public.issues),
            'orphans',(SELECT count(*) FROM public.issues i LEFT JOIN public.projects p ON p.id=i.project_id
                       WHERE i.project_id IS NOT NULL AND p.id IS NULL),
            'duplicate_iids',(SELECT count(*) FROM scopes WHERE n>1),
            'iids_in_multiple_projects',(SELECT count(*) FROM
                (SELECT iid FROM scopes GROUP BY iid HAVING count(DISTINCT project_id)>1) x),
            'sequence',pg_get_serial_sequence('public.projects','{field}'),
            'maximum',(SELECT max({field}) FROM public.projects))"""))
    sequence = facts["sequence"]
    facts["next"] = None
    if sequence:
        require(re.fullmatch(r"public[.][a-z0-9_]+", sequence), "unexpected project sequence")
        # No concurrent writers. Do not extrapolate a cached sequence or a non-unit increment.
        facts["next"] = json.loads(sql(env, f"""SELECT COALESCE(to_json(
            CASE WHEN s.seqincrement=1 AND s.seqcache=1 AND NOT s.seqcycle AND x.last_value<s.seqmax
              THEN x.last_value+x.is_called::int END)::text,'null')
            FROM {sequence} x CROSS JOIN pg_sequence s WHERE s.seqrelid='{sequence}'::regclass"""))
    facts["risks"] = []
    if facts["duplicate_iids"]:
        facts["risks"].append("issues.project_id+iid duplicate in project")
    if facts["orphans"]:
        facts["risks"].append("issues.project_id missing parent")
    if facts["next"] is not None and facts["maximum"] is not None and facts["next"] <= facts["maximum"]:
        facts["risks"].append(f"projects.{field} sequence behind allocation")
    return facts


def experiment(ce_repo, candidate, binary, binary_sha256):
    with binary.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == binary_sha256, "candidate binary mismatch")
    structure, rails, expected = sources(ce_repo, candidate)
    implementation = [HERE / name for name in ("schema.py", "schema_inventory.sql", "snapshot.py")]
    metadata = dict(ce=CE, version="19.6.2", structure_sha256=STRUCTURE, candidate=candidate,
                    driver=git(ROOT, "rev-parse", "HEAD").decode().strip(), binary_sha256=binary_sha256,
                    driver_clean=not git(ROOT, "status", "--porcelain", "--", *implementation),
                    driver_files={p.name: digest(p.read_bytes()) for p in implementation},
                    migrations_tree=git(ROOT, "rev-parse", candidate+":migrations").decode().strip())
    with tempfile.TemporaryDirectory(prefix="d02-") as scratch, cluster(Path(scratch)) as env:
        ce, rust = bootstrap(env, structure, binary)
        catalogs = [inventory(item) for item in (ce, rust)]
        integrity = dict(ce=scope(ce, "id"), rust=scope(rust, "api_id"))
        prepared = {side: probe(item) for side, item in (("ce", ce), ("rust", rust))}
        applied = sqlx_history(rust)
        ce_counts = json.loads(sql(ce, """SELECT json_build_object(
              'schema_migrations',(SELECT count(*) FROM public.schema_migrations),
              'background_rows',(SELECT count(*) FROM public.batched_background_migrations))"""))
    migrations = dict(rails_source=rails, ce_ddl_only=ce_counts, deployed_rails_state="unknown",
                      sqlx_expected=expected, sqlx_applied=applied, sqlx_errors=check_history(expected, applied))
    comparison = compare(*catalogs)
    comparison.update(metadata=metadata, mapping_version=1, mappings=map_fields(*catalogs),
                      sql_shapes=PROBES, read_only_prepare=prepared, integrity=integrity, behavior="not_measured")
    return comparison, migrations, catalogs


def save(out, result):
    comparison, migrations, catalogs = result
    out.mkdir(mode=0o700)
    for name, obj in (("comparison", comparison), ("migrations", migrations)):
        with (out / (name+".json")).open("x") as stream:
            json.dump(obj, stream, indent=2, sort_keys=True)
    for name, rows in zip(("ce", "rust"), catalogs, strict=True):
        with (out / (name+".jsonl")).open("x") as stream:
            for key, facts in sorted(rows.items()):
                stream.write(json.dumps([*key, facts], sort_keys=True)+"\n")
    print(json.dumps(dict(metadata=comparison["metadata"], totals=comparison["totals"],
                          sqlx_count=len(migrations["sqlx_applied"]), sqlx_errors=migrations["sqlx_errors"],
                          behavior=comparison["behavior"]), sort_keys=True))
    return int(bool(migrations["sqlx_errors"]) or any(item["risks"] for item in comparison["integrity"].values()))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ce-source", type=Path, required=True)
    cli.add_argument("--candidate", required=True)
    cli.add_argument("--binary", type=Path, required=True)
    cli.add_argument("--binary-sha256", required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    args.ce_source = args.ce_source.resolve()
    args.out = args.out.absolute()
    parent = args.out.parent
    if (args.out.exists() or args.out.is_symlink() or parent.resolve() != parent
            or parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o022
            or any(args.out.is_relative_to(path) for path in (ROOT, args.ce_source))):
        cli.error("choose a new destination outside both checkouts with a private parent")
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(save(args.out, experiment(args.ce_source, args.candidate, args.binary.resolve(),
                                              args.binary_sha256)))
