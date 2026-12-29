"""Reconcile the E8 reverse gate with the D02 SQLx history and affected catalog objects."""
import argparse
from pathlib import Path
import subprocess

import conversion
import ledger
import schema
import snapshot

FILES = ("comparison.json", "migrations.json", "rust.jsonl")
REVIEW_SHA256 = "7127e67fbd95e088fe21a594bfcbb1cf7c902a437fe1f7c805592e97cc343d25"
LIMIT = 320


def review():
    raw = ledger.read_file(schema.HERE, "reverse_inventory.jsonl")
    ledger.require(ledger.digest(raw) == REVIEW_SHA256, "review changed")
    return [ledger.decode(line) for line in raw.splitlines()]


def evidence(directory, receipt):
    ledger.hexadecimal(receipt)
    ledger.require(not directory.is_symlink(), "indirect D02 directory")
    raw = {name: ledger.read_file(directory, name) for name in FILES}
    manifest = "".join(f"{ledger.digest(data)}  {name}\n" for name, data in raw.items())
    ledger.require(ledger.digest(manifest.encode()) == receipt, "D02 receipt changed")
    return raw


def catalog(raw):
    keys = set()
    for line in raw.splitlines():
        row = ledger.decode(line)
        ledger.require(isinstance(row, list) and len(row) == len(schema.KEY) + 1
                       and isinstance(row[-1], dict) and all(isinstance(s, str) for s in row[:-1]),
                       "invalid catalog entry")
        key = tuple(row[:-1])
        ledger.require(key not in keys, "duplicate catalog key")
        keys.add(key)
    ledger.require(("table", "public", "_sqlx_migrations", "") in keys, "missing SQLx history table")
    return keys


def inspect(expected, archive, rails, keys, supported):
    ledger.require(archive["rails_source"] == rails and archive["sqlx_expected"] ==
                   {str(n): item for n, item in expected.items()}, "D02 source mismatch")
    history = conversion.history(expected, archive["sqlx_applied"])
    ledger.require(history["valid"] and archive["sqlx_errors"] == [], "invalid SQLx history")
    end = max(expected)
    impact = [row for row in review() if row["version"] <= end]
    versions = sorted(n for n in expected if n > LIMIT)
    ledger.require(versions == [row["version"] for row in impact], "unreviewed SQLx sequence")
    ledger.require(supported is (not impact), "E8 gate and reviewed range disagree")
    for item in impact:
        ledger.require(expected[item["version"]] == dict(source=item["source"], sha384=item["sha384"]),
                       "changed migration source")
        ledger.require(item["objects"] and all((kind, "public", relation, name) in keys
                       for _, kind, relation, name in item["objects"]), "missing affected object")
    return dict(sqlx_rows=history["rows"], source_end=end, reviewed_limit=LIMIT,
                first_unsupported=versions[0] if versions else None,
                without_file=[n for n in range(LIMIT + 1, end + 1) if n not in expected],
                impact=impact, object_count=sum(len(item["objects"]) for item in impact),
                candidate_schema=supported, checkpoint="not_checked", behavioral_passes=0,
                execution=dict.fromkeys(conversion.PHASES, "not_run"))


def bind(args, meta):
    ledger.hexadecimal(args.candidate, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.hexadecimal(meta["driver"], 40)
    files = ("schema.py", "schema_inventory.sql", "snapshot.py")
    tree = schema.git(schema.ROOT, "rev-parse", args.candidate + ":migrations").decode().strip()
    ledger.require(meta["candidate"] == args.candidate and meta["binary_sha256"] == args.binary_sha256
                   and meta["migrations_tree"] == tree and meta["driver_clean"] is True
                   and meta["ce"] == schema.CE and meta["structure_sha256"] == schema.STRUCTURE
                   and meta["version"] == "19.6.2"
                   and meta["driver_files"] == {p: ledger.digest((schema.HERE / p).read_bytes()) for p in files},
                   "mixed D02 input or driver drift")
    for name in files:
        path = (schema.HERE / name).relative_to(schema.ROOT)
        blob = schema.git(schema.ROOT, "cat-file", "blob", f"{meta['driver']}:{path}")
        ledger.require(ledger.digest(blob) == meta["driver_files"][name], "wrong D02 driver")
    return tree


def check(args):
    raw = evidence(args.d02, args.receipt)
    meta = ledger.decode(raw["comparison.json"])["metadata"]
    tree = bind(args, meta)
    conversion.verify_drivers(args.candidate)
    _, rails, expected = schema.sources(args.ce_source, args.candidate)
    supported = conversion.gate("candidate", args.candidate)
    result = inspect(expected, ledger.decode(raw["migrations.json"]), rails, catalog(raw["rust.jsonl"]), supported)
    return dict(kind="reverse_inventory", ce=schema.CE, candidate=args.candidate, binary_sha256=args.binary_sha256,
                migrations_tree=tree, d02_driver=meta["driver"], d02_receipt=args.receipt,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), review_sha256=REVIEW_SHA256,
                gate_sha256=conversion.GATES["reverse/schema.sh"], **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "d02"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("candidate", "binary-sha256", "receipt"):
        parser.add_argument("--" + name, required=True)
    try:
        report = check(parser.parse_args())
    except (snapshot.CheckpointError, subprocess.SubprocessError, OSError, TypeError, KeyError, ValueError):
        print('{"kind":"reverse_inventory","error":"inconclusive_input"}')
        return 2
    print(ledger.encode(report).decode().rstrip())
    return int(not report["candidate_schema"])


if __name__ == "__main__":
    raise SystemExit(main())
