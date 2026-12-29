"""Shared F01 draft replay and static Ruby parser. The parser never evaluates input."""
import argparse
from collections import Counter
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

import ce_sources
import coverage_audit
import inventory
import ledger
import ui_bindings

PARSER = """
trees = JSON.parse(STDIN.read).map { |source| Ripper.sexp(source) }
puts JSON.generate(trees, max_nesting: false)
"""


def parse(sources, blobs, suffix):
    inputs, seen = {}, set()
    for path, data in blobs:
        oid = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        ledger.require(path not in seen and sources[path]["ce_blob"] == oid, "changed Ruby file")
        seen.add(path)
        if path.endswith(suffix):
            inputs[path] = data.decode()
    ledger.require(seen == sources.keys(), "missing Ruby file")
    result = subprocess.run(["ruby", "--disable=gems", "-rjson", "-rripper", "-e", PARSER],
                            input=ledger.encode(list(inputs.values())), capture_output=True,
                            timeout=90, env={"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8"}, check=True)
    trees = dict(zip(inputs, ledger.decode(result.stdout), strict=True))
    ledger.require(all(tree and tree[0] == "program" for tree in trees.values()), "invalid Ruby syntax")
    return trees


def trees(repo, sources):
    """Read small batches of pinned Ruby files without loading the application."""
    paths = sorted(sources)
    for start in range(0, len(paths), 16):
        group = {p: sources[p] for p in paths[start:start+16]}
        blobs = ce_sources.blobs(repo, {p: row["ce_blob"] for p, row in group.items()})
        yield from parse(group, blobs, ".rb").items()


def classes(nodes, prefix=""):
    for node in nodes:
        if node[0] not in ("module", "class") or node[1][0] != "const_ref":
            continue
        name = prefix + node[1][1][1]
        if node[0] == "module":
            yield from classes(node[2][1], name + "::")
        else:
            yield name, node[2], node[3][1]


def identifiers(node):
    if isinstance(node, list) and node:
        if node[0] == "@ident":
            yield node[1]
        for child in node:
            yield from identifiers(child)


def calls(node):
    """Only unqualified positional calls within the handler's own lexical scope."""
    if not isinstance(node, list) or not node:
        return
    match node:
        case ["method_add_block" | "lambda" | "def" | "defs" | "class" | "sclass" | "module", *_]:
            return
        case ["vcall", ["@ident", name, [line, _]]] | ["method_add_arg", ["fcall", ["@ident", name, [line, _]]], []]:
            yield (name, 0), line
        case (["method_add_arg", ["fcall", ["@ident", name, [line, _]]], ["arg_paren", ["args_add_block", args, False]]]
              | ["command", ["@ident", name, [line, _]], ["args_add_block", args, False]]):
            if all(isinstance(arg, list) and arg and arg[0] in ("var_ref", "vcall", "aref") for arg in args):
                yield (name, len(args)), line
    for child in node:
        yield from calls(child)


def draft(args, kinds):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid output")
    ledger.require(not (args.scope / "inventory.jsonl").is_symlink(), "indirect inventory")
    prior = ledger.read_file(args.profile.parent, args.profile.name)
    reviews = ledger.read_file(args.reviews.parent, args.reviews.name)
    ledger.require(ledger.digest(prior) == args.profile_receipt, "wrong profile")
    profile = ledger.decode(prior)
    rows = {kind: {} for kind in kinds}

    def records(directory):
        for row in inventory.previous(directory):
            kind, key = inventory.key(row)
            if kind in rows:
                ledger.require(key not in rows[kind], "duplicate inventory key")
                rows[kind][key] = row
            yield row

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp) / "scope"
        lock = coverage_audit.rebuild(args, directory)
        ledger.require(lock["approved"] is False and ledger.encode(lock["behavioral_passes"]) == ledger.encode(0)
                       and lock["inputs"]["reviews.jsonl"] == ledger.digest(reviews), "wrong prior draft")
        with (args.scope / "inventory.jsonl").open("rb") as stream:
            ledger.require(hashlib.file_digest(stream, "sha256").hexdigest() == lock["plan_sha256"],
                           "wrong inventory")
        ui_bindings.previous(records(directory), profile)
    reviewed = {inventory.key(ledger.decode(line)) for line in reviews.splitlines()}
    return lock, prior, reviews, reviewed, rows


def publish(args, lock, prior, reviews, patches, anchors, skipped, **metadata):
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": prior,
             "source-links.jsonl": b"".join(map(ledger.encode, anchors))}
    summary = dict(ce_sha=ledger.CE, scope_receipt=args.scope_receipt, plan_sha256=lock["plan_sha256"],
                   prior_reviews=ledger.digest(reviews), prior_profile=args.profile_receipt, cases=len(ledger.decode(prior)),
                   **metadata, new_links=len(patches), skipped=skipped,
                   families=Counter(a["family"] for a in anchors), approved=False,
                   behavioral_passes=0, component_votes=0, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(data) for name, data in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main(description, run, *, options=None):
    cli = argparse.ArgumentParser(description=description, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "reviews", "profile", "e8", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--scope-receipt", required=True)
    cli.add_argument("--profile-receipt", required=True)
    if options is not None:
        options(cli)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.SubprocessError):
        cli.error("blocked source review, check pins, profile, source objects and Ruby parser")
    keys = ("new_links", "families", "skipped", "cases", "behavioral_passes", "component_votes")
    print(ledger.encode({key: summary[key] for key in keys}).decode().strip())
