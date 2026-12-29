#!/usr/bin/env python3
"""Run the real GitCrab server on two disposable copies of pinned, empty CE DDL."""
import argparse
import hashlib
import http.client
import json
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

import schema
from snapshot import cluster, digest, require, sql

sys.path.insert(0, str(schema.ROOT / "tests/compat/db_swap"))
import exchange  # noqa: E402

COPIES = ("ce_copy_one", "ce_copy_two")
PROFILE = "ce-ddl-empty-git-v2"
STEPS = ("existing_entities", "relationships", "historical_deletions", "protected_reads",
         "repository_bytes", "pending_effects", "writes", "git_push", "restart")


def failure(raw):
    """Classify the first recognized diagnostic in log order. Never return arbitrary text."""
    for line in raw.splitlines():
        hits = exchange.signatures(line)
        if not hits:
            continue
        result = dict(stage="startup", category="unclassified", sqlstate=None)
        for hit in hits:
            if hit.startswith("SQLSTATE"):
                result["sqlstate"] = hit[-5:]
            elif hit.startswith("incompatible schema: projects.id"):
                result.update(stage="schema_prepare", category="incompatible_project_id",
                              relation="projects", column="id", observed="bigint", required="uuid")
            elif "constraint" in hit and "violates" in hit:
                result["category"] = "constraint_violation"
            elif "column" in hit and "does not exist" in hit:
                result["category"] = "missing_column"
            elif "relation" in hit and "does not exist" in hit:
                result["category"] = "missing_relation"
            elif "decod" in hit.lower() or "serializ" in hit.lower() or "serde_json" in hit:
                result["category"] = "serialization"
        return result
    return dict(stage="startup", category="unclassified", sqlstate=None)


def read_json(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read(65536))
    finally:
        conn.close()


def ready(port):
    try:
        status, body = read_json(port, "/health/ready")
        if (status != 200 or not isinstance(body, dict)
                or body.get("database") is not True or body.get("storage") is not True):
            return False
        return read_json(port, "/api/v4/projects") == (200, [])
    except (OSError, ValueError, http.client.HTTPException):
        return False


def boot(binary, env, work, repos):
    target = env["PGDATABASE"]
    require(target in (*COPIES, "native") and repos.is_dir() and not repos.is_symlink()
            and not any(repos.iterdir()), "unexpected receiver")
    label = "d03_"+secrets.token_hex(10)
    db_log = Path(env["HOME"]) / "startup.log"
    offset = db_log.stat().st_size
    dsn = (f"postgresql://lab_admin@localhost/{target}?host="+quote(env["PGHOST"], safe="")
           +"&sslmode=disable&application_name="+label)
    safe = dict(env, DATABASE_URL=dsn, HOME=str(work), TMPDIR=str(work), FORGE_GRAVATAR_ENABLED="false")
    path = work / "boot.log"
    started = time.monotonic_ns()
    result = dict(target=target, state="timeout", listener=False, first_read_ns=None, first_write_ns=None)
    with path.open("xb") as stream:
        proc = subprocess.Popen([binary, "serve", "--listen", "127.0.0.1:0", "--repos", repos],
                                cwd=work, env=safe, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream)
        try:
            while time.monotonic_ns()-started < 90_000_000_000:
                match = re.search(rb"^Listening on 127\.0\.0\.1:(\d+)$", path.read_bytes(), re.M)
                result["listener"] = bool(match)
                if proc.poll() is not None:
                    result.update(state="exited", exit=proc.returncode, failure=failure(path.read_bytes()))
                    break
                if match and ready(int(match[1])) and proc.poll() is None:
                    result.update(state="ready_empty_list", first_read_ns=time.monotonic_ns()-started)
                    break
                time.sleep(.1)
            result["startup_ns"] = time.monotonic_ns()-started
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                    result["state"] = "forced_shutdown"
    # The fresh cluster records the database selected at connection time, even on a fast refusal.
    with db_log.open("rb") as stream:
        stream.seek(offset)
        authorized = re.findall(rb"connection authorized: user=lab_admin database=([a-z_]+) application_name="
                                + label.encode() + rb"\b", stream.read())
    result["target_verified"] = bool(authorized) and set(authorized) == {target.encode()}
    return result


def observe(env, rows=None):
    if rows is None:
        rows = schema.inventory(env)
    canonical = json.dumps(sorted(rows.items()), sort_keys=True, separators=(",", ":")).encode()
    present = sql(env, "SELECT to_regclass('public._sqlx_migrations') IS NOT NULL").strip() == b"t"
    history = schema.sqlx_history(env) if present else []
    ledger = dict(present=present, rows=len(history), success=sum(row[1] is True for row in history),
                  sha256=digest(json.dumps(history).encode()) if present else None)
    return dict(catalog_sha256=digest(canonical), catalog_entries=len(rows), sqlx=ledger,
                postgres=rows[("database", "", "", "")]["version"], project_id=rows.get(("column", "public", "projects", "id"), {}).get("type"))


def sequence_digest(state):
    require(len(state) == 2 and type(state[0]) is int and type(state[1]) is bool, "invalid sequence state")
    return digest(json.dumps(state).encode())


def data_plan(rows):
    """The pinned DDL contains no rows or setval calls. Sequence starts can differ."""
    plan = {"tables": {}, "sequences": {}}
    for (kind, namespace, relation, item), facts in sorted(rows.items()):
        if kind not in ("table", "sequence"):
            continue
        require(item == "" and all(re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name) for name in (namespace, relation)),
                "unsupported CE identifier")
        key = namespace+"."+relation
        if kind == "table":
            require(facts["kind"] in ("r", "p"), "unsupported CE storage")
            plan["tables"][key] = 0
        else:
            plan["sequences"][key] = sequence_digest([facts["start"], False])
    require(all(plan.values()), "incomplete CE storage")
    return plan


def data_summary(plan, observed):
    require(plan.keys() == observed.keys() and all(plan[kind].keys() == observed[kind].keys() for kind in plan),
            "incomplete CE readback")
    changes = {kind: {name: value for name, value in values.items() if plan[kind][name] != value}
               for kind, values in observed.items()}
    return dict(tables=len(plan["tables"]), sequences=len(plan["sequences"]), changes=changes,
                sha256=digest(json.dumps(observed, sort_keys=True, separators=(",", ":")).encode()))


def read_data(env, plan, rows):
    """Read only names taken from the pinned origin, never a receiver-supplied query."""
    observed = {"tables": {}, "sequences": {}}
    probes = []
    for kind, catalog_kind in (("tables", "table"), ("sequences", "sequence")):
        for key in plan[kind]:
            namespace, relation = key.split(".")
            obj = rows.get((catalog_kind, namespace, relation, ""))
            if obj is None or kind == "tables" and obj["kind"] not in ("r", "p"):
                observed[kind][key] = None
                continue
            query = "count(*) FROM ONLY" if kind == "tables" else "json_build_array(last_value,is_called) FROM"
            probes.append((kind, key, f'SELECT {query} "{namespace}"."{relation}";'))
    # Separate read-only statements release relation locks between probes. No writer
    # is running while these thousands of physical relations are inspected.
    private = dict(env, PGOPTIONS="-c default_transaction_read_only=on -c search_path=pg_catalog")
    statements = "\n".join(query for _, _, query in probes)
    samples = schema.run_sql(private, statements.encode()).splitlines()
    require(len(samples) == len(probes), "missing storage observation")
    for (kind, key, _), raw in zip(probes, samples, strict=True):
        state = json.loads(raw)
        if kind == "tables":
            require(type(state) is int and state >= 0, "invalid row count")
            observed[kind][key] = state
        else:
            observed[kind][key] = sequence_digest(state)
    return data_summary(plan, observed)


def native_control(binary, env, home):
    sql(env, "CREATE DATABASE native TEMPLATE template0")
    native = dict(env, PGDATABASE="native")
    work = home / "control"
    repos = work / "repos"
    repos.mkdir(parents=True, mode=0o700)
    before = observe(native)
    attempt = boot(binary, native, work, repos)
    attempt.update(before=before, after=observe(native))
    sql(env, "ALTER DATABASE native ALLOW_CONNECTIONS false")
    return attempt


def copy_attempt(binary, env, source, empty, name, plan):
    require(name in COPIES and empty.is_dir() and not any(empty.iterdir()), "unexpected source")
    size = int(sql(env, "SELECT pg_database_size('ce_origin')"))
    require(shutil.disk_usage(empty).free > 2*size + (192 << 20), "insufficient space for CE copy")
    work = empty.parent / name
    work.mkdir(mode=0o700)
    repos = shutil.copytree(empty, work / "repos")
    require(not repos.samefile(empty), "shared storage")
    # Only the named disposable database just created here is dropped.
    schema.run_sql(env, f"CREATE DATABASE {name} TEMPLATE ce_origin;".encode())
    try:
        clone = dict(env, PGDATABASE=name)
        rows = schema.inventory(clone)
        before, data_before = observe(clone, rows), read_data(clone, plan, rows)
        require(before == source["schema"] and data_before == source["data"], "wrong input copy")
        after_boot = boot(binary, clone, work, repos)
        rows = schema.inventory(clone)
        after, data_after = observe(clone, rows), read_data(clone, plan, rows)
        after_boot.update(before=before, after=after, catalog_changed=before != after,
                          data_before=data_before, data_after=data_after,
                          repository_changed=bool(list(repos.iterdir())),
                          counts_changed=bool(data_after["changes"]["tables"]))
        return after_boot
    finally:
        schema.run_sql(env, f"DROP DATABASE {name};".encode())


def verdict(control, attempts, unchanged):
    ledger = control["after"]["sqlx"]
    if (control["target"] != "native" or control["state"] != "ready_empty_list" or control["target_verified"] is not True
            or control["before"]["sqlx"]["present"] is not False or ledger["present"] is not True
            or not ledger["rows"] or ledger["rows"] != ledger["success"]):
        return "invalid_native_control", "inconclusive", 2
    if unchanged is not True or [a["target"] for a in attempts] != list(COPIES):
        return "source_changed_or_missing_attempt", "inconclusive", 2
    if any(a["target_verified"] is not True or a["before"]["sqlx"]["present"] is not False for a in attempts):
        return "unverified_target", "inconclusive", 2
    if all(a["state"] == "ready_empty_list" for a in attempts):
        return "ready_ddl_only", "not_applicable", 0
    if not all(a["state"] == "exited" and a["exit"] > 0 and not a["listener"] for a in attempts):
        return "startup_inconclusive", "inconclusive", 2
    if attempts[0]["failure"] != attempts[1]["failure"]:
        return "inconsistent_failure", "inconclusive", 2
    added = [a["after"]["sqlx"]["present"] for a in attempts]
    empty = all(a["after"]["sqlx"]["rows"] == 0 for a in attempts)
    regression = "reproduced" if all(added) and empty else "inconclusive" if any(added) else "not_observed"
    changed = any(a["catalog_changed"] or a["counts_changed"] or a["repository_changed"]
                  or a["data_before"] != a["data_after"] for a in attempts)
    return ("refusal_with_changes" if changed else "refusal_unchanged"), regression, 1


def exercise(binary, structure):
    with tempfile.TemporaryDirectory(prefix="d03-") as raw, cluster(Path(raw)) as env:
        home = Path(raw)
        require(shutil.disk_usage(home).free >= 768 << 20, "insufficient space for disposable catalogs")
        empty = home / "ce-repos"
        empty.mkdir(mode=0o700)
        sql(env, "ALTER SYSTEM SET log_connections TO on")
        sql(env, "SELECT pg_reload_conf()")
        for _ in range(50):
            if sql(env, "SHOW log_connections").strip() == b"on":
                break
            time.sleep(.05)
        else:
            raise RuntimeError("local connection evidence unavailable")
        sql(env, "CREATE DATABASE ce_origin TEMPLATE template0")
        ce = dict(env, PGDATABASE="ce_origin")
        try:
            control = native_control(binary, env, home)
            schema.run_sql(ce, b"SET check_function_bodies=off; SET client_min_messages=warning;\n"+structure)
            rows = schema.inventory(ce)
            plan = data_plan(rows)
            source = dict(schema=observe(ce, rows), data=read_data(ce, plan, rows))
            require(source["data"] == data_summary(plan, plan)
                    and not source["schema"]["sqlx"]["present"], "nonempty origin")
            sql(env, "ALTER DATABASE ce_origin ALLOW_CONNECTIONS false")
            try:
                require(sql(env, "SELECT datallowconn FROM pg_database WHERE datname='ce_origin'").strip() == b"f",
                        "source not isolated")
                copies = [copy_attempt(binary, env, source, empty, name, plan) for name in COPIES]
            finally:
                sql(env, "ALTER DATABASE ce_origin ALLOW_CONNECTIONS true")
            rows = schema.inventory(ce)
            after = dict(schema=observe(ce, rows), data=read_data(ce, plan, rows))
            unchanged = after == source and not any(empty.iterdir())
        finally:
            schema.run_sql(env, b"CHECKPOINT;")
        state, regression, code = verdict(control, copies, unchanged)
        return dict(profile=PROFILE, source=source, source_after=after, source_unchanged=unchanged,
                    control=control, attempts=copies, outcome=state, issue_249=regression, exit=code,
                    phase_b="not_exercised", blocked={case: "no_populated_checkpoint" for case in STEPS})


def run(args):
    with args.binary.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == args.binary_sha256, "binary mismatch")
    require(re.fullmatch("[0-9a-f]{40}", args.candidate)
            and schema.git(schema.ROOT, "rev-parse", args.candidate+"^{commit}").decode().strip() == args.candidate,
            "unknown candidate")
    structure = schema.git(args.ce_source, "cat-file", "blob", schema.CE+":db/structure.sql")
    require(digest(structure) == schema.STRUCTURE, "unexpected CE structure")
    files = [Path(__file__).resolve(), schema.HERE / "schema.py", schema.HERE / "schema_inventory.sql",
             schema.HERE / "snapshot.py", Path(exchange.__file__)]
    details = dict(ce=schema.CE, version="19.6.2", candidate=args.candidate, binary_sha256=args.binary_sha256,
                   structure_sha256=schema.STRUCTURE, driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                   driver_clean=not schema.git(schema.ROOT, "status", "--porcelain", "--", *files),
                   driver_files={file.name: digest(file.read_bytes()) for file in files})
    report = exercise(args.binary.resolve(), structure)
    report["metadata"] = details
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ce-source", type=Path, required=True)
    cli.add_argument("--candidate", required=True)
    cli.add_argument("--binary", type=Path, required=True)
    cli.add_argument("--binary-sha256", required=True)
    opts = cli.parse_args()

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    result = run(opts)
    print(json.dumps(result, sort_keys=True, indent=2))
    raise SystemExit(result["exit"])
