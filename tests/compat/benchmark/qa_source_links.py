"""Draft F01 links for single-example QA files using pinned IDs and the Ruby syntax tree."""

import argparse
from collections import Counter, defaultdict
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

import ce_sources
import coverage_audit
import inventory
import ledger
import rspec
import ui_bindings

PARSER = """
trees = JSON.parse(STDIN.read).map { |source| Ripper.sexp(source) }
puts JSON.generate(trees, max_nesting: false)
"""
EXAMPLES = {"it", "fit", "xit", "specify", "example", "scenario", "pending", "skip",
            "include_examples", "it_behaves_like", "it_should_behave_like", "include_context",
            "shared_examples", "shared_examples_for", "shared_context"}


def parse(sources, blobs):
    inputs, seen = {}, set()
    for path, data in blobs:
        oid = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        ledger.require(path not in seen and sources[path]["ce_blob"] == oid, "changed QA file")
        seen.add(path)
        if path.endswith("_spec.rb"):
            inputs[path] = data.decode()
    ledger.require(seen == sources.keys(), "missing QA file")
    result = subprocess.run(["ruby", "--disable=gems", "-rjson", "-rripper", "-e", PARSER],
                            input=ledger.encode(list(inputs.values())), capture_output=True,
                            timeout=90, env={"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8"}, check=True)
    trees = dict(zip(inputs, ledger.decode(result.stdout), strict=True))
    ledger.require(all(tree and tree[0] == "program" for tree in trees.values()), "invalid QA syntax")
    return trees


def walk(node):
    if isinstance(node, list):
        if node and isinstance(node[0], str):
            yield node
        for child in node:
            yield from walk(child)


def declaration(call):
    if call[0] == "command_call" and call[1][0] == "var_ref" and call[1][1][:2] == ["@const", "RSpec"]:
        return "RSpec." + call[3][1], None
    if call[0] == "command":
        ident, args = call[1:]
    elif call[0] == "method_add_arg" and call[1][0] == "fcall" and call[2] and call[2][0] == "arg_paren":
        ident, args = call[1][1], call[2][1]
    else:
        return None, None
    if ident[1] != "it":
        return ident[1], None
    if args and args[0] == "args_add_block" and args[1]:
        title = args[1][0]
        if (title[0] == "string_literal" and len(title[1]) == 2 and title[1][0] == "string_content"
                and title[1][1][0] == "@tstring_content" and title[1][1][1].strip()):
            return "it", ident[2][0]
    return None, None


def anchor(tree):
    """Require a single literal it directly under an unconditional chain of example groups."""
    ledger.require(tree and tree[0] == "program", "invalid Ruby syntax")
    if [n[1] for n in walk(tree) if n[0] == "@ident" and n[1] in EXAMPLES] != ["it"]:
        return None

    def find(statements, depth):
        for node in statements:
            if node[0] == "module" and not depth and node[2][0] == "bodystmt":
                yield from find(node[2][1], depth)
            if node[0] != "method_add_block" or node[2][0] != "do_block":
                continue
            name, line = declaration(node[1])
            if depth and name == "it":
                yield line, depth + 1
            elif name in (("describe", "context") if depth else ("RSpec.describe",)):
                yield from find(node[2][2][1], depth + 1)

    return next(find(tree[1], 0), None)


def propose(sources, qa, reviewed, trees):
    groups = defaultdict(list)
    for key, row in qa.items():
        rspec.source_family(key)
        path = "qa/" + key[2:].split("[")[0]
        ledger.require(path in sources and row["id"] == key and row["suite"] == "T01"
                       and row["disposition"] == "required" and row["exclusion"] is None
                       and row["required_legs"] == list(ledger.LEGS)
                       and row["ce_source"] == sources[path]["ce_source"] == path + "#L1"
                       and row["ce_blob"] == sources[path]["ce_blob"], "wrong QA declaration")
        groups[path].append(key)
    patches, anchors, skipped = [], [], Counter()
    for path, source in sorted(sources.items()):
        if len(groups[path]) != 1:
            skipped["multiple" if groups[path] else "no_declaration"] += 1
            continue
        key, = groups[path]
        domain = qa[key]["domain"]
        generic = source["domain"] == "W11" and source["routing_hint"] == "features"
        if (inventory.key(source) in reviewed or source["routing_hint"] == "reviewed"
                or source["suite"] != "T01" or source["disposition"] != "needs_review"
                or source["scenario_ids"] or source["required_legs"] or source["exclusion"] is not None
                or (not generic and domain != source["domain"])):
            skipped["reserved"] += 1
            continue
        location = anchor(trees[path])
        if not location or key.split("[")[1] != ":".join(["1"] * location[1]) + "]":
            skipped["unresolved"] += 1
            continue
        patch = ui_bindings.proposal(source, disposition="linked", domain=domain, target=["qa", key])
        patches.append(patch)
        anchors.append(dict(patch, ce_blob=source["ce_blob"], line=location[0], previous_domain=source["domain"],
                            family=rspec.source_family(key), source_only=True))
    return patches, anchors, skipped


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid output")
    ledger.require(not (args.scope / "inventory.jsonl").is_symlink(), "indirect inventory")
    prior = ledger.read_file(args.profile.parent, args.profile.name)
    reviews = ledger.read_file(args.reviews.parent, args.reviews.name)
    ledger.require(ledger.digest(prior) == args.profile_receipt, "wrong profile")
    profile = ledger.decode(prior)
    sources = {}

    def records(directory):
        for row in inventory.previous(directory):
            if row["kind"] == "ce_qa_file":
                ledger.require(row["id"] not in sources, "duplicate QA path")
                sources[row["id"]] = row
            yield row

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp) / "scope"
        lock = coverage_audit.rebuild(args, directory)
        ledger.require(lock["approved"] is False and ledger.encode(lock["behavioral_passes"]) == ledger.encode(0)
                       and lock["inputs"]["reviews.jsonl"] == ledger.digest(reviews), "wrong prior draft")
        original, qa = rspec.read_plan(args.scope)
        ledger.require(original == lock, "scope changed during replay")
        ui_bindings.previous(records(directory), profile)
    entries = {p: row["ce_blob"] for p, row in sources.items()}
    trees = parse(sources, ce_sources.blobs(args.ce_source, entries))
    reviewed = {inventory.key(ledger.decode(line)) for line in reviews.splitlines()}
    patches, anchors, skipped = propose(sources, qa, reviewed, trees)
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": prior,
             "source-links.jsonl": b"".join(map(ledger.encode, anchors))}
    summary = dict(ce_sha=ledger.CE, scope_receipt=args.scope_receipt, plan_sha256=lock["plan_sha256"],
                   prior_reviews=ledger.digest(reviews), prior_profile=args.profile_receipt, cases=len(profile),
                   sources=len(sources), declarations=len(qa), new_links=len(patches), skipped=skipped,
                   families=Counter(a["family"] for a in anchors), examples_executed=0, approved=False,
                   behavioral_passes=0, component_votes=0, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(data) for name, data in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "reviews", "profile", "e8", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--scope-receipt", required=True)
    cli.add_argument("--profile-receipt", required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.SubprocessError):
        cli.error("blocked QA source review, check pins, profile, source objects and Ruby parser")
    keys = ("new_links", "families", "skipped", "cases", "behavioral_passes", "component_votes")
    print(ledger.encode({key: summary[key] for key in keys}).decode().strip())


if __name__ == "__main__":
    os.umask(0o077)
    main()
