"""Bind a retained D03 empty-schema startup to the D02 source, catalogs and SQLx history."""
import argparse
import json
from pathlib import Path
import re
import subprocess

import direct_b
import ledger
import schema
import snapshot

FILES = ("ce.jsonl", "rust.jsonl", "migrations.json", "comparison.json")


def evidence(directory, startup, receipt):
    ledger.hexadecimal(receipt)
    ledger.require(not directory.is_symlink() and not startup.parent.is_symlink(), "indirect input")
    raw = {name: ledger.read_file(directory, name) for name in FILES}
    raw["direct_b.json"] = ledger.read_file(startup.parent, startup.name)
    manifest = "".join(f"{ledger.digest(data)}  {name}\n" for name, data in raw.items())
    ledger.require(ledger.digest(manifest.encode()) == receipt, "evidence receipt changed")
    return raw


def bind(comparison, startup, candidate, binary_sha256, migrations_tree):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(binary_sha256)
    common = dict(ce=schema.CE, structure_sha256=schema.STRUCTURE, version="19.6.2",
                  candidate=candidate, binary_sha256=binary_sha256, driver_clean=True)
    files = [schema.HERE / n for n in ("schema.py", "schema_inventory.sql", "snapshot.py")]
    ledger.require(comparison["metadata"]["migrations_tree"] == migrations_tree, "wrong SQLx tree")
    for report in (comparison, startup):
        meta = report["metadata"]
        ledger.hexadecimal(meta["driver"], 40)
        ledger.require(all(meta[k] == v for k, v in common.items()) and meta["driver_clean"] is True,
                       "different build or input")
        if report is startup:
            files.extend([Path(direct_b.__file__), Path(direct_b.exchange.__file__)])
        ledger.require(meta["driver_files"] == {p.name: ledger.digest(p.read_bytes()) for p in files},
                       "driver drift")
    ledger.require(comparison["metadata"]["driver"] == startup["metadata"]["driver"],
                   "mixed driver revisions")


def history(archive, expected, rails):
    ledger.require(archive["rails_source"] == rails
                   and archive["sqlx_expected"] == {str(n): r for n, r in expected.items()},
                   "source mismatch")
    rows = archive["sqlx_applied"]
    ledger.require(rows and [row[0] for row in rows] == sorted(expected)
                   and schema.check_history(expected, rows) == archive["sqlx_errors"] == [],
                   "inconsistent applied SQLx migrations")
    # Use the exact ordered SHA-256 projection computed by direct_b.observe.
    return dict(present=True, rows=len(rows), success=len(rows),
                sha256=ledger.digest(json.dumps(rows).encode()))


def catalog(raw, sqlx):
    rows = {}
    for line in raw.splitlines():
        *path, facts = ledger.decode(line)
        key = tuple(path)
        ledger.require(len(path) == len(schema.KEY) and key not in rows and isinstance(facts, dict),
                       "ambiguous catalog entry")
        rows[key] = facts
    ledger.require((("table", "public", "_sqlx_migrations", "") in rows) is sqlx["present"],
                   "SQLx table and history disagree")
    data = json.dumps(sorted(rows.items()), sort_keys=True, separators=(",", ":")).encode()
    return dict(catalog_entries=len(rows), catalog_sha256=ledger.digest(data), sqlx=sqlx,
                postgres=rows[("database", "", "", "")]["version"],
                project_id=rows[("column", "public", "projects", "id")]["type"]), rows


def prepare(comparison):
    ledger.require(comparison["sql_shapes"] == schema.PROBES, "query set changed")
    results = comparison["read_only_prepare"]
    ledger.fields(results, ("ce", "rust"))
    failures = {}
    for side, probes in results.items():
        ledger.fields(probes, schema.PROBES)
        for key, status in probes.items():
            if status == "prepared":
                continue
            ledger.require(key.startswith("B." if side == "ce" else "C.")
                           and re.fullmatch("[0-9A-Z]{5}", status), "invalid native or shared control")
            failures[key] = status
    return failures


def check_readback(attempt, plan):
    observed = {kind: values.copy() for kind, values in plan.items()}
    changes = attempt["data_after"]["changes"]
    ledger.fields(changes, plan)
    for kind, entries in changes.items():
        ledger.require(isinstance(entries, dict) and entries.keys() <= plan[kind].keys(), "unknown CE storage")
        for key, value in entries.items():
            if value is None:
                ledger.require(attempt["catalog_changed"] is True, "missing relation without catalog drift")
            elif kind == "tables":
                ledger.require(type(value) is int and value > 0, "invalid row count")
            else:
                ledger.hexadecimal(value)
            observed[kind][key] = value
    ledger.require(ledger.encode(attempt["data_before"]) == ledger.encode(direct_b.data_summary(plan, plan))
                   and ledger.encode(attempt["data_after"]) == ledger.encode(direct_b.data_summary(plan, observed))
                   and attempt["counts_changed"] is bool(changes["tables"]), "inconsistent data readback")


def check_interval(record, *, ready):
    elapsed, read = record.get("startup_ns"), record["first_read_ns"]
    ledger.require(type(elapsed) is int and 0 < elapsed < 2**63
                   and record["listener"] is ready and record["first_write_ns"] is None,
                   "invalid startup observation")
    if ready:
        ledger.require(type(read) is int and 0 < read <= elapsed
                       and "failure" not in record and "exit" not in record, "inconsistent empty-list read")
    else:
        ledger.require(type(record["exit"]) is int and read is None, "conflicting refusal evidence")


def startup_check(report, ce, rust, plan):
    control, attempts = report["control"], report["attempts"]
    origin = report["source"]
    ledger.require(ce["postgres"] == rust["postgres"]
                   and report["profile"] == direct_b.PROFILE
                   and report["phase_b"] == "not_exercised"
                   and report["blocked"] == dict.fromkeys(direct_b.STEPS, "no_populated_checkpoint")
                   and ledger.encode(origin) == ledger.encode(report["source_after"])
                   and ledger.encode(origin["schema"]) == ledger.encode(ce)
                   and ledger.encode(origin["data"]) == ledger.encode(direct_b.data_summary(plan, plan))
                   and ledger.encode(control["after"]) == ledger.encode(rust)
                   and control["before"]["project_id"] is None
                   and control["before"]["postgres"] == rust["postgres"]
                   and ledger.encode(control["before"]["sqlx"]) == ledger.encode(ce["sqlx"]),
                   "source or native control mismatch")
    check_interval(control, ready=True)
    outcome, issue, code = direct_b.verdict(control, attempts, report["source_unchanged"])
    ledger.require(code in (0, 1) and outcome == report["outcome"] and issue == report["issue_249"]
                   and type(report["exit"]) is int and report["exit"] == code,
                   "inconclusive or inconsistent startup")
    for attempt in attempts:
        check_readback(attempt, plan)
        check_interval(attempt, ready=code == 0)
        ledger.require(ledger.encode(attempt["before"]) == ledger.encode(ce)
                       and attempt["catalog_changed"] is (ledger.encode(attempt["after"]) != ledger.encode(ce))
                       and type(attempt["repository_changed"]) is bool, "receiver or change flag mismatch")
        if code == 1:
            failure = attempt["failure"]
            if failure["category"] == "incompatible_project_id":
                ledger.require(failure == dict(stage="schema_prepare", category="incompatible_project_id",
                               relation="projects", column="id", observed=ce["project_id"],
                               required=rust["project_id"], sqlstate=None)
                               and ce["project_id"] != rust["project_id"], "wrong type diagnosis")
    return outcome, code


def check(args):
    raw = evidence(args.d02, args.d03, args.receipt)
    comparison, startup = (ledger.decode(raw[n]) for n in ("comparison.json", "direct_b.json"))
    ledger.hexadecimal(args.candidate, 40)
    tree = schema.git(schema.ROOT, "rev-parse", args.candidate + ":migrations").decode().strip()
    bind(comparison, startup, args.candidate, args.binary_sha256, tree)
    _, rails, expected = schema.sources(args.ce_source, args.candidate)
    applied = history(ledger.decode(raw["migrations.json"]), expected, rails)
    ce, rows = catalog(raw["ce.jsonl"], dict(present=False, rows=0, success=0, sha256=None))
    rust, _ = catalog(raw["rust.jsonl"], applied)
    mismatches = prepare(comparison)
    outcome, code = startup_check(startup, ce, rust, direct_b.data_plan(rows))
    type_refusal = (code == 1 and startup["attempts"][0]["failure"]["category"]
                    == "incompatible_project_id")
    attempts = [dict(target=item["target"], state=item["state"], startup_ns=item["startup_ns"],
                     empty_list_read_ns=item["first_read_ns"])
                for item in (startup["control"], *startup["attempts"])]
    return dict(kind="empty_schema_crosscheck", receipt=args.receipt, candidate=args.candidate,
                binary_sha256=args.binary_sha256, ce=schema.CE, migration_tree=tree, source_end=max(expected),
                sqlx_rows=applied["rows"], postgres=ce["postgres"], prepare_failures=mismatches,
                probe_count_per_engine=len(schema.PROBES), outcome=outcome, exit=code,
                project_id_types=dict(ce=ce["project_id"], rust=rust["project_id"]),
                project_id_guard_refusal=type_refusal, profile=startup["profile"], driver=startup["metadata"]["driver"],
                blocked=len(startup["blocked"]), attempts=attempts, ready=code == 0,
                phase_b="not_exercised", behavioral_passes=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ce-source", "d02", "d03"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("candidate", "binary-sha256", "receipt"):
        parser.add_argument("--" + name, required=True)
    try:
        report = check(parser.parse_args())
    except (snapshot.CheckpointError, subprocess.SubprocessError, OSError, TypeError,
            KeyError, IndexError, ValueError):
        print('{"kind":"empty_schema_crosscheck","error":"inconclusive_input"}')
        return 2
    print(ledger.encode(report).decode().rstrip())
    return report["exit"]


if __name__ == "__main__":
    raise SystemExit(main())
