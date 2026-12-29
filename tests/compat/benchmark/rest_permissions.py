"""Review CE granular permission pairs consumed by a single mounted REST declaration."""

from collections import Counter, defaultdict
import os
import re

import ce_sources
import inventory
import ledger
import rest_declarations as routes
import rest_file_links
import ruby_sources
import ui_bindings

# CE loads raw and assignable definitions by name. Its validator reads route permissions and boundaries.
PINS = {
    "lib/authz/concerns/yaml_permission.rb": "4cf95e027151bc63bb1a6b612fb6e537db90506a",
    "lib/authz/permission.rb": "e5ca99244e7dc9efe245afa498bd7c90e6909280",
    "lib/authz/permission_groups/base.rb": "f567ce22fb6ccfd251bd32087f4c968f6e2bd5d4",
    "lib/authz/permission_groups/assignable.rb": "4ddd22964b10f5582ac170c19a58a1102ba518c5",
    "lib/authz/validation.rb": "756937cce16b57a8ad7ce032a0ff4abf7492b94a",
    "lib/tasks/gitlab/permissions/assignable/validate_task.rb": "3f084357a52eab0d360d079550bfd44f8f9ecda1",
}
GROUP = re.compile(r"config/authz/permission_groups/assignable_permissions/[a-z_]+/([a-z_]+)/([a-z]+)\.yml")
HEADER = r"---\nname: ([a-z_]+)\ndescription: [A-Za-z][A-Za-z0-9 ,.'()/\-]+\n"
ASSIGNABLE = re.compile(HEADER + r"boundaries:\n  - (project|group|user|instance)\n"
                       r"available_for:\n  - granular_access_token\npermissions:\n  - \1\n")


def words(data):
    return re.findall(rb"[a-z0-9_]+", data.lower())


def definitions(documents):
    """Match the complete plain-scalar YAML subset, including all lists and keys."""
    references = Counter()
    for data in documents.values():
        references.update(words(data))
    for group, data in sorted(documents.items()):
        path = GROUP.fullmatch(group)
        if not path or not (entry := ASSIGNABLE.fullmatch(data.decode())):
            continue
        resource, action = path.groups()
        name, boundary = entry.groups()
        raw = f"config/authz/permissions/{resource}/{action}.yml"
        definition = re.fullmatch(HEADER, documents.get(raw, b"").decode())
        # Two names and one membership. Also reject mentions in roles or other groups.
        if (definition and definition[1] == name == action + "_" + resource
                and references[name.encode()] == 3):
            yield name, (raw, group, boundary)


def candidates(checkout, sources, files):
    tree = ce_sources.tree(checkout)
    ledger.require(all(tree.get(p) == oid for p, oid in PINS.items()), "changed CE permission loader")
    for rows, prefix in ((sources, "config/authz/"), (files, "lib/api/")):
        ledger.require({p: row["ce_blob"] for p, row in rows.items()} ==
                       {p: oid for p, oid in tree.items() if p.startswith(prefix)}, "incomplete CE permission sources")
    documents = dict(ce_sources.blobs(checkout, {p: tree[p] for p in sources}))
    ledger.require(sources.keys() == documents.keys() and all(routes.blob_id(b) == tree[p] for p, b in documents.items()),
                   "changed permission blob")
    pairs = dict(definitions(documents))
    names = {name.encode() for name in pairs}
    uses = {}
    ruby = {p: oid for p, oid in tree.items() if p.startswith(("lib/", "app/")) and p.endswith((".rb", ".rake"))}
    remaining = set(ruby)
    for path, data in ce_sources.blobs(checkout, ruby):
        ledger.require(path in remaining and routes.blob_id(data) == ruby[path], "changed CE consumer")
        remaining.remove(path)
        for word in words(data):
            if word in names:
                uses[word] = None if word in uses else path
    ledger.require(not remaining, "incomplete CE consumer scan")
    return {name: (*pair, uses[name.encode()]) for name, pair in pairs.items() if uses.get(name.encode())}


def authorization(node):
    match node:
        case ["command", ["@ident", "route_setting", [line, _]], ["args_add_block", [
                ["symbol_literal", ["symbol", ["@ident", "authorization", _]]],
                ["bare_assoc_hash", [
                    ["assoc_new", ["@label", "permissions:", _], ["symbol_literal", ["symbol", ["@ident", name, _]]]],
                    ["assoc_new", ["@label", "boundary_type:", _], ["symbol_literal", ["symbol", ["@ident", boundary, _]]]]
                ]]], False]]:
            return line, name, boundary
    return None


def settings(body):
    """Only contiguous siblings in a literal API scope can share a setting."""
    count = 0
    for i, node in enumerate(body):
        match node:
            case ["method_add_block", call, ["do_block", None, ["bodystmt", children, rescue, other, final]]]:
                verb = rest_file_links.call_name(call)
                if verb in routes.VERBS:
                    if i and count == 1 and (setting := authorization(body[i-1])):
                        identifier = call[1] if call[0] == "command" else call[1][1]
                        line = identifier[2][0]
                        if line == setting[0] + 1:
                            yield line, setting
                    count = 0
                    continue
                if (verb in ("resource", "resources", "namespace", "route_param", "segment")
                        and not any((count, rescue, other, final))):
                    yield from settings(children)
                    continue
        count += sum(name == "route_setting" for name in ruby_sources.identifiers(node))


def propose(checkout, sources, files, handlers, targets, reviewed):
    pairs = candidates(checkout, sources, files)
    openings = Counter()
    annotations = defaultdict(list)

    def inspected():
        for path, tree in ruby_sources.trees(checkout, files):
            openings.update(rest_file_links.openings(tree))
            for owner, body in routes.classes(tree[1]):
                for line, setting in settings(body):
                    annotations[path, owner, line].append(setting)
            yield path, tree

    declarations = routes.declarations(checkout, files, inspected())
    entries = {p: row["ce_blob"] for p, row in files.items()}
    originals = {row["id"]: row for row in ce_sources.discover(checkout, entries, {}, {}) if row["kind"] == "ce_api_route"}
    _, proofs, _ = routes.propose(originals, targets, declarations, set())
    uses = Counter(tuple(row["target"]) for row in handlers.values() if "target" in row)
    patches, anchors, skipped = [], [], Counter()
    seen = set()
    for proof in proofs:
        key, owner = proof["id"], proof["owner"]
        marks = annotations[proof["path"], owner, proof["line"]]
        if len(marks) != 1 or openings[owner] != 1 or len(proof["mounts"]) != 1:
            continue
        line, name, boundary = marks[0]
        if name not in pairs or pairs[name][2:] != (boundary, proof["path"]):
            continue
        paths = pairs[name][:2]
        raw, group = paths
        ledger.require(not seen.intersection(paths), "ambiguous permission owner")
        seen.update(paths)
        link = dict(disposition="linked", target=proof["target"])
        if (inventory.key(originals[key]) not in reviewed or uses[tuple(proof["target"])] != 1
                or targets[proof["route"]]["ce_source"] != routes.MOUNT + "#L4"
                or handlers.get(key) != inventory.review(originals[key], link, {})):
            skipped["no_reviewed_route"] += 2
            continue
        if any(inventory.key(sources[p]) in reviewed or sources[p]["domain"] != proof["domain"]
               or sources[p]["routing_hint"] in ("reviewed", "unclassified")
               or sources[p] != dict(ce_sources.source_row("authorization", p, p, 1), ce_blob=sources[p]["ce_blob"])
               for p in paths):
            skipped["reserved_or_different_owner"] += 2
            continue
        for path in paths:
            patch = ui_bindings.proposal(sources[path], **link)
            patches.append(patch)
            anchors.append(dict(patch, family=proof["domain"], source_only=True, declaration=proof,
                                permission=name, boundary=boundary, setting_line=line, raw=raw, group=group,
                                ce_source=path+"#L2", ce_blob=sources[path]["ce_blob"]))
    skipped["no_unique_pair"] = len(sources) - len(seen)
    return patches, anchors, +skipped


def run(args):
    kinds = ("ce_authorization", "ce_api", "ce_api_route", "rest")
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, kinds)
    sources, files, handlers, targets = (rows[k] for k in kinds)
    routes.registration(args.ce_source, lock, files, targets)
    patches, anchors, skipped = propose(args.ce_source, sources, files, handlers, targets, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, anchors, skipped, dependencies=PINS,
                                sources=len(sources), routes=len(targets), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
