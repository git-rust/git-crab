"""Review CE mutation finders called through the pinned authorization concern."""
from collections import Counter
import os

import ce_sources
import graphql_inventory
import graphql_mutation_helpers as helpers
import graphql_mutations as mutations
import graphql_queries as queries
import inventory
import ledger
import ruby_sources

BASE = "app/graphql/mutations/base_mutation.rb"
AUTH = "lib/gitlab/graphql/authorize/authorize_resource.rb"
# BaseMutation includes the forwarding concern and three class-method mixins.
# Timelogs::Base contributes only field metadata and a response helper.
PINS = {
    BASE: "b9c9e6bcb5b2df6144b45c61b80436de8a6a26d5",
    AUTH: "92d02fced8564ede150cf0d21e5dd552a656b0d9",
    "lib/gitlab/graphql/version_filter/future_field_fallback.rb": "1986f16829d0d28cc377604a92342881c7346c11",
    "lib/gitlab/graphql/authz/authorize_granular_token.rb": "9a116a4f19009ef4c580232275162a46a618c7ee",
    "lib/gitlab/graphql/copy_field_description.rb": "e6e6b76e90e7035371611f919dc55b2812e04dde",
    "app/graphql/mutations/timelogs/base.rb": "12c06d5e66265c22bba873274bd63204f486c9df",
    "app/graphql/mutations/concerns/mutations/resolves_group.rb": "11d7b34217def8da168c96b62ea864144173aec8",
    "app/graphql/mutations/concerns/mutations/resolves_namespace.rb": "35009623c6973abb30e73c0941504899aa4e1550",
    "app/graphql/resolvers/concerns/resolves_project.rb": "b2ee7d7e85059891b34745a50f1968eb110c0580",
}
RESOURCE = "Gitlab::Graphql::Authorize::AuthorizeResource"
INCLUDES = {"Mutations::ResolvesGroup", "Mutations::ResolvesNamespace", "ResolvesNamespace",
            "ResolvesProject", RESOURCE}


def check_dependencies(rows):
    for path, oid in PINS.items():
        kind = "ce_" + ce_sources.family(path)
        row = rows[kind][path]
        ledger.require(inventory.key(row) == (kind, path) and row["ce_blob"] == oid and row["ce_source"] == path+"#L1",
                       "changed finder dependency")


def parameters(signature):
    if signature[0] == "paren":
        signature = signature[1]
    match signature:
        case ["params", [["@ident", _, _]], None, None, None, None, None, None]:
            return ["positional"]
        case ["params", None, None, None, None, labels, None, None] if labels:
            names = []
            for item in labels:
                match item:
                    case [["@label", name, _], False | ["var_ref", ["@kw", "nil", _]]] if name not in names:
                        names.append(name)
                    case _:
                        return None
            return names
    return None


def arguments(args):
    match args:
        case [["var_ref", ["@ident", _, _]]]:
            return ["positional"]
        case [["aref", ["var_ref", ["@ident", _, _]], ["args_add_block",
               [["symbol_literal", ["symbol", ["@ident", _, _]]]], False]]]:
            return ["positional"]
        case [["bare_assoc_hash", pairs]]:
            labels = []
            for pair in pairs:
                match pair:
                    case ["assoc_new", ["@label", name, _], ["var_ref", ["@ident", _, _]]]:
                        labels.append(name)
                    case _:
                        return None
            return labels
    return None


def trace(body, ancestors):
    if list(ancestors) not in ([helpers.BASE], ["Mutations::Timelogs::Base", helpers.BASE]):
        return
    direct = [line for line, args in mutations.commands(ancestors[helpers.BASE], "include")
              if len(args) == 1 and queries.constant(args[0]) == RESOURCE]
    if direct != [7]:
        return
    inherited = set(ruby_sources.identifiers(list(ancestors.values())))
    counts = Counter(ruby_sources.identifiers(body))
    if (any(counts[name] != 1 for name in ("resolve", "authorized_find!", "find_object"))
            or (helpers.DYNAMIC - {"include"}).intersection(counts)
            or {"resolve", "authorized_find!", "find_object"}.intersection(inherited)):
        return
    includes = []
    private = False
    statements, signature, line = [], None, None
    for node in body:
        match node:
            case ["command", ["@ident", name, _], _] if name in helpers.METADATA:
                continue
            case ["command", ["@ident", "include", _], ["args_add_block", [arg], False]]:
                module = queries.constant(arg)
                if module not in INCLUDES or module in includes:
                    return
                includes.append(module)
            case ["assign", ["var_field", ["@const", _, _]], value] if queries.constant(value):
                continue
            case ["assign", ["var_field", ["@const", _, _]], ["aref", ref, _]] if (
                    queries.constant(ref) == "Types::GlobalIDType"):
                continue
            case ["vcall", ["@ident", "private", _]]:
                private = True
            case ["def", ["@ident", "resolve", _], _, ["bodystmt", statements, _, None, None]] if not private:
                continue
            case ["def", ["@ident", "find_object", [line, _]], signature, ["bodystmt", nodes, None, None, None]]:
                if not any(n != ["void_stmt"] for n in nodes):
                    return
            case ["def", ["@ident", name, _], _, _] if name not in helpers.HOOKS:
                continue
            case _:
                return
    if not signature or counts["include"] != len(includes) or not (params := parameters(signature)):
        return
    for node in statements:
        match node:
            case ["assign", ["var_field", ["@ident", _, _]], ["method_add_arg",
                  ["fcall", ["@ident", "authorized_find!", [call_line, _]]],
                  ["arg_paren", ["args_add_block", args, False]]]] if arguments(args) == params:
                yield [dict(name="find_object", line=line, call_line=call_line, arguments=params,
                            included_at=BASE+"#L7", via=AUTH+"#L57", concerns=includes)]


def run(args):
    lock, prior, reviews, reviewed, rows, schema, sources, helper = mutations.draft(args)
    check_dependencies(rows)
    entry = rows["ce_graphql"][mutations.ROOT]
    trees = ruby_sources.trees(args.ce_source, {mutations.ROOT: entry, **sources})
    methods = {k: row for k, row in rows["ce_method"].items() if k.startswith(mutations.DIRECTORY)}
    patches, evidence, skipped = helpers.propose(sources, methods, rows["graphql_roots"], schema, trees,
                                                 reviewed, trace=trace)
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped,
                                mount_blob=entry["ce_blob"], helper_blob=helper["ce_blob"], dependencies=PINS,
                                schema_sha256=graphql_inventory.CE_SOURCE, mutation_roots=len(schema),
                                sources=len(methods), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
