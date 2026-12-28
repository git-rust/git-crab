"""D05. Exercise read-only E8 predicates against disposable synthetic SQL projections."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile

import conversion
import ledger
import schema
import snapshot

PROJECT = "11111111-1111-4111-8111-111111111111"
# Only these fields participate in the reviewed forward check_profile function.
FORWARD = {
    "issues": 3, "notes": 1, "merge_requests": 1, "ci_pipeline_schedules": 0,
    "ci_pipeline_schedule_variables": 0, "ci_pipeline_schedule_inputs": 0,
    "releases": 1, "release_links": 0, "snippets": 1, "uploads": 1, "project_group_links": 0,
    "web_hooks": 1, "integrations": 1, "subscriptions": 1, "environments": 1, "ci_variables": 0,
    "ci_triggers": 0, "ci_group_variables": 0, "boards": 1,
}
PSQL = 'set -euo pipefail\nsource_sql() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }\n'


def sources(candidate, directory):
    ledger.hexadecimal(candidate, 40)
    conversion.verify_drivers(candidate)
    directory.mkdir()
    expected = {}
    for path, data in schema.blobs(schema.ROOT, candidate, ["migrations"]):
        match = re.fullmatch(r"migrations/([0-9]{4})_[A-Za-z0-9_]+\.sql", path)
        snapshot.require(match and int(match[1]) not in expected, "invalid SQLx entry")
        expected[int(match[1])] = dict(source=path, sha384=hashlib.sha384(data).hexdigest())
        # E8 reads the files with sha384sum. No candidate SQL is executed.
        (directory / Path(path).name).write_bytes(data)
    snapshot.require({311, 315, 320, 321} <= expected.keys()
                     and not {312, 313, 314}.intersection(expected), "unreviewed SQLx boundaries")
    return expected


def first_unsupported(expected, folder):
    number = min(n for n in expected if n > 320)
    path = expected[number]["source"]
    ddl = (folder / Path(path).name).read_bytes()
    tables = re.findall(rb"^CREATE TABLE ([a-z_][a-z0-9_]*)\s*\(", ddl, re.M)
    snapshot.require(number == 321 and tables == [b"project_daily_fetches"], "changed boundary")
    return dict(version=number, source=path, created_tables=[t.decode() for t in tables])


def script(name):
    raw = (schema.ROOT / "tools/e8" / name).read_bytes()
    snapshot.require(snapshot.digest(raw) == conversion.GATES[name], "unreviewed gate")
    if name == "forward.sh":
        # The complete driver provisions servers. Extract only its read-only function.
        profile = raw.split(b"\ncheck_profile() {\n")[1].split(b"\n}\n", 1)[0].decode()
        return (PSQL + 'ce() { source_sql "$@"; }\ncheck_profile() {\n' + profile
                + '\n}\ncheck_profile "11,12,13,14"\n')
    snapshot.require(name == "reverse/schema.sh", "unknown gate")
    return PSQL + raw.decode() + '\ncheck_schema "$@"\n'


def invoke(env, gate, *args):
    snapshot.require(snapshot.sql(env, "SHOW transaction_read_only").strip() == b"on",
                     "checkpoint is writable")
    return subprocess.run(["bash", "--noprofile", "--norc", "-c", script(gate), "e8", *args],
                          stdin=subprocess.DEVNULL, capture_output=True,
                          cwd=env["HOME"], env=env, timeout=30)


def checkpoint(env, name, statements):
    snapshot.require(re.fullmatch(r"d05_[a-z0-9_]+", name), "unexpected fixture name")
    snapshot.sql(env, f"CREATE DATABASE {name} TEMPLATE template0")
    db = dict(env, PGDATABASE=name)
    schema.run_sql(db, statements.encode())
    snapshot.sql(env, f"ALTER DATABASE {name} SET default_transaction_read_only TO on")
    return db


def forward_sql(control):
    snapshot.require(control in ("baseline", "release_links", "marker"), "unknown forward control")
    marker = "20261112221108" if control == "marker" else conversion.MARKER
    statements = [f"CREATE TABLE schema_migrations AS SELECT '{marker}'::text AS version;"]
    for table, count in FORWARD.items():
        size = count + int(control == table)
        statements.append(f"""CREATE TABLE {table} AS SELECT 11 AS project_id, 12 AS target_project_id,
                              false AS system, true AS active FROM generate_series(1,{size});""")
    return "\n".join(statements)


def forward(env, control):
    db = checkpoint(env, "d05_ce_" + control, forward_sql(control))
    marker = snapshot.sql(db, "SELECT max(version) FROM schema_migrations").strip().decode()
    check = invoke(db, "forward.sh")
    snapshot.require(check.returncode in (0, 1) and not check.stdout and not check.stderr,
                     "check_profile lab error")
    return dict(control=control, marker_matches=marker == conversion.MARKER,
                profile_matches=check.returncode == 0)


def wiki(env):
    blob = snapshot.git(env, "hash-object", "-w", "--stdin", data=b"Review steps").strip()
    tree = snapshot.git(env, "mktree", data=b"100644 blob " + blob + b"\tGuide.md\n").strip()
    head = snapshot.git(env, "commit-tree", tree, "-m", "D05 wiki fixture").strip().decode()
    snapshot.git(env, "update-ref", "refs/heads/main", head)
    snapshot.require(re.fullmatch(r"[a-f0-9]{40}", head)
                     and snapshot.git(env, "cat-file", "blob", "refs/heads/main:Guide.md") == b"Review steps",
                     "unusable wiki fixture")
    return head


def projection(expected, version, head, control):
    """Create a fresh predicate fixture, never change an installed SQLx row."""
    snapshot.require(version in expected and re.fullmatch("[a-f0-9]{40}", head)
                     and control in ("baseline", "wiki", "name", "migration_runs", "gap", "checksum"),
                     "invalid reverse control")
    values = []
    for number, info in sorted(expected.items()):
        if number > version or (control == "gap" and number == 310):
            continue
        checksum = "0"*96 if control == "checksum" and number == 310 else info["sha384"]
        ledger.hexadecimal(checksum, 96)
        values.append(f"({number},true,decode('{checksum}','hex'))")
    # A synthetic view permits testing E8's comparisons without installing a migration.
    statements = ["CREATE VIEW _sqlx_migrations(version,success,checksum) AS VALUES "
                  + ",".join(values) + ";"]
    for table, size in (("accounts", 4), ("projects", 4)):
        statements.append(f"CREATE TABLE {table} AS SELECT generate_series(1,{size}) AS id;")
    columns = {}
    for start, table, names, predicate in conversion.EMPTY:
        if start <= version:
            fields = columns.setdefault(table, ["id"])
            if names != "*":
                fields.extend(names.split(", "))
            if predicate:
                fields.append(predicate)
    if version >= 321:
        columns["project_daily_fetches"] = ["id"]
    for table, names in columns.items():
        statements.append(f"CREATE TABLE {table} ({', '.join(k + ' text' for k in names)});")
    if control == "migration_runs":
        statements.append("INSERT INTO migration_runs DEFAULT VALUES;")
    if version >= 315:
        name = "'unexpected'" if control == "name" else "NULL"
        statements.append(f"INSERT INTO ci_pipelines (name) VALUES ({name});")
    if version >= 319:
        slug = "Drift" if control == "wiki" else "Guide"
        statements.append(f"""
            CREATE TABLE wiki_commits AS SELECT 1 AS seq,'{PROJECT}'::uuid AS project_id,'{head}' AS sha;
            CREATE TABLE wiki_edits AS SELECT 1 AS seq,'{PROJECT}'::uuid AS project_id,
                'Guide.md' AS file_path,'{slug}' AS slug,'Guide' AS title,false AS removed,
                'markdown' AS format,'Review steps' AS content,'{{}}'::jsonb AS front_matter;""")
    return "\n".join(statements)


def classify(result, version, count):
    if result.returncode == 0:
        snapshot.require(result.stdout == f"{count}\n".encode() and not result.stderr,
                         "missing E8 evidence")
        return "accepted"
    snapshot.require(result.returncode == 1 and not result.stdout, "reverse gate failed")
    messages = {
        f"Unsupported SQLx migration {version}\nReverse conversion requires a complete SQLx history "
        "ending at 284-311 or 315-320.": "unsupported",
        f"SQLx migration history does not match the supported GitCrab schema through {version}.": "history",
        "Cannot replay unexpected wiki page on CE": "wiki",
        "Cannot replay migration state on CE": "migration_runs",
        "Cannot replay additional project data on CE": "nonreplayable",
    }
    message = result.stderr.decode().strip()
    snapshot.require(message in messages, "unrecognized E8 refusal or lab failure")
    return messages[message]


def reverse(env, folder, expected, version, head, control="baseline"):
    db = checkpoint(env, f"d05_rust_{version}_{control}", projection(expected, version, head, control))
    prefix = {v: entry for v, entry in expected.items() if v <= version}
    history = conversion.history(prefix, schema.sqlx_history(db))
    check = invoke(db, "reverse/schema.sh", folder, str(version), PROJECT, head)
    status = classify(check, version, len(prefix))
    contents = conversion.contents(lambda query: snapshot.sql(db, query), version)
    return dict(version=version, control=control, gate=status, history=history,
                nonreplayable=contents["nonreplayable"], fixture_counts=contents["fixture_counts"],
                beyond_supported=contents["beyond_supported"])


def controls(fwd, rev, end):
    """Keep SQL mismatches distinct from an error running the laboratory."""
    forward_cases = {"baseline": (True, True), "marker": (False, True), "release_links": (True, False)}
    reverse_cases = {(v, "baseline"): "accepted" for v in (311, 315, 320)}
    reverse_cases.update({(v, "baseline"): "unsupported" for v in (321, end)})
    reverse_cases.update({(320, "wiki"): "wiki", (320, "name"): "nonreplayable",
                          (320, "migration_runs"): "migration_runs",
                          (320, "checksum"): "history", (320, "gap"): "history"})
    return (len(fwd) == len(forward_cases) and len(rev) == len(reverse_cases)
            and {r["control"]: (r["marker_matches"], r["profile_matches"])
                 for r in fwd} == forward_cases
            and {(r["version"], r["control"]): r["gate"] for r in rev} == reverse_cases
            and all(r["history"]["valid"] is (r["control"] not in ("checksum", "gap")) for r in rev))


def run(candidate):
    with tempfile.TemporaryDirectory(prefix="d05-") as directory:
        base = Path(directory)
        snapshot.require(shutil.disk_usage(base).free >= 360 * 1024**2, "insufficient scratch")
        folder = base / "migrations"
        expected = sources(candidate, folder)
        first = first_unsupported(expected, folder)
        boundaries = conversion.boundaries(expected)
        allowed = conversion.gate("candidate", candidate)
        with snapshot.cluster(base) as env:
            postgres = snapshot.sql(env, "SHOW server_version_num").strip().decode()
            fwd = [forward(env, name) for name in ("baseline", "marker", "release_links")]
            head = wiki(env)
            rev = [reverse(env, folder, expected, v, head)
                   for v in sorted({311, 315, 320, 321, max(expected)})]
            rev.extend(reverse(env, folder, expected, 320, head, name)
                       for name in ("wiki", "name", "migration_runs", "checksum", "gap"))
            snapshot.sql(env, "CHECKPOINT")
    return dict(kind="e8_checkpoint_predicates", synthetic=True, postgres=postgres, candidate=candidate,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                ce_target=ledger.CE, forward_marker=conversion.MARKER, binary="not_run",
                first_unsupported=first, controls_match=controls(fwd, rev, max(expected)),
                gates=conversion.GATES, source_end=max(expected), candidate_schema=allowed,
                implementation_sha256=snapshot.digest(Path(__file__).read_bytes()),
                boundaries=boundaries, forward=fwd, reverse=rev,
                installed_history="not_examined", checkpoint_eligibility="unverified",
                execution=dict.fromkeys(conversion.PHASES, "not_run"), behavioral_passes=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    try:
        result = run(args.candidate)
    except (snapshot.CheckpointError, subprocess.SubprocessError, OSError, TypeError, KeyError, ValueError):
        print('{"kind":"e8_checkpoint_predicates","error":"invalid_input_or_lab_failure"}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(not result["controls_match"] or not result["candidate_schema"])


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
