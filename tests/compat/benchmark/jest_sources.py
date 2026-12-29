"""T01. Account for the pinned frontend test sources without executing their code."""
import argparse
from collections import Counter
import os
from pathlib import Path
import re
import subprocess

import ce_sources
import inventory
import ledger

TREE = "0c60d91116ebc91f9c93ae14931d752dea4cb2d5e04ea8968063490fcb107f72"
SETUP = {
    ".nvmrc": "f9e7451e77154a175f7247041a35d1b08d85f8c2",
    "jest.config.base.js": "43c170532ed49d0eee3f368aa6fe645b64c56c18",
    "jest.config.js": "c65809dc1f612acdfd39c622421184d190ab2831",
    "package.json": "e3be7db371c1a8e485a1236d61e161863d169e83",
    "yarn.lock": "66bda888fe584478f34f620ae6d9280045dac6cb",
}
PROJECTION = "4e3fa42c411b034851f7637b5830f3e37c2a7297c7bc1fb80a00b00754e8e677"
DRIVER = Path(__file__).with_name("jest_declarations.cjs")
PARSER = "6969920ae0610df927b6b3e675d1309372c268e36d391652af8e3e0183cbe8f8"


def selected(path):
    # jest.config.base.js:109, with the FOSS root passed by jest.config.js.
    return path.startswith("spec/frontend/") and path.endswith(("_spec.js", ".spec.js"))


def entries(raw):
    result = {}
    for line in raw.decode().splitlines():
        details, path = line.split("\t", 1)
        mode, kind, blob = details.split()
        ledger.require(mode == "100644" and kind == "blob" and path not in result, "indirect or duplicate file")
        ledger.hexadecimal(blob, 40)
        result[path] = blob
    return result


def checkout(repo):
    def git(*args):
        return subprocess.check_output([*ce_sources.git(repo), "--no-replace-objects", *args], timeout=30)

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE, "unexpected CE revision")
    ledger.require(entries(git("ls-tree", ledger.CE, "--", *SETUP)) == SETUP, "unexpected Jest configuration")
    raw = git("ls-tree", "-r", ledger.CE, "--", "spec/frontend")
    ledger.require(ledger.digest(raw) == TREE, "changed frontend tree")
    return entries(raw)


def match(rows, files):
    seen = set()
    for row in rows:
        if row["kind"] != "ce_jest":
            continue
        path = row["id"]
        ledger.require(path in files and path not in seen and row["suite"] == "T01"
                       and row["ce_blob"] == files[path] and row["ce_source"] == path+"#L1",
                       "different frontend anchor")
        seen.add(path)
    ledger.require(seen == files.keys() and seen, "incomplete frontend coverage")


def position(raw):
    ledger.require(isinstance(raw, list) and len(raw) == 2 and all(type(n) is int and n > 0 for n in raw),
                   "invalid location")
    return tuple(raw)


def declarations(sites, counts, selection):
    suites = {}
    previous = (0, 0)
    tests = 0
    for site in sites:
        ledger.fields(site, ("at", "kind", "parents", "callee", "selection", "table", "dynamic", "shadow"))
        at = position(site["at"])
        ledger.require(at > previous, "duplicate or unordered call")
        previous = at
        lineage = []
        for parent in site["parents"]:
            key = position(parent)
            ledger.require(suites.get(key) == lineage, "unresolved parent")
            lineage.append(key)
        name = site["callee"]
        ledger.require(re.fullmatch(r"(?:[xf]?describe|[xf]?it|x?test)(?:\.(?:only|skip|todo|each|concurrent|failing))*",
                                    name), "unexpected Jest callee")
        suite = name.split(".")[0].endswith("describe")
        ledger.require(site["kind"] == ("suite" if suite else "test") and type(site["dynamic"]) is bool
                       and type(site["shadow"]) is bool and (not site["shadow"] or site["dynamic"])
                       and site["selection"] in ("default", "only", "skip", "todo"), "invalid declaration")
        table = site["table"]
        if ".each" in name:
            ledger.require((type(table) is int and table >= 0) or table in ("tagged", "computed"),
                           "unknown table")
        else:
            ledger.require(table is None, "unexpected table")
        if suite:
            suites[at] = lineage
        if site["shadow"]:
            counts["shadowed"] += 1
            continue
        counts["tables"] += int(table is not None)
        counts["dynamic"] += int(site["dynamic"])
        if suite:
            counts["suite_sites"] += 1
        else:
            tests += 1
            selection[site["selection"]] += 1
    counts["test_sites"] += tests
    return tests


def reconcile(files, records):
    paths = [p for p in files if selected(p)]
    ledger.require(len(records) == len(paths) and paths, "partial frontend parse")
    indexed = dict(zip(paths, records, strict=True))
    counts = Counter(files=len(files), matched=len(paths), shadowed=0)
    selection = Counter()
    report = {}
    for path, blob in files.items():
        row = dict(blob=blob, status="outside_glob", sites=[])
        if path in indexed:
            parsed = indexed[path]
            ledger.fields(parsed, ("blob", "sites"))
            ledger.require(parsed["blob"] == blob and isinstance(parsed["sites"], list), "wrong source")
            tests = declarations(parsed["sites"], counts, selection)
            row.update(status="static_sites" if tests else "no_test_site", sites=parsed["sites"])
        counts[row["status"]] += 1
        report[path] = row
    return dict(kind="jest_sources", version=1, counts=dict(counts), selection=dict(selection), files=report,
                product_attempts=0, behavioral_passes=0, native_collected=None, blocked_legs=list(ledger.LEGS))


def parse(repo, files, parser):
    inputs = {path: blob for path, blob in files.items() if selected(path)}
    lines = []
    for path, data in ce_sources.blobs(repo, inputs):
        lines.append(ledger.encode(dict(blob=inputs[path], source=data.decode())))
    env = dict(PATH=os.environ["PATH"], LC_ALL="C", TZ="UTC")
    raw = subprocess.check_output(["node", DRIVER, parser], env=env, input=b"".join(lines), timeout=300)
    return [ledger.decode(line) for line in raw.splitlines()]


def check_projection(files, expected):
    ledger.require(ledger.digest(ledger.encode(files)) == expected, "changed Jest declarations")


def persist(mode, path, report):
    raw = ledger.encode(report)
    if mode == "write":
        with path.open("xb") as file:
            file.write(raw)
    else:
        ledger.require(ledger.read_file(path.parent, path.name) == raw, "different Jest evidence")
    return ledger.digest(raw)


def run(args):
    lock = ledger.read_file(args.scope, "scope.lock.json")
    ledger.require(ledger.digest(lock) == args.scope_receipt, "scope receipt mismatch")
    scope = ledger.decode(lock)
    files = checkout(args.ce_source)
    ledger.require(len(files) == scope["counts"]["ce_jest"] == 4473 and sum(map(selected, files)) == 3709,
                   "frontend discovery drift")
    match(inventory.previous(args.scope), files)
    ledger.require(args.parser.suffix == ".cjs"
                   and ledger.digest(ledger.read_file(args.parser.parent, args.parser.name)) == PARSER,
                   "different Babel parser")
    report = reconcile(files, parse(args.ce_source, files, args.parser))
    check_projection(report["files"], PROJECTION)
    report.update(files_sha256=PROJECTION, ce_sha=ledger.CE, gitcrab_sha=scope["gitcrab_sha"], scope_sha256=args.scope_receipt,
                  plan_sha256=scope["plan_sha256"], setup=SETUP, tree_sha256=TREE,
                  parser_sha256=PARSER, projector_sha256=ledger.digest(DRIVER.read_bytes()))
    receipt = persist(args.mode, args.out, report)
    print(ledger.encode(dict(counts=report["counts"], selection=report["selection"], sha256=receipt,
                             native_collected=None, behavioral_passes=0)).decode().strip())
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("write", "verify"))
    parser.add_argument("--scope-receipt", required=True)
    for name in ("ce-source", "scope", "parser", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    args = parser.parse_args()
    try:
        ledger.require(not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "private output required")
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print("Jest source inventory unavailable or inconsistent.")
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    raise SystemExit(main())
