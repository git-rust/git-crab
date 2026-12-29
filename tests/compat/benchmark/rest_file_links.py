"""Draft F01 file links for reviewed CE API classes with one registered REST operation."""

from collections import Counter, defaultdict
import os
import re

import ce_sources
import inventory
import ledger
import rest
import rest_declarations as routes
import ruby_sources
import ui_bindings

# Pin the reviewed single-handler API files and their independent request specs.
PINS = {
    "lib/api/avatar.rb": ("b4d093373595358a702a170c8c7e8993c43e5a97", "dfe50d7ff3e77de0689a7bef635206ce9ad2072d"),
    "lib/api/ci/catalog.rb": ("1f7b4f10dfee00a80149bd3e7140e5e7a40e6a79", "8b65f741fff6e3c9fccd886b7c61d041742b22b8"),
    "lib/api/cluster_discovery.rb": (
        "26297a25c61821b6379890c9ea99781418cee6db", "9a1e3016f7ecfe4147ecfda04d31ddb7377c225f"),
    "lib/api/project_avatar.rb": (
        "e7e920dbd7ee3b5aa84f4c3eda304a6da7ed653c", "8bcdaf8fc89dd1b1c56672ce8dd943dab3ea79d7"),
    "lib/api/project_statistics.rb": (
        "8c792ed59bb460ea9d7218514104c01b56c4261b", "fea60d19c98b5411cc7dc6a39a18a2558cf9b1f9"),
    "lib/api/user_counts.rb": (
        "f3c9afcfd98449c8b7f7a0405eba2880f664577f", "8bbb8304bedf1f70cc3bb4ce0f3e65c42932db6e"),
}


def openings(node, prefix=""):
    """Count even helper-only and qualified reopenings outside the route inventory."""
    if not isinstance(node, list) or not node:
        return
    if node[0] in ("class", "module"):
        match node[1]:
            case ["const_ref", ["@const", name, _]]:
                owner = prefix + name
            case ["const_path_ref", [kind, ["@const", scope, _]], ["@const", name, _]] if kind in (
                    "var_ref", "top_const_ref"):
                owner = ("" if kind == "top_const_ref" or scope == "API" else prefix) + scope + "::" + name
            case _:
                raise ValueError("unresolved API owner")
        yield owner
        prefix = owner + "::"
    for child in node:
        yield from openings(child, prefix)


METADATA = {
    "desc": {"detail", "success", "failure", "tags", "produces", "named"},
    "params": {"requires", "optional"},
    "before": {"authenticate!", "authorize!"},
}


def call_name(call):
    match call:
        case ["command", ["@ident", name, _], _] | ["method_add_arg", ["fcall", ["@ident", name, _]], []]:
            return name
    return None


def single_scope(statements, nested=False):
    """Only route metadata and one unconditional handler, optionally inside one resource."""
    handlers = 0
    for node in statements:
        match node:
            case ["command", ["@ident", "feature_category" | "urgency" | "route_setting", _], _]:
                continue
            case ["method_add_block", call, ["do_block", None, ["bodystmt", body, None, None, None]]]:
                name = call_name(call)
                if name in METADATA:
                    if not all(call_name(child) in METADATA[name] for child in body):
                        return False
                    continue
                if name == "resource" and not nested and single_scope(body, nested=True):
                    handlers += 1
                elif name in ("get", "post"):
                    handlers += 1
                else:
                    return False
            case _:
                return False
    return handlers == 1


def single_owner(tree):
    body = tree[1]
    prefix = ""
    while True:
        match [node for node in body if node != ["void_stmt"]]:
            case [["module", ["const_ref", ["@const", name, _]], ["bodystmt", body, None, None, None]]]:
                prefix += name + "::"
            case [["class", ["const_ref", ["@const", name, _]],
                   ["const_path_ref", ["top_const_ref", ["@const", "API", _]], ["@const", "Base", _]],
                   ["bodystmt", statements, None, None, None]]]:
                if prefix.startswith("API::") and single_scope(statements):
                    return prefix + name
                return None
            case _:
                return None


def request_spec(checkout, proof):
    path = "spec/requests/api/" + proof["path"].removeprefix("lib/api/").removesuffix(".rb") + "_spec.rb"
    raw = rest.git_blob(checkout, ledger.CE, path)
    digest = routes.blob_id(raw)
    ledger.require(digest == PINS[proof["path"]][1], "changed request spec")
    lines = raw.decode().splitlines()
    headings = [line for line in lines if line.startswith("RSpec.describe ")]
    descriptions = [(i, line) for i, line in enumerate(lines, 1) if line.startswith("  describe ")]
    ledger.require(len(headings) == len(descriptions) == 1 and
                   re.fullmatch(r"RSpec\.describe " + re.escape(proof["owner"]) + r", feature_category: :\w+ do",
                                headings[0]) and descriptions[0][1] == f"  describe '{proof['route']}' do",
                   "wrong request owner or template")
    return dict(path=path, ce_blob=digest, line=descriptions[0][0])


def propose(checkout, files, sources, targets, reviewed):
    owners, eligible = Counter(), {}

    def inspected():
        for path, tree in ruby_sources.trees(checkout, files):
            owners.update(openings(tree))
            if path in PINS:
                eligible[path] = single_owner(tree)
            yield path, tree

    declarations = routes.declarations(checkout, files, inspected())
    originals = {}
    for path, (blob, _) in PINS.items():
        raw = rest.git_blob(checkout, ledger.CE, path)
        ledger.require(routes.blob_id(raw) == files[path]["ce_blob"] == blob, "changed API file")
        match list(ce_sources.declarations(path, raw)):
            case [("api_route", symbol, line)]:
                key = f"{path}#{symbol}@1"
                originals[key] = ce_sources.source_row("api_route", key, path, line)
            case _:
                raise ValueError("unexpected additional source obligations")

    # Replay the original declaration independently of its prior review.
    _, proofs, _ = routes.propose(originals, targets, declarations, set())
    exact = {proof["path"]: proof for proof in proofs}
    by_path = defaultdict(list)
    uses = Counter()
    for key, row in sources.items():
        by_path[row["ce_source"].split("#")[0]].append(key)
        if "target" in row:
            uses[tuple(row["target"])] += 1

    patches, anchors, skipped = [], [], Counter()
    for path, source in sorted(files.items()):
        if len(by_path[path]) != 1:
            skipped["multiple" if by_path[path] else "no_declaration"] += 1
            continue
        key, = by_path[path]
        proof = exact.get(path)
        if (not proof or proof["id"] != key or proof["owner"] != eligible.get(path)
                or owners[proof["owner"]] != 1 or len(proof["mounts"]) != 1 or "entrypoint" in proof):
            skipped["unresolved"] += 1
            continue
        target = proof["target"]
        original = dict(ce_sources.source_row("api", path, path, 1), ce_blob=proof["ce_blob"])
        link = dict(disposition="linked", target=target)
        if (inventory.key(source) in reviewed or inventory.key(sources[key]) not in reviewed
                or targets[proof["route"]]["ce_source"] != routes.MOUNT + "#L4"
                or source != original or source["routing_hint"] in ("reviewed", "unclassified")
                or source["domain"] != proof["domain"] or uses[tuple(target)] != 1
                or sources[key] != inventory.review(originals[key], link, {})):
            skipped["reserved"] += 1
            continue
        patch = ui_bindings.proposal(source, **link)
        patches.append(patch)
        anchors.append(dict(proof, **patch, declaration_id=key, request_spec=request_spec(checkout, proof)))
    return patches, anchors, skipped


def run(args):
    kinds = ("ce_api", "ce_api_route", "rest")
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, kinds)
    files, sources, targets = (rows[k] for k in kinds)
    routes.registration(args.ce_source, lock, files, targets)
    patches, anchors, skipped = propose(args.ce_source, files, sources, targets, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, anchors, skipped,
                                sources=len(files), declarations=len(sources), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
