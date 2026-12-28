"""Rebuild the R01 HTTP diagnostics before applying an independently pinned failure review."""

import argparse
import os
from pathlib import Path

import ingest
import ledger
import publication
import report_details

COMPONENTS = ("product", "client", "harness", "environment")
CAUSES = ("contract", "authorization", "schema", "identity", "ordering", "side_effect",
          "fixture", "configuration", "timeout", "network", "startup", "resource", "storage")
# Never copy raw database or application errors into public output.
CLASSES = ("23502", "23503", "23505", "23514", "40001", "40P01", "42P01", "42703", "42804",
           "ActiveRecord::RecordNotFound", "ActiveRecord::RecordInvalid", "ActiveRecord::StatementInvalid",
           "ActiveRecord::RecordNotUnique", "ActiveRecord::InvalidForeignKey", "ActiveRecord::PendingMigrationError")
EMPTY = dict(component=None, cause=None, error_class=None, issue=None)
COLUMNS = ("id", "group", *EMPTY, *report_details.COLUMNS)


def template(receipt, lock, details):
    entries = []
    for row in details:
        record = dict(zip(report_details.COLUMNS, row, strict=True))
        key = report_details.alias([receipt, lock, record])
        entries.append(dict(id=key, selector=record["selector"], parent=None, **EMPTY))
    ledger.require(len({r["id"] for r in entries}) == len(entries), "indistinguishable diagnostic rows")
    return dict(version=1, receipt=receipt, lock=lock, rows=entries)


def validate(review, original):
    ledger.fields(review, original)
    for key in ("version", "receipt", "lock"):
        ledger.require(ledger.encode(review[key]) == ledger.encode(original[key]), "stale review")
    rows = review["rows"]
    ledger.require(isinstance(rows, list) and len(rows) == len(original["rows"]), "incomplete review")
    index = {}
    for expected, item in zip(original["rows"], rows, strict=True):
        ledger.fields(item, expected)
        ledger.require(item["id"] == expected["id"] and item["selector"] == expected["selector"],
                       "wrong or repeated diagnostic")
        index[item["id"]] = item
        classification = {name: item[name] for name in EMPTY}
        if item["parent"] is not None or classification == EMPTY:
            ledger.require(classification == EMPTY, "a cascade inherits its root diagnosis")
            continue
        ledger.require(item["component"] in COMPONENTS and item["cause"] in CAUSES, "unreviewed diagnosis")
        issue = item["issue"]
        ledger.require(issue is None or (type(issue) is int and 0 < issue < 2**31), "wrong issue number")
        ledger.require(item["error_class"] is None or item["error_class"] in CLASSES, "unexpected class")
    for item in rows:
        parent = item["parent"]
        if parent is not None:
            ledger.require(isinstance(parent, str) and parent in index and index[parent]["parent"] is None
                           and index[parent]["component"] is not None, "invalid cascade root")
    return index


def render(original, details, review, receipt):
    index = validate(review, original)
    rows, groups = [], {}
    for spec, raw in zip(index.values(), details, strict=True):
        key = spec["id"]
        root = spec["parent"] or key
        groups.setdefault(root, []).append(key)
        row = dict(zip(report_details.COLUMNS, raw, strict=True))
        row.update(id=key, group=root, **{name: index[root][name] for name in EMPTY})
        rows.append(row)
    result = dict(version=1, receipt=original["receipt"], lock=original["lock"], review_receipt=receipt,
                  groups=[dict(root=k, members=v) for k, v in groups.items()], rows=rows,
                  unclassified=sum(r["component"] is None for r in rows), release=False)
    return {"triage.json": ledger.encode(result),
            "triage.csv": publication.table(COLUMNS, ([row[k] for k in COLUMNS] for row in rows))}


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("template", "write", "verify"))
    for name in ("ledger", "scope", "rules", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--receipt", required=True)
    cli.add_argument("--lock", required=True)
    cli.add_argument("--review", type=Path)
    cli.add_argument("--review-receipt")
    args = cli.parse_args(argv)
    try:
        _, report, _, details = publication.audited(args.ledger, args.receipt, args.scope,
                                                     ingest.read(args.rules), args.lock)
        original = template(args.receipt, args.lock, details)
        ledger.require(not args.out.is_symlink() and not any(args.out.resolve().is_relative_to(root.resolve())
                       for root in (ledger.ROOT, args.ledger, args.scope)), "use a fresh private destination")
        if args.mode == "template":
            ledger.require(args.review is None and args.review_receipt is None, "unexpected review")
            with args.out.open("xb") as stream:
                stream.write(ledger.encode(original))
            return 0
        ledger.require(args.review is not None, "missing annotations")
        raw = ledger.read_file(args.review.parent, args.review.name)
        ledger.require(ledger.digest(raw) == args.review_receipt, "changed review")
        files = render(original, details, ledger.decode(raw), args.review_receipt)
        if args.mode == "write":
            args.out.mkdir(mode=0o700)
            for name, content in files.items():
                with (args.out / name).open("xb") as target:
                    target.write(content)
        publication.check(args.out, files)
        data = ledger.decode(files["triage.json"])
        print(ledger.encode(dict(rows=len(details), groups=len(data["groups"]),
                                 unclassified=data["unclassified"], release=False)).decode().strip())
        return 0 if report["decisions"]["compatibility"] else 1
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        print('{"verified":false,"release":false}')
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
