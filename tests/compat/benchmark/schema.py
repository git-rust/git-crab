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
BACKGROUND = {
    "batched_migration": ("ac3c8cb33f0b586e590470368cea4e40fdf04cc26c90063829de7fe594a01b45",
                          {0: "paused", 1: "active", 3: "finished", 4: "failed", 5: "finalizing", 6: "finalized"}),
    "batched_job": ("ff13e5353b46e44ea88701006217badba914653d29e0737bb4785b4bf5a91b9c",
                    {0: "pending", 1: "running", 2: "failed", 3: "succeeded"}),
}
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


def background_sources(ce_repo):
    models = {}
    for model, (pin, states) in BACKGROUND.items():
        path = f"lib/gitlab/database/background_migration/{model}.rb"
        body = git(ce_repo, "cat-file", "blob", CE+":"+path)
        declarations = re.findall(rb"^ +state :(\w+), value: (\d+)$", body, re.M)
        require(digest(body) == pin and [(int(n), name.decode()) for name, n in declarations] == list(states.items()),
                "unreviewed background migration model")
        models[model] = dict(source=path, sha256=pin, states=states)
    return models


def background_history(env, rails):
    """Inspect one frozen CE copy without exporting identifiers, arguments or job metrics."""
    require(sql(env, "SHOW transaction_read_only").strip() == b"on", "background catalog is writable")
    observation = json.loads(run_sql(env, b"""
        BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
        SET LOCAL search_path = pg_catalog;
        WITH linked AS (
            SELECT m.status AS parent, j.status AS job, count(*) AS n
            FROM public.batched_background_migration_jobs j
            LEFT JOIN public.batched_background_migrations m ON m.id=j.batched_background_migration_id
            GROUP BY m.status, j.status
        )
        SELECT json_build_object(
            'ledger',(SELECT coalesce(json_agg(encode(sha256(convert_to(version,'UTF8')),'hex')), '[]')
                      FROM public.schema_migrations),
            'migrations',(SELECT coalesce(json_agg(json_build_array(status,
                           encode(sha256(convert_to(queued_migration_version,'UTF8')),'hex'))), '[]')
                          FROM public.batched_background_migrations),
            'jobs',(SELECT coalesce(json_agg(json_build_array(parent,job,n)), '[]') FROM linked));
        ROLLBACK;
    """))
    return summarize_background(observation, rails)


def summarize_background(observation, rails):
    markers = {row["marker"] for row in rails.values()}
    applied = set(observation["ledger"])
    migrations, versions, jobs = Counter(), Counter(), Counter()
    parent_states = BACKGROUND["batched_migration"][1]
    job_states = BACKGROUND["batched_job"][1]
    # BatchedMigration.unfinished excludes only these two states, including during a hold.
    terminal = ("finished", "finalized")
    for status, marker in observation["migrations"]:
        migrations[parent_states.get(status, "unknown")] += 1
        if marker is None:
            versions["unspecified"] += 1
        elif marker not in markers:
            versions["outside_source"] += 1
        elif marker not in applied:
            versions["missing_from_ledger"] += 1
        else:
            versions["source_and_ledger"] += 1
    unsettled = orphaned = 0
    for parent, status, count in observation["jobs"]:
        job = job_states.get(status, "unknown")
        jobs[job] += count
        if parent is None:
            orphaned += count
        elif parent_states.get(parent) in terminal and job != "succeeded":
            unsettled += count
    unfinished = sum(n for state, n in migrations.items() if state not in terminal)
    risks = []
    if unfinished:
        risks.append("batched_background_migrations.status unfinished")
    if unsettled:
        risks.append("batched_background_migration_jobs.status not succeeded under terminal parent")
    if orphaned:
        risks.append("batched_background_migration_jobs.batched_background_migration_id missing parent")
    if versions["missing_from_ledger"]:
        risks.append("batched_background_migrations.queued_migration_version missing from schema_migrations")
    return dict(schema_migrations=len(observation["ledger"]), matching_markers=len(applied & markers),
                background_rows=migrations.total(), migrations=migrations, unfinished=unfinished,
                queued_versions=versions, jobs=jobs, terminal_unsettled_jobs=unsettled,
                orphan_jobs=orphaned, risks=risks)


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


def project_allocation(env, field, sequence):
    """Predict an owned bigint allocator on a frozen database without consuming an ID."""
    require(field in ("id", "api_id"), "unknown project key")
    if sequence is None:
        return None, None, "missing owned sequence"
    require(re.fullmatch(r"public[.][a-z0-9_]+", sequence), "unexpected project sequence")
    # Ownership survives a serial default being changed or dropped. Inspect the expression
    # under a fixed search path, without evaluating it. Identity uses an internal dependency.
    next_id, occupied, risk = json.loads(sql(env, f"""
        BEGIN READ ONLY;
        SET LOCAL search_path = pg_catalog;
        WITH allocation AS (
            SELECT CASE
                WHEN ((dep.deptype='i' AND a.attidentity IN ('a','d')) OR
                      (dep.deptype='a' AND a.attidentity='' AND
                       pg_get_expr(d.adbin,d.adrelid)=format('nextval(%L::regclass)',s.seqrelid::regclass::text)))
                     IS NOT TRUE THEN 'allocator mismatch'
                WHEN a.atttypid<>'bigint'::regtype OR s.seqincrement<>1 OR s.seqcache<>1 OR s.seqcycle
                     THEN 'unsupported sequence policy'
                WHEN x.is_called AND x.last_value>=s.seqmax THEN 'sequence exhausted'
                END AS risk,
                CASE WHEN NOT x.is_called THEN x.last_value
                     WHEN x.last_value<s.seqmax THEN x.last_value+1 END AS candidate
            FROM {sequence} x CROSS JOIN pg_sequence s
            JOIN pg_depend dep ON dep.classid='pg_class'::regclass AND dep.objid=s.seqrelid
                AND dep.refclassid='pg_class'::regclass AND dep.deptype IN ('a','i')
            JOIN pg_attribute a ON a.attrelid=dep.refobjid AND a.attnum=dep.refobjsubid
            LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE s.seqrelid='{sequence}'::regclass AND a.attrelid='public.projects'::regclass AND a.attname='{field}'
        )
        SELECT json_build_array(CASE WHEN risk IS NULL THEN candidate END,
            CASE WHEN risk IS NULL THEN EXISTS(
                SELECT FROM public.projects p WHERE p.{field}=allocation.candidate) END, risk)
        FROM allocation;
        ROLLBACK;"""))
    return next_id, occupied, risk


def scope(env, field):
    """Check project-scoped IDs without calling nextval or treating empty data as tested."""
    require(field in ("id", "api_id"), "unknown project key")
    require(sql(env, "SHOW transaction_read_only").strip() == b"on", "project catalog is writable")
    facts = json.loads(sql(env, f"""
        BEGIN READ ONLY;
        SET LOCAL search_path = pg_catalog;
        WITH scopes AS (SELECT project_id,iid,count(*) AS n FROM public.issues
                        WHERE iid IS NOT NULL GROUP BY project_id,iid)
        SELECT json_build_object(
            'projects',(SELECT count(*) FROM public.projects),
            'null_ids',(SELECT count(*) FROM public.projects WHERE {field} IS NULL),
            'duplicate_ids',(SELECT count(*) FROM (SELECT {field} FROM public.projects
                             WHERE {field} IS NOT NULL GROUP BY {field} HAVING count(*)>1) duplicates),
            'issues',(SELECT count(*) FROM public.issues),
            'orphans',(SELECT count(*) FROM public.issues i LEFT JOIN public.projects p ON p.id=i.project_id
                       WHERE i.project_id IS NOT NULL AND p.id IS NULL),
            'duplicate_iids',(SELECT count(*) FROM scopes WHERE n>1),
            'iids_in_multiple_projects',(SELECT count(*) FROM
                (SELECT iid FROM scopes GROUP BY iid HAVING count(DISTINCT project_id)>1) x),
            'sequence',pg_get_serial_sequence('public.projects','{field}'),
            'maximum',(SELECT max({field}) FROM public.projects));
        ROLLBACK;"""))
    facts["next"], facts["occupied"], problem = project_allocation(env, field, facts["sequence"])
    facts["risks"] = []
    if facts["null_ids"]:
        facts["risks"].append(f"projects.{field} null")
    if facts["duplicate_ids"]:
        facts["risks"].append(f"projects.{field} duplicate")
    if facts["duplicate_iids"]:
        facts["risks"].append("issues.project_id+iid duplicate in project")
    if facts["orphans"]:
        facts["risks"].append("issues.project_id missing parent")
    if problem:
        facts["risks"].append(f"projects.{field} {problem}")
    elif facts["maximum"] is not None and facts["next"] <= facts["maximum"]:
        facts["risks"].append(f"projects.{field} sequence behind allocation")
    return facts


def experiment(ce_repo, candidate, binary, binary_sha256):
    with binary.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == binary_sha256, "candidate binary mismatch")
    structure, rails, expected = sources(ce_repo, candidate)
    models = background_sources(ce_repo)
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
        background = background_history(ce, rails)
    ce_counts = {k: background[k] for k in ("schema_migrations", "background_rows")}
    migrations = dict(rails_source=rails, ce_ddl_only=ce_counts, deployed_rails_state="unknown",
                      background_models=models, ce_ddl_background=background,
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
    background = migrations["ce_ddl_background"]
    print(json.dumps(dict(metadata=comparison["metadata"], totals=comparison["totals"],
                          ce_ddl_background=background, deployed_rails_state=migrations["deployed_rails_state"],
                          sqlx_count=len(migrations["sqlx_applied"]), sqlx_errors=migrations["sqlx_errors"],
                          behavior=comparison["behavior"]), sort_keys=True))
    return int(bool(migrations["sqlx_errors"] or background["risks"])
               or any(item["risks"] for item in comparison["integrity"].values()))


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
