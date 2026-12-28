#!/usr/bin/env python3
"""D05. Offline E8 preflight with an optional fresh native SQLx control."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from urllib.parse import quote

import ledger
import schema
import snapshot

# The read-only subset below mirrors these drivers. Fail closed on driver drift.
GATES = {
    "reverse/shape.v1": "52270cf2615bfee40f132137817907f5965e736c57484ce0658d6c3fe4f270eb",
    "reverse/schema.sh": "3ec292bddbcb8550dc6e4a5b1282c6e31ea34c0f5562f6b98cc1a2d66c3f21ac",
    "forward.sh": "62a997fb45b31c4ac30c55024cd39046e111e50af616b5c5a20f96479f5f9506",
    "paired.sh": "b8ab63e4de81fade23e591146addf0385947665fde84d5a8e11f4a74044ed89c",
}
MARKER = "20261112221109"
BOUNDARIES = (311, 312, 313, 314, 315, 320, 321)
# Only constant predicates. Select the same columns as check_schema so an
# absent column also blocks the probe on an otherwise empty relation.
EMPTY = [
    (302, "migration_runs", "*", ""),
    (302, "migration_checkpoints", "*", ""),
    (303, "gitlab_account_imports", "restricted", ""),
    (304, "commit_comments", "thread_id, updated_at", ""),
    (305, "issue_notes", "resolved_by, resolved_at", ""),
    (306, "snippet_notes", "*", ""),
    (307, "review_note_awards", "*", ""),
    (308, "resource_events", "*", ""),
    (309, "review_context_commits", "*", ""),
    (310, "label_subscriptions", "*", ""),
    (311, "release_milestones", "*", ""),
    (315, "ci_pipelines", "*", "name"),
    (316, "ci_jobs", "*", "erased_at"),
    (317, "ci_resource_groups", "*", ""),
    (317, "ci_jobs", "*", "resource_group_id"),
    (318, "wiki_notes", "last_edited_by", ""),
    (320, "project_stars", "starred_since", ""),
]
# Necessary but insufficient for reverse/shape.v1 and check_schema's wiki check.
COUNTS = {"accounts": 4, "projects": 4, "wiki_commits": 1, "wiki_edits": 1}
PHASES = ("direct_b", "direct_c", "migration_only", "converted_forward",
          "converted_reverse", "converted_round_b")


def verify_drivers(candidate):
    for name, pin in GATES.items():
        path = "tools/e8/" + name
        snapshot.require(snapshot.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
                         == pin == snapshot.digest((schema.ROOT / path).read_bytes()),
                         "candidate or driver has an unreviewed E8 gate")


def gate(action, parameter, versions=()):
    """Invoke only the official read-only shell functions, never paired.sh."""
    script = schema.ROOT / "tools/e8/reverse/schema.sh"
    snapshot.require(snapshot.digest(script.read_bytes()) == GATES["reverse/schema.sh"], "gate drift")
    command = """set -euo pipefail
source tools/e8/reverse/schema.sh
case "$1" in
  candidate) check_candidate_schema "$2" --require-local ;;
  version) check_schema_version "$2" ;;
  prefix) check_sqlx_prefix "$2" ;;
  *) exit 2 ;;
esac
"""
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", command, "e8", action, str(parameter)],
                            cwd=schema.ROOT, timeout=15, capture_output=True,
                            env=dict(PATH=os.environ["PATH"], LC_ALL="C", GIT_NO_LAZY_FETCH="1",
                                     GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_GLOBAL=os.devnull,
                                     GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0"),
                            input=b"".join(str(v).encode()+b"\n" for v in versions))
    snapshot.require(result.returncode in (0, 1), "E8 driver failure")
    if result.returncode:
        # Keep a missing executable or unreadable Git object out of the refusal count.
        snapshot.require(result.stderr.startswith((b"Unsupported SQLx migration ",
                         b"Expected ", b"SQLx migration history does not match")), "E8 driver failure")
    return result.returncode == 0


def boundaries(expected):
    latest = max(expected)
    checks = []
    for version in sorted({*BOUNDARIES, latest}):
        exists = version in expected
        accepted = gate("version", version)
        prefix = gate("prefix", version, sorted(v for v in expected if v <= version)) if exists and accepted else None
        checks.append(dict(version=version, source_present=exists, version_allowed=accepted, prefix=prefix))
    return checks


def history(expected, rows):
    snapshot.require(isinstance(rows, list) and all(
        isinstance(row, list) and len(row) == 3 and type(row[0]) is int and row[0] > 0
        and type(row[1]) is bool and isinstance(row[2], str) and re.fullmatch("[0-9a-f]{96}", row[2])
        for row in rows), "invalid SQLx records")
    versions = [row[0] for row in rows]
    snapshot.require(versions == sorted(set(versions)), "duplicate or unordered SQLx history")
    errors = schema.check_history(expected, rows)
    # A missing file and a missing row at the same position can agree with each
    # other. Validate their common supported prefix against E8 independently.
    end = min(max(expected), 320)
    prefix = gate("prefix", end, versions) if gate("version", end) else None
    return dict(rows=len(rows), last=versions[-1] if versions else None,
                errors=errors, supported_prefix=prefix, valid=not errors and prefix is True)


def d02_input(directory, metadata, rails, expected):
    comparison = (directory / "comparison.json").read_bytes()
    migrations = (directory / "migrations.json").read_bytes()
    source = ledger.decode(comparison)["metadata"]
    snapshot.require(source["driver_clean"] is True and re.fullmatch("[0-9a-f]{40}", source["driver"])
                     and all(source[k] == v for k, v in metadata.items()),
                     "D02 identity mismatch")
    archive = ledger.decode(migrations)
    snapshot.require(archive["rails_source"] == rails and archive["sqlx_expected"]
                     == {str(k): v for k, v in expected.items()}, "D02 source mismatch")
    applied = history(expected, archive["sqlx_applied"])
    return dict(comparison_sha256=snapshot.digest(comparison), migrations_sha256=snapshot.digest(migrations),
                history=applied, driver=source["driver"])


def contents(query, end):
    populated = []
    for version, table, columns, key in EMPTY:
        if version > end:
            continue
        condition = " WHERE "+key+" IS NOT NULL" if key else ""
        value = query(f"SELECT EXISTS (SELECT {columns} FROM public.{table}{condition})").strip()
        snapshot.require(value in (b"t", b"f"), "invalid content result")
        if value == b"t":
            populated.append(dict(version=version, table=table, column=key or None))
    counts = {name: int(query(f"SELECT count(*) FROM public.{name}")) for name in COUNTS
              if end >= 319 or not name.startswith("wiki_")}
    extra = {}
    if end >= 321:
        extra["project_daily_fetches"] = int(query("SELECT count(*) FROM public.project_daily_fetches"))
    return dict(nonreplayable=populated, fixture_counts=counts, beyond_supported=extra,
                fixture_mismatches=[key for key, n in counts.items() if n != COUNTS[key]],
                complete_shape="not_checked", wiki_identity="not_checked")


def native(binary, expected):
    # Never accept a DSN. The owned postmaster exposes only a private Unix socket.
    snapshot.require(shutil.disk_usage(tempfile.gettempdir()).free >= 900 * 1024**2, "insufficient scratch")
    with tempfile.TemporaryDirectory(prefix="d05-") as raw, snapshot.cluster(Path(raw)) as env:
        dsn = "postgresql://lab_admin@localhost/postgres?host="+quote(env["PGHOST"], safe="")+"&sslmode=disable"
        try:
            proc = subprocess.run([binary, "create-user", "conversionfixture"], cwd=raw,
                                  env=dict(env, DATABASE_URL=dsn), timeout=180, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            snapshot.require(proc.returncode == 0, "native SQLx bootstrap failed")
        finally:
            schema.run_sql(env, b"CHECKPOINT;")
        ro = dict(env, PGOPTIONS="-c default_transaction_read_only=on")
        snapshot.require(snapshot.sql(ro, "SHOW transaction_read_only").strip() == b"on", "not read-only")
        state = history(expected, schema.sqlx_history(ro))
        return dict(postgres=snapshot.sql(ro, "SHOW server_version_num").strip().decode(), history=state,
                    contents=contents(lambda sql: snapshot.sql(ro, sql), max(expected)) if state["valid"] else None)


def verify_binary(binary, digest):
    with binary.open("rb") as stream:
        snapshot.require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "binary mismatch")


def importer(binary):
    with tempfile.TemporaryDirectory(prefix="e8-") as home:
        result = subprocess.run([binary, "import-ci-history", "--help"], cwd=home, timeout=15,
                                env=dict(PATH=os.environ["PATH"], LC_ALL="C", HOME=home, TMPDIR=home),
                                stdin=subprocess.DEVNULL, capture_output=True)
    snapshot.require(result.returncode == 0, "importer help unavailable")
    return bool(re.search(rb"^\s*--preflight(?:\s|$)", result.stdout, re.M))


def preflight(args):
    binary = args.binary.resolve(strict=True)
    verify_binary(binary, args.binary_sha256)
    _, rails, expected = schema.sources(args.ce_source, args.candidate)
    verify_drivers(args.candidate)
    metadata = dict(candidate=args.candidate, binary_sha256=args.binary_sha256,
                    migrations_tree=schema.git(schema.ROOT, "rev-parse", args.candidate+":migrations").decode().strip(),
                    ce=schema.CE, version="19.6.2", structure_sha256=schema.STRUCTURE)
    archive = d02_input(args.d02, metadata, rails, expected)
    allowed = gate("candidate", args.candidate)
    table = boundaries(expected)
    first = next((v for v in sorted(expected) if v > 320), None)
    affected = None
    if first is not None:
        path = expected[first]["source"]
        ddl = schema.git(schema.ROOT, "cat-file", "blob", args.candidate+":"+path)
        created = re.findall(rb"^CREATE TABLE ([a-z_][a-z0-9_]*)\s*\(", ddl, re.M)
        affected = dict(version=first, source=path, created_tables=[x.decode() for x in created])
    cli = importer(binary)
    control = native(binary, expected) if args.native else None
    verify_binary(binary, args.binary_sha256)
    failures = [key for key, passed in [
        ("reverse_schema", allowed), ("forward_marker_source", max(rails) == MARKER),
        ("importer_cli", cli), ("d02_history", archive["history"]["valid"]),
    ] if not passed]
    if control:
        if not control["history"]["valid"]:
            failures.append("native_history")
        elif control["contents"]["nonreplayable"]:
            failures.append("native_contents")
    return dict(kind="e8_preflight", inputs=metadata, gates=GATES, d02=archive, fresh_native=control,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=snapshot.digest(Path(__file__).read_bytes()),
                paired_prerequisites="blocked" if failures else "needs_checkpoint", failures=failures,
                forward=dict(source_max=max(rails), expected_max=MARKER, importer_preflight=cli,
                             installed_marker="unknown", checkpoint="not_checked"),
                reverse=dict(candidate_schema=allowed, source_end=max(expected),
                             source_boundaries=table, first_beyond_supported=affected, checkpoint="not_checked"),
                execution=dict.fromkeys(PHASES, "not_run"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ce-source", required=True, type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--d02", required=True, type=Path)
    parser.add_argument("--native", action="store_true")
    args = parser.parse_args()
    try:
        result = preflight(args)
    except (snapshot.CheckpointError, subprocess.SubprocessError, OSError, TypeError, KeyError, ValueError):
        print('{"kind":"e8_preflight","error":"invalid_input_or_lab_failure"}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(result["paired_prerequisites"] == "blocked")


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
