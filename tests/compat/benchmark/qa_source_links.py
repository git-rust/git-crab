"""Draft F01 links for QA files using pinned Ruby sources or native RSpec."""

from collections import Counter, defaultdict
import os
from pathlib import Path
import re

import ce_sources
import inventory
import ledger
import rspec
import rspec_modules
import ruby_sources
import ui_bindings

EXAMPLES = {"it", "fit", "xit", "specify", "example", "scenario", "pending", "skip",
            "include_examples", "it_behaves_like", "it_should_behave_like", "include_context",
            "shared_examples", "shared_examples_for", "shared_context"}


def parse(sources, blobs):
    return ruby_sources.parse(sources, blobs, "_spec.rb")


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


def native_locations(examples, qa, sources):
    """Match the definition and inclusion chain to independent CE file anchors."""
    locations = {}
    for item in examples:
        key = item["id"]
        ledger.require(key in qa and key not in locations and item["family"] == rspec.source_family(key)
                       and item["declaration_blob"] == qa[key]["ce_blob"]
                       and item["selection"] == "ready" and item["result"] == "not_run"
                       and item["required_legs"] == list(ledger.LEGS), "wrong native declaration")
        path = "qa/" + key[2:].split("[")[0]
        lines = []
        sites = [item["definition"], *item["included"]]
        blobs = [item["definition_blob"], *item["inclusion_blobs"]]
        for site, blob in zip(sites, blobs, strict=True):
            owner, _, line = site.rpartition("#L")
            ledger.require(owner in sources and sources[owner]["ce_blob"] == blob
                           and re.fullmatch("[1-9][0-9]*", line), "wrong native source")
            if owner == path:
                lines.append(int(line))
        ledger.require(lines, "no declaration in source")
        locations[key] = dict(line=lines[-1], definition=item["definition"], included=item["included"])
    ledger.require(locations.keys() == qa.keys(), "partial native discovery")
    return locations


def propose(sources, qa, reviewed, trees, *, native=None, multi=False):
    if multi:
        ledger.require(native is not None and native.keys() == qa.keys(), "complete native catalog required")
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
        keys = sorted(groups[path])
        if not keys or (len(keys) > 1 and not multi):
            skipped["multiple" if keys else "no_declaration"] += 1
            continue
        domains = {qa[name]["domain"] for name in keys}
        if len(domains) != 1:
            skipped["mixed_domain"] += 1
            continue
        domain, = domains
        generic = source["domain"] == "W11" and source["routing_hint"] == "features"
        if (inventory.key(source) in reviewed or source["routing_hint"] == "reviewed"
                or source["suite"] != "T01" or source["disposition"] != "needs_review"
                or source["scenario_ids"] or source["required_legs"] or source["exclusion"] is not None
                or (not generic and domain != source["domain"])):
            skipped["reserved"] += 1
            continue
        if len(keys) > 1:
            targets = [["qa", name] for name in keys]
            patch = ui_bindings.proposal(source, disposition="linked", domain=domain, targets=targets)
            ledger.require(inventory.qa_link_matches(source | patch, [qa[name] for name in keys]), "wrong QA group")
            examples = [dict(id=name, **native[name]) for name in keys]
            patches.append(patch)
            anchors.append(dict(patch, ce_blob=source["ce_blob"], previous_domain=source["domain"],
                                family=rspec.source_family(keys[0]), source_only=True, examples=examples))
            continue
        key, = keys
        if native is None:
            location = anchor(trees[path])
            if not location or key.split("[")[1] != ":".join(["1"] * location[1]) + "]":
                skipped["unresolved"] += 1
                continue
            site = dict(line=location[0])
        else:
            site = native[key]
        patch = ui_bindings.proposal(source, disposition="linked", domain=domain, target=["qa", key])
        patches.append(patch)
        anchors.append(dict(patch, ce_blob=source["ce_blob"], previous_domain=source["domain"],
                            family=rspec.source_family(key), source_only=True, **site))
    return patches, anchors, skipped


def run(args):
    ledger.require(not args.multi or args.gem_cache is not None, "multi requires offline gems")
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, ("ce_qa_file",))
    original, qa = rspec.read_plan(args.scope)
    ledger.require(original == lock, "scope changed during replay")
    sources = rows["ce_qa_file"]
    native, trees, metadata = None, {}, {}
    if args.gem_cache is None:
        entries = {p: row["ce_blob"] for p, row in sources.items()}
        trees = parse(sources, ce_sources.blobs(args.ce_source, entries))
    else:
        ledger.require(not args.out.resolve().is_relative_to(args.gem_cache.resolve()), "private output required")
        report = rspec_modules.collect(args.ce_source, args.gem_cache, qa, "all")
        native = native_locations(report["examples"], qa, sources)
        metadata = dict(native_catalog=report["catalog_sha256"], source_manifest=report["source_manifest_sha256"],
                        native_count=len(native), ruby=report["ruby"], packages=report["packages"])
    patches, anchors, skipped = propose(sources, qa, reviewed, trees, native=native, multi=args.multi)
    if args.multi:
        metadata.update(multi_files=sum("targets" in p for p in patches),
                        grouped_ids=sum(len(p.get("targets", [])) for p in patches))
    return ruby_sources.publish(args, lock, prior, reviews, patches, anchors, skipped,
                                sources=len(sources), declarations=len(qa), examples_executed=0, **metadata)


def options(parser):
    parser.add_argument("--multi", action="store_true", help="include all native examples in multi-example specs")
    parser.add_argument("--gem-cache", type=Path, help="rebuild native T01 registration from offline gems")


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run, options=options)
