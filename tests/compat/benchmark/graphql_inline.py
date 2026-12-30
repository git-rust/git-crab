"""Review the CE Query methods that implement fields without a resolver class."""
from collections import Counter, defaultdict
import os

import graphql_inventory
import graphql_mutations as ruby
import graphql_queries as query
import inventory
import ledger
import ruby_sources
import ui_bindings

# Reviewed field line, method line and required Ruby keywords in this exact CE type.
BLOB = "bdfd025ac1f6db6d05f2663afed19449a7ad5f4d"
INLINE = {
    "ci_application_settings": (27, 352, ()),
    "ci_pipeline_stage": (37, 372, ("id",)),
    "container_repository": (70, 344, ("id",)),
    "current_user": (78, 348, ()),
    "design_management": (82, 323, ()),
    "issue": (105, 327, ("id",)),
    "merge_request": (122, 335, ("id",)),
    "milestone": (139, 339, ("id", "lookahead")),
    "note": (150, 331, ("id",)),
    "query_complexity": (184, 368, ()),
}


def keywords(signature):
    if signature[0] == "paren":
        signature = signature[1]
    match signature:
        case ["params", None, None, None, None, pairs, None, None]:
            names = []
            for item in pairs or []:
                match item:
                    case [["@label", name, *_], False] if name.endswith(":"):
                        names.append(name[:-1])
                    case _:
                        return None
            return tuple(names)
    return None


def nullable(args):
    if len(args) != 3 or args[-1][0] != "bare_assoc_hash":
        return None
    labels = {}
    for pair in args[-1][1]:
        match pair:
            case ["assoc_new", ["@label", key, *_], value] if key not in labels:
                labels[key] = value
            case _:
                return None
    if not labels.keys() <= {"null:", "description:", "extras:", "experiment:", "scopes:"}:
        return None
    match labels.get("null:"):
        case ["var_ref", ["@kw", ("true" | "false") as value, *_]]:
            return value == "true"
    return None


def declarations(tree):
    (owner, _, body), = ruby_sources.classes(tree[1])
    ledger.require(owner == "Types::QueryType" and ruby.literal_name(body) == (5, "Query"), "wrong Query type")
    fields, methods = defaultdict(list), defaultdict(list)
    for node in body:
        if node[0] == "def" and node[1][0] == "@ident":
            methods[node[1][1]].append((node[1][2][0], keywords(node[2])))
        call = node[1] if node[0] == "method_add_block" else node
        for line, args in ruby.commands([call], "field"):
            if key := query.field_key(args[0]):
                fields[key].append((args[0][1][1][1], line, nullable(args)))
    return fields, methods


def propose(source, rows, roots, schema, tree, reviewed):
    ledger.require(inventory.key(source) == ("ce_graphql", query.ROOT) and source["ce_blob"] == BLOB
                   and source["ce_source"] == query.ROOT+"#L1", "unexpected Query source")
    fields, methods = declarations(tree)
    changes, evidence, skipped = [], [], Counter()
    for name, (mount, line, arguments) in INLINE.items():
        first, *parts = name.split("_")
        key = "Query."+first+"".join(part.capitalize() for part in parts)
        null = schema.get(key)
        if (type(null) is not bool or fields[key] != [(name, mount, null)]
                or methods[name] != [(line, arguments)]):
            skipped["declaration"] += 1
            continue
        path = query.ROOT+"#"+name
        method, target = rows.get(path+"@1"), roots.get(key)
        if (not method or path+"@2" in rows or inventory.key(method) != ("ce_method", path+"@1")
                or not ruby.available(method, reviewed) or method["ce_source"] != f"{query.ROOT}#L{line}"):
            skipped["unavailable"] += 1
            continue
        if (not target or inventory.key(target) != ("graphql_roots", key)
                or target["domain"] != method["domain"] or target["suite"] != "T03"
                or target["disposition"] != "required" or target["required_legs"] != list(ledger.LEGS)
                or target["exclusion"] is not None):
            skipped["no_exact_target"] += 1
            continue
        patch = ui_bindings.proposal(method, disposition="linked", target=["graphql_roots", key])
        changes.append(patch)
        evidence.append(dict(patch, family=method["domain"], owner="Types::QueryType", line=line,
                             mount_line=mount, keywords=list(arguments), nullable=null, ce_blob=BLOB,
                             schema_blob=target["ce_blob"], schema_source=target["ce_source"], source_only=True))
    return changes, evidence, skipped


def run(args):
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, ("ce_graphql", "graphql_roots", "ce_method"))
    pinned, validated, context = graphql_inventory.read_plan(args.scope, args.ce_source)
    schema = query.fields(context["schema"])
    ledger.require(pinned == lock and schema.keys() == {k for k in validated if k.startswith("Query.")},
                   "query register changed")
    source = rows["ce_graphql"][query.ROOT]
    (_, tree), = ruby_sources.trees(args.ce_source, {query.ROOT: source})
    changes, evidence, skipped = propose(source, rows["ce_method"], rows["graphql_roots"], schema, tree, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, changes, evidence, skipped, mount_blob=BLOB,
                                schema_sha256=graphql_inventory.CE_SOURCE, requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
