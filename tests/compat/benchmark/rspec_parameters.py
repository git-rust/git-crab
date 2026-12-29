"""Reconcile CE QA where tables with locked IDs and optional native RSpec discovery."""

import argparse
from collections import Counter
import hashlib
import os
from pathlib import Path
import subprocess
import tarfile

import ce_sources
import coverage_audit
import ledger
import rspec

PARSER = Path(__file__).with_suffix(".rb")
SPECS = "qa/qa/specs/features/"


def extract(repo, plan):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], repo, None, "pinned CE")

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE
                   and ledger.digest(git("cat-file", "blob", ledger.CE + ":qa/Gemfile.lock")) == rspec.GEMS,
                   "changed CE or QA dependency lock")
    entries = {}
    for line in git("ls-tree", "-r", ledger.CE, SPECS).decode().splitlines():
        details, path = line.split("\t")
        if path.endswith("_spec.rb"):
            entries[path] = details.split()[2]
    ledger.require(all(entries.get(row["ce_source"].split("#")[0]) == row["ce_blob"] for row in plan.values()),
                   "changed QA declarations")
    matches = git("grep", "-l", "-F", "with_them", ledger.CE, "--", SPECS).decode().splitlines()
    paths = [line.removeprefix(ledger.CE + ":") for line in matches]
    tables = {path: entries[path] for path in paths}
    ledger.require(len(tables) == 6, "changed parameterized QA files")
    inputs = {}
    for path, data in ce_sources.blobs(repo, tables):
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        ledger.require(blob == tables[path], "changed table source")
        inputs[path] = data.decode()
    parsed = subprocess.run(["ruby", "--disable-gems", PARSER], input=ledger.encode(inputs),
                            env={"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8"},
                            capture_output=True, timeout=30, check=True)
    return ledger.decode(parsed.stdout), tables


def discovery(row, item, path, blob, names):
    ledger.require(row["result"] == "not_run" and row["selection"] in rspec.SELECTIONS
                   and row["family"] == "browser_ui" and not row["included"]
                   and row["declaration_blob"] == row["definition_blob"] == blob
                   and row["definition"] == f'{path}#L{item["line"]}'
                   and row["expectation"].endswith(" " + item["title"]), "wrong native example")
    labels = [name for name in names if f" {name} " in f' {row["expectation"]} ']
    ledger.require(labels == ([item["dataset"]["name"]] if item["dataset"] else []), "wrong native dataset")
    return {key: row[key] for key in ("selection", "expectation", "category", "tags", "flags")}


def reconcile(parsed, blobs, plan, native):
    ledger.require(parsed.keys() == blobs.keys(), "missing table")
    observed = None
    if native is not None:
        observed = ledger.unique((row["id"], row) for row in native)
        ledger.require(observed.keys() == plan.keys(), "incomplete RSpec discovery")
    rows = {}
    for path, items in parsed.items():
        names = [item["dataset"]["name"] for item in items if item["dataset"] is not None]
        ledger.require(names and all(isinstance(s, str) and s.strip() for s in names)
                       and len(names) == len(set(names)), "ambiguous dataset names")
        for item in items:
            key = f'./{path[3:]}[{item["scoped_id"]}]'
            ledger.require(key in plan and key not in rows, "unknown or repeated example")
            row = plan[key]
            ledger.require(row["suite"] == "T01" and row["ce_blob"] == blobs[path]
                           and row["ce_source"] == path + "#L1" and row["disposition"] == "required"
                           and row["exclusion"] is None and row["required_legs"] == list(ledger.LEGS),
                           "wrong T01 binding")
            info = None if observed is None else discovery(observed[key], item, path, blobs[path], names)
            rows[key] = dict(definition=f'{path}#L{item["line"]}', blob=blobs[path], title=item["title"],
                             dataset=item["dataset"], native=info, result="not_run")
    ledger.require(rows.keys() == {key for key, row in plan.items() if row["ce_source"].split("#")[0] in blobs},
                   "missing source example")
    return rows


def run(args):
    ledger.require(not (args.scope / "inventory.jsonl").is_symlink() and not args.out.is_symlink()
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid paths")
    scope = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    lock, plan = rspec.read_plan(args.scope)
    ledger.require(ledger.encode(lock) == ledger.encode(scope), "scope changed during replay")
    parsed, blobs = extract(args.ce_source, plan)
    native = runner = None
    if args.native:
        ledger.require(parsed["ruby"] == rspec.RUBY, "pinned QA Ruby unavailable")
        native, controls = rspec.discover(args.ce_source, plan, args.tag)
        runner = dict(bundler=rspec.BUNDLER, seed=20261, families=rspec.totals(native),
                      controls_sha256=ledger.digest(ledger.encode(controls)),
                      catalog_sha256=ledger.digest(ledger.encode(native)))
    rows = reconcile(parsed["files"], blobs, plan, native)
    counts = Counter(row["dataset"]["syntax"] if row["dataset"] else "standalone" for row in rows.values())
    ledger.require(counts == {"hash": 12, "pipe": 4, "standalone": 1}, "parameter expansion drift")
    ready = None if not args.native else sum(row["dataset"] is not None and row["native"]["selection"] == "ready"
                                             for row in rows.values())
    report = dict(version=1, mode="native_discovery" if args.native else "source_only",
                  ce_sha=ledger.CE, scope_sha256=args.scope_receipt, plan_sha256=lock["plan_sha256"],
                  scope_approved=lock["approved"], gitcrab_sha=scope["gitcrab_sha"],
                  gems_sha256=rspec.GEMS, parser_sha256=ledger.digest(PARSER.read_bytes()),
                  ruby=parsed["ruby"], prism=parsed["prism"], tag=args.tag, runner=runner, ready_datasets=ready,
                  counts=counts, examples=rows, product_attempts=0, behavioral_passes=0,
                  blocked_legs=list(ledger.LEGS), pair_verified=False)
    raw = ledger.encode(report)
    if args.mode == "write":
        with args.out.open("xb") as target:
            target.write(raw)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == raw, "report changed")
    return dict(mode=report["mode"], counts=counts, ready_datasets=ready, receipt=ledger.digest(raw))


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--scope-receipt", required=True)
    cli.add_argument("--native", action="store_true")
    cli.add_argument("--tag")
    args = cli.parse_args()
    if args.tag is not None and not args.native:
        cli.error("--tag requires --native")
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = run(args)
    except (ValueError, OSError, TypeError, KeyError, IndexError, tarfile.TarError, subprocess.SubprocessError):
        hint = "blocked QA tables, check source pins, Ruby with Prism and report"
        if args.native:
            hint += f". Native QA requires Ruby {rspec.RUBY}, Bundler {rspec.BUNDLER} and the locked QA bundle"
        cli.error(hint)
    print(ledger.encode(result).decode().strip())
    return int(result["ready_datasets"] == 0)


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
