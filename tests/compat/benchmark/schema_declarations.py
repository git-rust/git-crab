"""Cross-reference pinned F01 declarations and Rails sources with retained D02 catalogs."""
import argparse
from collections import Counter
import os
from pathlib import Path
import re
import subprocess

import ce_sources
import inventory
import ledger
import reverse_inventory
import schema
import schema_receiver
import snapshot
import ui_bindings

STRUCTURE = "db/structure.sql"
KINDS = {"table", "sequence", "view", "index", "trigger", "function"}


def catalog(raw):
    result = {}
    for line in raw.splitlines():
        row = ledger.decode(line)
        ledger.require(isinstance(row, list) and len(row) == len(schema.KEY) + 1 and isinstance(row[-1], dict)
                       and all(isinstance(part, str) for part in row[:-1]), "bad catalog entry")
        key = tuple(row[:-1])
        ledger.require(key not in result, "duplicate catalog identity")
        result[key] = row[-1]
    return result


def reconcile(ce, rust, comparison):
    for name, result in schema.compare(ce, rust).items():
        ledger.require(ledger.encode(comparison[name]) == ledger.encode(result), "stale D02 projections")


def anchors(rows):
    selected = {}
    for row in rows:
        if row["kind"] != "ce_ddl":
            continue
        key = row["id"]
        match = re.fullmatch(r"db/structure\.sql#L([1-9][0-9]*)", row["ce_source"])
        ledger.require(match and key not in selected and row["domain"] == "D02" and row["suite"] == "T05",
                       "ambiguous DDL anchor")
        selected[key] = int(match[1])
    return selected


def qualified(name):
    parts = name.split(".")
    ledger.require(len(parts) in (1, 2) and all(re.fullmatch(r"[a-z_][a-z_0-9]*", p) for p in parts),
                   "unsupported CE identifier")
    return (parts[0] if len(parts) == 2 else "public", parts[-1])


def identity(line):
    # This grammar is only for the digest-pinned 19.6.2 pg_dump. Never execute it.
    kind, name = ce_sources.SQL.match(line).groups()
    kind = kind.lower()
    ledger.require(kind in KINDS, "unknown declaration")
    if kind in ("table", "view", "sequence"):
        namespace, relation = qualified(name)
        return kind, namespace, relation, ""
    if kind == "function":
        match = re.match(r"CREATE FUNCTION ([^(]+)(\([^()]*\)) RETURNS ", line)
        ledger.require(match, "unsupported function signature")
        namespace, function = qualified(match[1])
        return kind, namespace, "", function + match[2]
    parent = re.search(r" ON (?:ONLY )?(\S+)", line)
    ledger.require(parent and re.fullmatch(r'(?:[a-z_][a-z_0-9]*|"[a-zA-Z_][a-zA-Z_0-9]*")', name),
                   "unsupported index or trigger")
    namespace, relation = qualified(parent[1])
    return kind, namespace, relation, name.strip('"')


def declarations(raw):
    lines = raw.decode().splitlines()
    occurrences, seen, result = Counter(), set(), {}
    for category, symbol, line in ce_sources.declarations(STRUCTURE, raw):
        occurrences[symbol] += 1
        key = f"{STRUCTURE}#{symbol}@{occurrences[symbol]}"
        text = lines[line-1]
        physical = identity(text)
        ledger.require(category == "ddl" and physical not in seen, "duplicate DDL identity")
        seen.add(physical)
        result[key] = dict(line=line, catalog_key=physical, unique=text.startswith("CREATE UNIQUE INDEX "))
    return result


def generated(catalogs, explicit):
    counts = Counter()
    for key, facts in catalogs.items():
        kind, namespace, relation, name = key
        if key in explicit or kind not in KINDS:
            continue
        if kind == "index":
            constraint = catalogs.get(("constraint", namespace, relation, name), {})
            role = constraint.get("type")
            ledger.require(role in ("p", "u", "x") and facts["primary"] is (role == "p")
                           and facts["unique"] is (role in ("p", "u")), "unbound constraint index")
            counts["constraint_indexes"] += 1
        elif kind == "trigger":
            table = catalogs[("table", namespace, relation, "")]
            parents = table.get("parents")
            ledger.require(table["partition"] is True and isinstance(parents, list) and len(parents) == 1
                           and ("trigger", *qualified(parents[0]), name) in explicit,
                           "unbound child trigger")
            parent_ns, parent_table = qualified(parents[0])
            parent = catalogs[("trigger", parent_ns, parent_table, name)]
            clause = f" ON {namespace}.{relation} "
            definition = facts["definition"]
            ledger.require(definition.count(clause) == 1 and parent["enabled"] == facts["enabled"]
                           and definition.replace(clause, f" ON {parent_ns}.{parent_table} ") == parent["definition"],
                           "different child trigger")
            counts["partition_triggers"] += 1
        else:
            raise ValueError("unaccounted physical object")
    return dict(counts)


def columns(rows):
    by_relation = {}
    for (kind, namespace, relation, name), facts in rows.items():
        if kind in ("column", "view_column"):
            parent = "table" if kind == "column" else "view"
            key = parent, namespace, relation, ""
            ledger.require(key in rows, "orphan catalog column")
            by_relation.setdefault(key, {})[name] = facts
    return by_relation


def projection(key, rows, children):
    if key not in rows:
        return None
    return ledger.digest(ledger.encode([rows[key], children.get(key, {})]))


def field_diff(left, right):
    counts = Counter()
    for name in left.keys() | right.keys():
        if name not in left or name not in right:
            counts["ce_only" if name in left else "rust_only"] += 1
        else:
            counts["same_projection" if ledger.encode(left[name]) == ledger.encode(right[name]) else "changed"] += 1
    return dict(counts)


def link(rows, sources, ce, rust):
    ledger.require(rows and rows == {k: v["line"] for k, v in sources.items()}, "incomplete DDL scope")
    records, explicit = [], set()
    left, right = columns(ce), columns(rust)
    for identifier, source in sources.items():
        key = source["catalog_key"]
        ledger.require(key in ce and key not in explicit, "unresolved physical identity")
        explicit.add(key)
        if key[0] == "index":
            ledger.require(ce[key]["unique"] is source["unique"], "uniqueness mismatch")
        expected, observed = projection(key, ce, left), projection(key, rust, right)
        status = "ce_only" if observed is None else "same_projection" if expected == observed else "changed"
        record = dict(id=identifier, source=f"{STRUCTURE}#L{source['line']}", catalog_key=key,
                      ce_sha256=expected, native_sha256=observed, status=status)
        if key[0] in ("table", "view"):
            record["columns"] = field_diff(left.get(key, {}), right.get(key, {}))
            record["same_object_metadata"] = key in rust and ledger.encode(ce[key]) == ledger.encode(rust[key])
        records.append(record)
    return records, generated(ce, explicit)


def source_files(repo, rows, rails):
    # The other three structure files in FOSS are Git links, not independent DDL.
    root = schema.git(repo, "ls-tree", "-r", schema.CE, "--", *ce_sources.STRUCTURES,
                      "db/migrate", "db/post_migrate").decode().splitlines()
    files = {}
    for entry in root:
        mode, kind, oid, path = entry.split(maxsplit=3)
        alias = path in ce_sources.STRUCTURES and path != STRUCTURE
        ledger.require(kind == "blob" and mode == ("120000" if alias else "100644"), "DDL tree changed")
        if alias:
            ledger.require(schema.git(repo, "cat-file", "blob", oid) == b"structure.sql", "unexpected alias")
        files[path] = oid
    expected = {path: ("ce_"+ce_sources.family(path), oid) for path, oid in files.items()}
    found = {}
    for row in rows:
        if row["kind"] == "ce_ddl":
            continue
        path = row["id"]
        ledger.require(row["domain"] == "D02" and row["suite"] == "T05" and row["ce_source"] == path+"#L1"
                       and path not in found, "ambiguous source identity")
        found[path] = (row["kind"], row["ce_blob"])
    ledger.require(found == expected and set(ce_sources.STRUCTURES) <= files.keys(), "changed source inventory")
    ledger.require({r["source"] for r in rails.values()} == {p for p in files if p.endswith(".rb")},
                   "inconsistent Rails sources")
    return [dict(id=r["source"], git_blob=files[r["source"]], version=v, source_sha256=r["sha256"],
                 version_sha256=r["marker"]) for v, r in sorted(rails.items())]


def scope_rows(root, receipt):
    raw = ledger.read_file(root, "scope.lock.json")
    ledger.require(not root.is_symlink() and ledger.digest(raw) == receipt, "untrusted scope")
    lock = ledger.decode(raw)
    kinds = ("ce_ddl", "ce_structure", "ce_migration", "ce_post_migration")
    rows = [r for r in inventory.previous(root) if r["kind"] in kinds]
    ledger.require(Counter(r["kind"] for r in rows) == {k: lock["counts"][k] for k in kinds}
                   and ledger.read_file(root, "scope.lock.json") == raw, "scope changed")
    return lock, rows


def run(args):
    targets = (args.scope, args.d02, args.ce_source, ledger.ROOT)
    ledger.require(not args.out.is_symlink() and all(not args.out.resolve().is_relative_to(p.resolve())
                                                    for p in targets), "invalid report destination")
    raw = reverse_inventory.evidence(args.d02, args.receipt)
    comparison = ledger.decode(raw["comparison.json"])
    meta = comparison["metadata"]
    reverse_inventory.bind(args, meta)
    source, rails, expected = schema.sources(args.ce_source, args.candidate)
    history = schema_receiver.history(ledger.decode(raw["migrations.json"]), expected, rails)
    ce_raw = ledger.read_file(args.d02, "ce.jsonl")
    ledger.require(ledger.digest(ce_raw) == args.ce_catalog_sha256, "untrusted CE catalog")
    ce, rust = catalog(ce_raw), catalog(raw["rust.jsonl"])
    reconcile(ce, rust, comparison)
    lock, rows = scope_rows(args.scope, args.scope_receipt)
    migrations = source_files(args.ce_source, rows, rails)
    declarations_by_id = declarations(source)
    links, extras = link(anchors(rows), declarations_by_id, ce, rust)
    files = {"objects.jsonl": b"".join(map(ledger.encode, links)),
             "rails.jsonl": b"".join(map(ledger.encode, migrations))}
    report = dict(ce_sha=schema.CE, scope_receipt=args.scope_receipt, plan_sha256=lock["plan_sha256"],
                  d02_receipt=args.receipt, catalog_sha256=args.ce_catalog_sha256,
                  candidate=args.candidate, binary_sha256=args.binary_sha256, d02_driver=meta["driver"],
                  declarations=len(links), by_kind=Counter(r["catalog_key"][0] for r in links),
                  projections=Counter(r["status"] for r in links), generated=extras,
                  changed_columns_only=sum(item.get("same_object_metadata", False) and item["status"] == "changed"
                                           for item in links),
                  rails_sources=len(migrations), deployed_rails_state="unknown", sqlx=history,
                  behavioral_passes=0, approved=False, files={k: ledger.digest(v) for k, v in files.items()})
    files["summary.json"] = ledger.encode(report)
    ui_bindings.publish(args.out, files, args.mode)
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "ce-source", "d02", "out"):
        cli.add_argument("--"+name, type=Path, required=True)
    for name in ("scope-receipt", "receipt", "ce-catalog-sha256", "candidate", "binary-sha256"):
        cli.add_argument("--"+name, required=True)
    try:
        report = run(cli.parse_args(argv))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, snapshot.CheckpointError,
            RecursionError, subprocess.SubprocessError):
        print('{"approved":false,"error":"inconsistent_schema_evidence"}')
        return 2
    print(ledger.encode(report).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
