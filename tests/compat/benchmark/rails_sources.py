"""Locate static RSpec declarations in the pinned CE spec tree without evaluating its code."""
import argparse
from collections import Counter
import os
from pathlib import Path
import subprocess

import ce_sources
import inventory
import ledger

TREE = "3f47e76f30fc9ef8252e5a4415339e98f8a7f21000c39926d85ba150562eec44"
DRIVER = Path(__file__).with_name("rails_declarations.rb")
PROJECTION = "706b49b64e79c72ccc326622a458abab815a50d85800d6fe1466da39c076423d"
KINDS = {name: kind for kind, names in {
    "group": "describe context feature example_group xdescribe xcontext fdescribe fcontext",
    "shared": "shared_examples shared_examples_for shared_context",
    "example": "it specify example scenario its xit xspecify xexample xscenario fit fspecify fexample fscenario",
    "include": "include_examples include_context it_behaves_like it_should_behave_like",
}.items() for name in names.split()}


def selection(path):
    if path.endswith("_spec.rb"):
        return "spec"
    if path.startswith("spec/support/") and path.endswith(".rb"):
        return "support"
    return "outside"


def checkout(repo):
    raw = subprocess.check_output([*ce_sources.git(repo), "--no-replace-objects", "ls-tree", "-r",
                                   ledger.CE, "--", "spec"], timeout=30)
    ledger.require(ledger.digest(raw) == TREE, "unexpected spec tree")
    rows = ce_sources.tree(repo)
    return {path: oid for path, oid in rows.items() if ce_sources.family(path) == "spec"}


def match(rows, files):
    seen = set()
    for row in rows:
        if row["kind"] != "ce_spec":
            continue
        path = row["id"]
        ledger.require(path in files and path not in seen and row["suite"] == "T01"
                       and row["ce_blob"] == files[path] and row["ce_source"] == path+"#L1",
                       "unexpected spec anchor")
        seen.add(path)
    ledger.require(seen and seen == files.keys(), "missing spec anchor")


def parse(repo, files):
    env = dict(PATH=os.environ["PATH"], LC_ALL="C.UTF-8", TZ="UTC")
    entries = {k: v for k, v in files.items() if selection(k) != "outside"}
    data = {}
    paths = list(entries)
    runtime = None
    for offset in range(0, len(paths), 256):
        chunk = {k: entries[k] for k in paths[offset:offset+256]}
        payload = b"".join(ledger.encode([chunk[k], source.decode()]) for k, source in ce_sources.blobs(repo, chunk))
        output = subprocess.run(["ruby", "--disable=gems", DRIVER], env=env, input=payload,
                                capture_output=True, check=True, timeout=90)
        version, *lines = output.stdout.splitlines()
        runtime = runtime or ledger.decode(version)
        ledger.require(ledger.decode(version) == runtime, "changed Ruby parser")
        for (name, oid), line in zip(chunk.items(), lines, strict=True):
            blob, sites = ledger.decode(line)
            ledger.require(blob == oid, "changed parser order")
            data[name] = sites
    return runtime, data


def report(files, parsed):
    chosen = {k for k in files if selection(k) != "outside"}
    ledger.require(chosen and parsed.keys() == chosen, "incomplete parser inputs")
    counts, paths = Counter(), Counter()
    records = {}
    dynamic = pending = 0
    for path, blob in files.items():
        category = selection(path)
        paths[category] += 1
        item = records[path] = dict(blob=blob, selection=category)
        if path not in chosen:
            continue
        sites = item["sites"] = parsed[path]
        ledger.require(isinstance(sites, list), "unexpected site data")
        previous = (0, 0)
        containers = [0]
        for index, (line, column, name, parent, block, wrapped) in enumerate(sites, 1):
            ledger.require(all(type(n) is int and n > 0 for n in (line, column))
                           and (line, column) > previous and name in KINDS
                           and type(block) is type(wrapped) is bool and type(parent) is int
                           and parent in containers, "invalid declaration")
            while containers[-1] != parent:
                containers.pop()
            previous = line, column
            kind = KINDS[name]
            if kind in ("group", "shared"):
                ledger.require(block, "container without a body")
            else:
                ledger.require(parent, "unattached call")
            if block and kind != "example":
                containers.append(index)
            counts[kind] += 1
            dynamic += wrapped
            pending += kind == "example" and not block
    return dict(version=1, files=records, selection=dict(paths), sites=dict(counts), without_block=pending,
                under_other_block=dynamic, native_collected=None, product_attempts=0, behavioral_passes=0,
                blocked_legs=list(ledger.LEGS))


def check(data, digest):
    ledger.require(ledger.digest(ledger.encode(data)) == digest, "changed declaration projection")


def persist(mode, path, data):
    raw = ledger.encode(data)
    if mode == "write":
        with path.open("xb") as output:
            output.write(raw)
    else:
        ledger.require(ledger.read_file(path.parent, path.name) == raw, "changed RSpec declaration evidence")
    return ledger.digest(raw)


def run(args):
    ledger.require(not args.scope.is_symlink() and not (args.scope / "inventory.jsonl").is_symlink(),
                   "indirect inventory")
    lock = ledger.read_file(args.scope, "scope.lock.json")
    ledger.require(ledger.digest(lock) == args.scope_receipt, "scope receipt mismatch")
    scope = ledger.decode(lock)
    files = checkout(args.ce_source)
    ledger.require(len(files) == scope["counts"]["ce_spec"] == 15791, "unexpected spec file count")
    match(inventory.previous(args.scope), files)
    ledger.require(ledger.read_file(args.scope, "scope.lock.json") == lock, "changed scope")
    runtime, sites = parse(args.ce_source, files)
    data = report(files, sites)
    check(data, PROJECTION)
    data.update(ce_sha=ledger.CE, gitcrab_sha=scope["gitcrab_sha"], plan_sha256=scope["plan_sha256"],
                scope_sha256=args.scope_receipt, scope_approved=scope["approved"], tree_sha256=TREE,
                ruby=runtime[0], prism=runtime[1], driver_sha256=ledger.digest(DRIVER.read_bytes()),
                projection_sha256=PROJECTION)
    receipt = persist(args.mode, args.out, data)
    print(ledger.encode(dict(sha256=receipt, sites=data["sites"], selection=data["selection"],
                             native_collected=None, behavioral_passes=0)).decode().strip())
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("write", "verify"))
    parser.add_argument("--scope-receipt", required=True)
    for name in ("ce-source", "scope", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    args = parser.parse_args()
    try:
        ledger.require(not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "private output required")
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print("RSpec source inventory unavailable or inconsistent.")
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    raise SystemExit(main())
