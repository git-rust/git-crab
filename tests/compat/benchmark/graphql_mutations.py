"""Propose F01 source links for directly mounted CE GraphQL mutation classes."""
from collections import Counter, defaultdict
import os
import re

import ce_sources
import graphql_inventory
import inventory
import ledger
import ruby_sources
import ui_bindings

ROOT = "app/graphql/types/mutation_type.rb"
DIRECTORY = "app/graphql/mutations/"
MOUNTER = "lib/gitlab/graphql/mount_mutation.rb"


def commands(body, name):
    for node in body:
        if (node[0] == "command" and node[1][:2] == ["@ident", name]
                and node[2][0] == "args_add_block" and node[2][2] is False):
            if node[2][1]:
                yield node[1][2][0], node[2][1]


def constant(node):
    if node[0] == "var_ref" and node[1][0] == "@const":
        return node[1][1]
    if node[0] == "const_path_ref" and node[2][0] == "@const":
        prefix = constant(node[1])
        if prefix:
            return prefix + "::" + node[2][1]
    return None


def literal_name(body):
    calls = list(commands(body, "graphql_name"))
    if len(calls) != 1:
        return None
    line, args = calls[0]
    if len(args) == 1 and args[0][0] == "string_literal":
        value = args[0][1]
        if len(value) == 2 and value[0] == "string_content" and value[1][0] == "@tstring_content":
            return line, value[1][1]
    return None


def mount_options(options):
    if not options:
        return True
    if len(options) != 1 or options[0][0] != "bare_assoc_hash":
        return False
    labels = set()
    for pair in options[0][1]:
        if (pair[0] != "assoc_new" or pair[1][0] != "@label" or pair[1][1] in labels
                or pair[1][1] not in {"experiment:", "deprecated:", "calls_gitaly:", "scopes:"}):
            return False
        labels.add(pair[1][1])
    return bool(labels)


def mounts(tree):
    (owner, _, body), = ruby_sources.classes(tree[1])
    ledger.require(owner == "Types::MutationType" and literal_name(body) == (5, "Mutation")
                   and any(len(args) == 1 and constant(args[0]) == "Gitlab::Graphql::MountMutation"
                           for _, args in commands(body, "include")), "wrong mutation type")
    entries = defaultdict(list)
    for line, args in commands(body, "mount_mutation"):
        owner = constant(args[0])
        if owner and owner.startswith("Mutations::"):
            entries[owner].append((line, mount_options(args[1:])))
    for _, args in commands(body, "mount_aliased_mutation"):
        if len(args) > 1:
            entries.pop(constant(args[1]), None)
    return {owner: calls[0][0] for owner, calls in entries.items() if len(calls) == 1 and calls[0][1]}


def resolver(body):
    lines = [node[1][2][0] for node in body
             if node[0] == "def" and node[1][:2] == ["@ident", "resolve"]]
    return lines[0] if len(lines) == 1 else None


def declarations(repo, sources, entry):
    files = {ROOT: entry, **sources}
    return parsed_declarations(ruby_sources.trees(repo, files))


def parsed_declarations(trees):
    found, resolvers = {}, {}
    mounted = None
    for path, tree in trees:
        if path == ROOT:
            mounted = mounts(tree)
            continue
        declared = list(ruby_sources.classes(tree[1]))
        if len(declared) == 1:
            owner, _, body = declared[0]
            name = literal_name(body)
            if name and owner.startswith("Mutations::"):
                found[path] = (owner, *name)
                if line := resolver(body):
                    resolvers[path] = line
    ledger.require(mounted, "no direct mounts")
    return found, mounted, resolvers


def fields(schema):
    root, = [t for t in schema["data"]["__schema"]["types"] if t["name"] == "Mutation"]
    result = {}
    for field in root["fields"]:
        key = "Mutation." + field["name"]
        ledger.require(key not in result, "duplicate mutation")
        result[key] = field
    return result


def exact(field, name):
    if not field or len(field["args"]) != 1:
        return False
    arg, = field["args"]
    expected = {"kind": "INPUT_OBJECT", "name": name + "Input", "ofType": None}
    return (field["type"] == {"kind": "OBJECT", "name": name + "Payload", "ofType": None}
            and arg["name"] == "input" and arg["type"] == {"kind": "NON_NULL", "name": None, "ofType": expected})


def available(row, reviewed):
    return (inventory.key(row) not in reviewed and row["routing_hint"] != "reviewed"
            and row["suite"] == "T03" and row["disposition"] == "needs_review"
            and not row["scenario_ids"] and not row["required_legs"] and row["exclusion"] is None)


def method_source(path, source, key, methods, resolvers, reviewed):
    name = path + "#resolve@1"
    row = methods.get(name)
    line = resolvers.get(path)
    if (not line or not row or path + "#resolve@2" in methods
            or source.get("target") != ["graphql_roots", key]
            or source.get("ce_source") != path + "#L1"
            or inventory.key(row) != ("ce_method", name) or not available(row, reviewed)
            or row["domain"] != source["domain"] or row["ce_source"] != f"{path}#L{line}"):
        return None
    return row


def propose(sources, roots, schema, declared, mounted, reviewed, *, methods=None, resolvers=None):
    owners = Counter(owner for owner, _, _ in declared.values())
    names = Counter(name for _, _, name in declared.values())
    proposals, evidence, skipped = [], [], Counter()
    for path, row in sorted(sources.items()):
        linked = (methods is not None and resolvers is not None and inventory.key(row) in reviewed
                  and row["disposition"] == "linked" and row["routing_hint"] == "reviewed"
                  and row["suite"] == "T03" and not row["scenario_ids"] and not row["required_legs"]
                  and row["exclusion"] is None)
        if not linked and not available(row, reviewed):
            skipped["reserved"] += 1
            continue
        if path not in declared:
            skipped["no_literal"] += 1
            continue
        owner, line, name = declared[path]
        if owner not in mounted or owners[owner] != 1 or names[name] != 1:
            skipped["no_unique_mount"] += 1
            continue
        if not re.fullmatch(r"[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)*", name):
            skipped["unsupported_name"] += 1
            continue
        key = "Mutation." + name[0].lower() + name[1:]
        target = roots.get(key)
        if (not exact(schema.get(key), name) or not target or row["domain"] != target["domain"]
                or target["suite"] != "T03" or target["disposition"] != "required"
                or target["required_legs"] != list(ledger.LEGS) or target["exclusion"] is not None):
            skipped["no_exact_target"] += 1
            continue
        ledger.require(inventory.key(row) == ("ce_graphql", path) and inventory.key(target) == ("graphql_roots", key),
                       "inconsistent source binding")
        source = row
        location = dict(line=line)
        if linked:
            source = method_source(path, row, key, methods, resolvers, reviewed)
            if source is None:
                skipped["no_direct_resolver"] += 1
                continue
            location = dict(line=resolvers[path], graphql_name_line=line)
        patch = ui_bindings.proposal(source, disposition="linked", target=["graphql_roots", key])
        proposals.append(patch)
        evidence.append(dict(patch, owner=owner, **location, ce_blob=row["ce_blob"], family=row["domain"],
                             graphql_name=name, mount_line=mounted[owner], source_only=True,
                             schema_source=target["ce_source"], schema_blob=target["ce_blob"]))
    return proposals, evidence, skipped


def draft(args, *, extra_kinds=()):
    kinds = ("ce_graphql", "graphql_roots", "ce_library", "ce_method", *extra_kinds)
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, kinds)
    pinned, validated, context = graphql_inventory.read_plan(args.scope, args.ce_source)
    schema = fields(context["schema"])
    ledger.require(lock == pinned and schema.keys() == {k for k in validated if k.startswith("Mutation.")},
                   "mutation register changed")
    files = rows["ce_graphql"]
    sources = {p: row for p, row in files.items() if p.startswith(DIRECTORY) and p.endswith(".rb")}
    helper = rows["ce_library"][MOUNTER]
    blobs = ce_sources.blobs(args.ce_source, {MOUNTER: helper["ce_blob"]})
    (_, raw), = blobs
    ledger.require(raw.decode().splitlines()[14].strip() == "field mutation_class.graphql_name.underscore.to_sym,",
                   "changed mount helper")
    return lock, prior, reviews, reviewed, rows, schema, sources, helper


def run(args):
    lock, prior, reviews, reviewed, rows, schema, sources, helper = draft(args)
    files = rows["ce_graphql"]
    declared, mounted, resolvers = declarations(args.ce_source, sources, files[ROOT])
    patches, evidence, skipped = propose(sources, rows["graphql_roots"], schema, declared, mounted, reviewed,
                                         methods=rows["ce_method"], resolvers=resolvers)
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped,
                                mount_blob=files[ROOT]["ce_blob"], helper_blob=helper["ce_blob"],
                                schema_sha256=graphql_inventory.CE_SOURCE, mutation_roots=len(schema),
                                sources=len(sources), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
