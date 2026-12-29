"""Trace single-owner CE mutation specs to their reviewed T03 fields without running examples."""

from collections import Counter
import os

import ce_sources
import graphql_inventory
import graphql_mutation_helpers as helpers
import graphql_mutations as mutations
import inventory
import ledger
import ruby_sources
import ui_bindings

DIRECTORY = "spec/graphql/mutations/"
PINS = {
    "spec/support/matchers/graphql_matchers.rb": "1a4067869a7b3f223815431f0c865c9732ab2582",
    "spec/spec_helper.rb": "9d5836769f61a8de124919d76f1831301e8dc234",
    "spec/support/helpers/graphql_helpers.rb": "bdc367dacd35e14131173413088531473be8996f",
}
UNRESOLVED = (helpers.DYNAMIC - {"include"}) | {
    "shared_context", "shared_examples", "shared_examples_for", "include_examples", "include_context",
    "it_should_behave_like", "it_behaves_like", "graphql_mutation", "graphql_query", "post_graphql",
    "post_graphql_mutation", "resolve_field", "eager_resolve", "stub_const", "const_get", "require", "load",
    "skip", "pending", "xcontext", "xit", "get", "post", "put", "patch", "delete",
}


def check_dependencies(rows):
    for path, oid in PINS.items():
        row = rows.get(path)
        ledger.require(row and inventory.key(row) == ("ce_spec", path) and row["ce_blob"] == oid
                       and row["ce_source"] == path + "#L1", "changed CE spec helper")


def nodes(node):
    if not isinstance(node, list) or not node:
        return
    if isinstance(node[0], str):
        yield node
    for child in node:
        yield from nodes(child)


def group(tree):
    match tree:
        case ["program", [
                ["command", ["@ident", "require", _], ["args_add_block", [
                    ["string_literal", ["string_content", ["@tstring_content", "spec_helper", _]]]], False]],
                ["method_add_block", ["command_call", ["var_ref", ["@const", "RSpec", _]], ["@period", ".", _],
                    ["@ident", "describe", [line, _]], ["args_add_block", [ref, *options], False]],
                    ["do_block", None, ["bodystmt", body, None, None, None]]]]]:
            match options:
                case [] | [["bare_assoc_hash", [["assoc_new", ["@label", "feature_category:", _],
                               ["symbol_literal", ["symbol", ["@ident", _, _]]]]]]]:
                    return mutations.constant(ref), line, body
    return None


def block(node):
    match node:
        case (["method_add_block", call, ["do_block", None, ["bodystmt", body, None, None, None]]]
              | ["method_add_block", call, ["brace_block", None, body]]):
            match call:
                case (["command", ["@ident", name, [line, _]], ["args_add_block", args, False]]
                      | ["method_add_arg", ["fcall", ["@ident", name, [line, _]]],
                         ["arg_paren", ["args_add_block", args, False]]]):
                    return name, line, args, body
                case ["method_add_arg", ["fcall", ["@ident", name, [line, _]]], []]:
                    return name, line, [], body
    return None


def constructor(node):
    match node:
        case ["method_add_arg", ["call", ["vcall", ["@ident", "described_class", _]], ["@period", ".", _],
                                  ["@ident", "new", [line, _]]], ["arg_paren", ["args_add_block", [
                                  ["bare_assoc_hash", pairs]], False]]]:
            labels = [p[1][1] for p in pairs if p[0] == "assoc_new" and p[1][0] == "@label"]
            if len(pairs) == 3 and labels == ["object:", "context:", "field:"]:
                return line
    return None


def scopes(body, examples, factories, *, outer=True):
    """A nested class description or a shadowed factory can change the receiver."""
    for node in body:
        parsed = block(node)
        if not parsed:
            return False
        name, line, args, children = parsed
        if name in ("describe", "context"):
            match args:
                case [["string_literal", ["string_content", ["@tstring_content", _, _]]], *_]:
                    if not scopes(children, examples, factories, outer=False):
                        return False
                case _:
                    return False
        elif name in ("it", "specify"):
            if any(n[0] == "fcall" and n[1][:2] == ["@ident", "expect"] for n in nodes(children)):
                examples.append(line)
        elif name in ("subject", "let", "let!", "let_it_be", "let_it_be_with_reload", "let_it_be_with_refind"):
            match args:
                case [] if name == "subject":
                    continue
                case [["symbol_literal", ["symbol", ["@ident", key, _]]], *_] if key != "described_class":
                    if key == "mutation":
                        if not outer or factories or name not in ("let", "subject") or len(args) != 1 or len(children) != 1:
                            return False
                        factories.append(constructor(children[0]))
                case _:
                    return False
        elif name not in ("before", "before_all", "after", "after_all"):
            return False
    return True


def resolve_calls(body, factory):
    calls = []
    for node in nodes(body):
        match node:
            case ["@const", "Mutations" | "RSpec", _] | ["class" | "module" | "def" | "defs" | "sclass" | "alias", *_]:
                return None
            case ["call", receiver, ["@period", ".", _], ["@ident", "resolve", [line, _]]]:
                if created := constructor(receiver):
                    calls.append(dict(via="constructor", line=line, constructor=created))
                elif receiver[0] == "vcall" and receiver[1][:2] == ["@ident", "mutation"] and factory:
                    calls.append(dict(via="mutation", line=line, constructor=factory))
                else:
                    return None
            case (["command" | "fcall", ["@ident", "resolve", _], *_]
                  | ["command_call" | "call", _, _, ["@ident", "resolve", _], *_]
                  | ["@label", "skip:" | "pending:" | "described_class:", _]):
                return None
    return calls


def expectation(node):
    """Match expect(value).to matcher(argument) with one positional argument on each side."""
    match node:
        case ["command_call", ["method_add_arg", ["fcall", ["@ident", "expect", _]],
              ["arg_paren", ["args_add_block", [value], False]]], ["@period", ".", _], ["@ident", "to", _],
              ["args_add_block", [["method_add_arg", ["fcall", ["@ident", name, [line, _]]],
                ["arg_paren", ["args_add_block", [argument], False]]]], False]]:
            return value, name, argument, line
    return None


def permission_example(node, body):
    if sum(name == "authorize" for name in ruby_sources.identifiers(body)) != 1:
        return None
    match block(node):
        case ("specify", line, [], [expr]):
            match expectation(expr):
                case (["vcall", ["@ident", "described_class", _]], "require_graphql_authorizations",
                      ["symbol_literal", ["symbol", ["@ident", permission, _]]], matcher_line):
                    match list(mutations.commands(body, "authorize")):
                        case [(source, [["symbol_literal", ["symbol", ["@ident", name, _]]]])] if permission == name:
                            return dict(expectation_lines=[line], calls=[], authorization=dict(
                                permission=name, line=source, matcher_line=matcher_line))
    return None


def matches_name(statements, name):
    mentions = sum(ident == "graphql_name" for ident in ruby_sources.identifiers(statements))
    if not mentions:
        return True
    for node in nodes(statements):
        match expectation(node):
            case (["call", ["vcall", ["@ident", "described_class", _]], ["@period", ".", _],
                   ["@ident", "graphql_name", _]], "eq",
                  ["string_literal", ["string_content", ["@tstring_content", expected, _]]], _) if expected == name:
                mentions -= 1
    return not mentions


def declaration(tree, proof, implementation):
    parsed = group(tree)
    if not parsed:
        return None
    owner, line, body = parsed
    if owner != proof["owner"]:
        return None
    match body:
        case [["command", ["@ident", "include", _], ["args_add_block", [
                ["var_ref", ["@const", "GraphqlHelpers", _]]], False]], *statements]:
            examples, factories = [], []
            if (UNRESOLVED.intersection(ruby_sources.identifiers(statements))
                    or not scopes(statements, examples, factories) or not examples
                    or not matches_name(statements, proof["graphql_name"])):
                return None
            if calls := resolve_calls(statements, factories[0] if factories else None):
                return dict(line=line, expectation_lines=examples, calls=calls)
        case [example]:
            if evidence := permission_example(example, implementation):
                return dict(line=line, **evidence)
    return None


def propose(files, methods, roots, schema, trees, reviewed, specs, spec_trees):
    names = Counter(key.rsplit("@", 1)[0] for key in methods)
    anchors = {}
    for path, original, proof, body, _ in helpers.mounted_resolvers(files, roots, schema, trees):
        if (path.startswith(mutations.DIRECTORY) and path.endswith(".rb")
                and helpers.reviewed_resolver(path, original, proof, files, methods, names, reviewed)):
            spec = DIRECTORY + path.removeprefix(mutations.DIRECTORY).removesuffix(".rb") + "_spec.rb"
            ledger.require(spec not in anchors, "ambiguous spec ownership")
            anchors[spec] = proof, body
    patches, evidence, skipped = [], [], Counter()
    seen = set()
    for path, tree in spec_trees:
        ledger.require(path in specs and path not in seen, "duplicate or unknown mutation spec")
        seen.add(path)
        if path not in anchors:
            skipped["no_reviewed_resolver"] += 1
            continue
        proof, implementation = anchors[path]
        row = specs[path]
        original = dict(ce_sources.source_row("spec", path, path, 1), ce_blob=row["ce_blob"])
        if (row != original or inventory.key(row) in reviewed or row["domain"] != proof["family"]
                or row["routing_hint"] in ("reviewed", "unclassified")):
            skipped["reserved"] += 1
            continue
        site = declaration(tree, proof, implementation)
        if not site:
            skipped["no_direct_spec"] += 1
            continue
        patch = ui_bindings.proposal(row, disposition="linked", target=proof["target"])
        patches.append(patch)
        evidence.append(proof | patch | site | dict(ce_blob=row["ce_blob"], implementation_blob=proof["ce_blob"],
                                                     resolver_id=proof["id"]+"#resolve@1"))
    ledger.require(seen == specs.keys(), "missing mutation specs")
    return patches, evidence, skipped


def run(args):
    lock, prior, reviews, reviewed, rows, schema, files, helper = mutations.draft(args, extra_kinds=("ce_spec",))
    check_dependencies(rows["ce_spec"])
    entry = rows["ce_graphql"][mutations.ROOT]
    trees = ruby_sources.trees(args.ce_source, {mutations.ROOT: entry, **files})
    specs = {p: row for p, row in rows["ce_spec"].items() if p.startswith(DIRECTORY) and p.endswith("_spec.rb")}
    patches, evidence, skipped = propose(files, rows["ce_method"], rows["graphql_roots"], schema, trees, reviewed,
                                         specs, ruby_sources.trees(args.ce_source, specs))
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped, dependencies=PINS,
                                mount_blob=entry["ce_blob"], helper_blob=helper["ce_blob"],
                                schema_sha256=graphql_inventory.CE_SOURCE, mutation_roots=len(schema),
                                sources=len(specs), requests_executed=0, examples_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
