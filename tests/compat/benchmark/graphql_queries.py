"""F01. Review direct CE query resolver declarations against the pinned Query schema."""
from collections import Counter
import os
import re

import graphql_inventory
import graphql_mutations as ruby
import inventory
import ledger
import ruby_sources
import ui_bindings

ROOT = "app/graphql/types/query_type.rb"
DIRECTORY = "app/graphql/resolvers/"
OPTIONS = {"resolver:", "null:", "description:", "experiment:", "deprecated:", "calls_gitaly:",
           "complexity:", "extras:", "max_page_size:", "scopes:"}


def constant(node):
    if node[0] == "top_const_ref" and node[1][0] == "@const":
        return node[1][1]
    if node[0] == "const_path_ref" and node[2][0] == "@const":
        prefix = constant(node[1])
        if prefix:
            return prefix+"::"+node[2][1]
    return ruby.constant(node)


def field_key(node):
    if node[0] == "symbol_literal" and node[1][0] == "symbol" and node[1][1][0] == "@ident":
        name = node[1][1][1]
        if re.fullmatch("[a-z][a-z0-9]*(?:_[a-z][a-z0-9]*)*", name):
            first, *suffix = name.split("_")
            return "Query."+first+"".join(part.capitalize() for part in suffix)
    return None


def mounts(tree):
    (owner, _, body), = ruby_sources.classes(tree[1])
    ledger.require(owner == "Types::QueryType" and ruby.literal_name(body) == (5, "Query"), "wrong Query type")
    keys, owners = Counter(), Counter()
    direct = {}
    # Block fields can make a name ambiguous even when we cannot link the block itself.
    for node in body:
        call = node[1] if node[0] == "method_add_block" else node
        for line, args in ruby.commands([call], "field"):
            key = field_key(args[0])
            keys[key] += 1
            if args[-1][0] != "bare_assoc_hash":
                continue
            pairs = args[-1][1]
            labels = [pair[1][1] for pair in pairs if pair[0] == "assoc_new" and pair[1][0] == "@label"]
            resolvers = [constant(pair[2]) for pair in pairs if pair[0] == "assoc_new"
                         and pair[1][:2] == ["@label", "resolver:"]]
            owners.update(resolvers)
            if (not key or node[0] != "command" or len(args) not in (2, 3) or len(resolvers) != 1
                    or len(pairs) != len(set(labels)) or not set(labels) <= OPTIONS):
                continue
            resolver = resolvers[0]
            options = dict(zip(labels, (pair[2] for pair in pairs), strict=True))
            null = options.get("null:")
            if (resolver and resolver.startswith("Resolvers::") and null and null[0] == "var_ref"
                    and null[1][0] == "@kw" and null[1][1] in ("true", "false")):
                direct[resolver] = (key, line, null[1][1] == "true")
    return {name: record for name, record in direct.items() if owners[name] == keys[record[0]] == 1}


def declarations(repo, sources, entry):
    files = {ROOT: entry, **sources}
    return parsed_declarations(ruby_sources.trees(repo, files))


def parsed_declarations(trees):
    found, mounted = {}, {}
    for path, tree in trees:
        if path == ROOT:
            mounted = mounts(tree)
            continue
        classes = list(ruby_sources.classes(tree[1]))
        if len(classes) == 1:
            owner, _, body = classes[0]
            found[path] = (owner, ruby.resolver(body))
    ledger.require(mounted, "no literal query fields")
    return found, mounted


def fields(schema):
    raw = schema["data"]["__schema"]
    ledger.require(raw["queryType"]["name"] == "Query", "unexpected query root")
    query, = [item for item in raw["types"] if item["name"] == "Query"]
    return ledger.unique(("Query."+field["name"], field["type"]["kind"] != "NON_NULL")
                         for field in query["fields"])


def propose(sources, methods, roots, schema, declared, mounted, reviewed):
    owners = Counter(name for name, _ in declared.values())
    patches, evidence, skipped = [], [], Counter()
    for path, row in sorted(sources.items()):
        if not ruby.available(row, reviewed) or row["ce_source"] != path+"#L1":
            skipped["reserved"] += 1
            continue
        if path not in declared:
            skipped["no_class"] += 1
            continue
        owner, line = declared[path]
        if owners[owner] != 1 or owner not in mounted:
            skipped["no_unique_field"] += 1
            continue
        key, mount, nullable = mounted[owner]
        target = roots.get(key)
        if (schema.get(key) is not nullable or not target or target["domain"] != row["domain"]
                or target["suite"] != "T03" or target["disposition"] != "required"
                or target["exclusion"] is not None or target["required_legs"] != list(ledger.LEGS)):
            skipped["no_exact_target"] += 1
            continue
        ledger.require(inventory.key(row) == ("ce_graphql", path) and inventory.key(target) == ("graphql_roots", key),
                       "inconsistent query identity")
        link = ["graphql_roots", key]
        proposal = ui_bindings.proposal(row, disposition="linked", target=link)
        method = ruby.method_source(path, row | proposal, key, methods, {path: line}, reviewed)
        for source, anchor in ((row, 1), (method, line)):
            if source is None:
                continue
            patch = proposal if source is row else ui_bindings.proposal(source, disposition="linked", target=link)
            patches.append(patch)
            evidence.append(dict(patch, family=row["domain"], owner=owner, line=anchor, mount_line=mount,
                                 nullable=nullable, ce_blob=row["ce_blob"], schema_blob=target["ce_blob"],
                                 schema_source=target["ce_source"], source_only=True))
    return patches, evidence, skipped


def run(args):
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, ("ce_graphql", "graphql_roots", "ce_method"))
    pinned, validated, context = graphql_inventory.read_plan(args.scope, args.ce_source)
    schema = fields(context["schema"])
    ledger.require(lock == pinned and schema.keys() == {k for k in validated if k.startswith("Query.")},
                   "query register changed")
    files = rows["ce_graphql"]
    sources = {p: row for p, row in files.items() if p.startswith(DIRECTORY) and p.endswith(".rb")}
    declared, mounted = declarations(args.ce_source, sources, files[ROOT])
    patches, evidence, skipped = propose(sources, rows["ce_method"], rows["graphql_roots"], schema,
                                         declared, mounted, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped,
                                mount_blob=files[ROOT]["ce_blob"], schema_sha256=graphql_inventory.CE_SOURCE,
                                query_roots=len(schema), sources=len(sources), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
