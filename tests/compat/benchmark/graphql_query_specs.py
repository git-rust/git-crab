"""Trace pinned RSpec expectations to a unique reviewed Query resolver."""
from collections import Counter
import os

import ce_sources
import graphql_inventory
import graphql_mutation_helpers as helpers
import graphql_mutation_specs as specs
import graphql_queries as queries
import inventory
import ledger
import ruby_sources
import ui_bindings

DIRECTORY = "spec/graphql/resolvers/"

LAZINESS = "lib/gitlab/graphql/laziness.rb"
LAZINESS_BLOB = "749d832919d11f5897b2132f3b44907c838500ec"
ERROR_HELPER = "expect_graphql_error_to_be_created"
ERRORS = {"Gitlab::Graphql::Errors::ArgumentError", "Gitlab::Graphql::Errors::ResourceNotAvailable"}


def check_laziness(rows):
    row = rows.get(LAZINESS)
    ledger.require(row and inventory.key(row) == ("ce_library", LAZINESS) and row["ce_blob"] == LAZINESS_BLOB
                   and row["ce_source"] == LAZINESS+"#L1", "changed CE laziness helper")


def connection(node):
    match node:
        case ["call", ["const_path_ref", ["var_ref", ["@const", "Types", _]], ["@const", name, _]],
              ["@period", ".", _], ["@ident", "connection_type", _]]:
            return name
    return None


def nullable_type(tree):
    match list(ruby_sources.classes(tree[1])):
        case [(_, _, body)] if Counter(ruby_sources.identifiers(body))["type"] == 1:
            match list(queries.ruby.commands(body, "type")):
                case [(_, [value, ["bare_assoc_hash", [["assoc_new", ["@label", "null:", _],
                                                       ["var_ref", ["@kw", "true", _]]]]]])]:
                    return connection(value)
    return None


def matcher(node, nullable):
    """Distinguish two literal matchers from mixins and resolver invocations."""
    match node:
        case ["command_call", ["method_add_arg", ["fcall", ["@ident", "expect", _]],
              ["arg_paren", ["args_add_block", [value], False]]], ["@period", ".", _],
              ["@ident", op, _], ["args_add_block", [["method_add_arg", ["fcall", ["@ident", name, _]],
              ["arg_paren", ["args_add_block", [argument], False]]]], False]]:
            match name, op, value, argument:
                case "include", "to" | "not_to", ["var_ref", ["@ident", _, _]], ["vcall", ["@ident", _, _]]:
                    return "include"
                case "have_nullable_graphql_type", "to", ["vcall", ["@ident", "described_class", _]], _:
                    if nullable and connection(argument) == nullable:
                        return "type"
    return None


def error_block(node):
    # The pinned GraphqlHelpers method checks the class and message of the yielded return value.
    match specs.block(node):
        case (name, line, args, [value]) if name == ERROR_HELPER:
            match args:
                case [kind] | [kind, ["string_literal", ["string_content", ["@tstring_content", _, _]]]]:
                    if queries.constant(kind) in ERRORS:
                        match value:
                            case ["vcall", _] | ["method_add_arg", ["fcall", ["@ident", _, _]], _]:
                                return root(value), line
    return None, None


def helper_line(node, laziness):
    match node:
        case ["method_add_arg", ["fcall", ["@ident", "force", _]],
              ["arg_paren", ["args_add_block", [value], False]]] if laziness:
            return resolve_line(value)
    return resolve_line(node)


def resolve_line(node):
    match node:
        case ["method_add_arg", ["fcall", ["@ident", "resolve", [line, _]]],
              ["arg_paren", ["args_add_block", [["vcall", ["@ident", "described_class", _]], *args], False]]]:
            if not args:
                return line
            match args:
                case [["bare_assoc_hash", pairs]]:
                    keys = [p[1][1] for p in pairs if p[0] == "assoc_new" and p[1][0] == "@label"]
                    if len(set(keys)) == len(pairs) and set(keys) <= {"args:", "obj:", "ctx:", "lookahead:"}:
                        return line
    return None


def root(node):
    """Follow a simple receiver chain without searching unrelated arguments."""
    while node[0] == "call" and node[2][:2] == ["@period", "."]:
        node = node[1]
    match node:
        case ["vcall", ["@ident", name, _]]:
            return name
        case ["method_add_arg", ["fcall", ["@ident", name, _]], _] if name.startswith("resolve_"):
            return name
        case ["method_add_arg", ["fcall", ["@ident", "force", _]],
              ["arg_paren", ["args_add_block", [inner], False]]]:
            return root(inner)
    return resolve_line(node)


def assertion(node, binding):
    match node:
        case ["command_call" | "call", receiver, ["@period", ".", _], ["@ident", "to" | "not_to", _], *_]:
            match receiver:
                case ["vcall", ["@ident", "is_expected", _]]:
                    return "subject"
                case ["method_add_arg", ["fcall", ["@ident", "expect", _]],
                      ["arg_paren", ["args_add_block", [value], False]]]:
                    if binding:
                        while value[0] == "call" and value[2][:2] == ["@period", "."]:
                            value = value[1]
                        if value[0] == "var_ref" and value[1][:2] == ["@ident", binding[0]]:
                            return binding[1]
                    return root(value)
    return None


def witnesses(body, bindings):
    """Carry subject bindings into nested groups, never into their siblings."""
    names, examples, groups = dict(bindings), [], []
    for node in body:
        parsed = specs.block(node)
        if not parsed:
            return
        name, line, args, children = parsed
        if name in ("describe", "context"):
            if not args or args[0][0] != "string_literal":
                return
            groups.append(children)
        elif name == "subject":
            match args:
                case []:
                    subject = "subject"
                case [["symbol_literal", ["symbol", ["@ident", subject, _]]]]:
                    pass
                case _:
                    return
            if (len(children) != 1 or subject in ("described_class", "is_expected", "resolve")
                    or subject in bindings):
                return
            ref = root(children[0])
            dest = names.get(ref, ref)
            if type(dest) is not int:
                return
            names["subject"] = names[subject] = dest
        elif name in ("it", "specify"):
            examples.append((line, children))
        elif name not in ("let", "let!", "let_it_be", "let_it_be_with_reload", "let_it_be_with_refind",
                          "before", "after", "before_all", "after_all"):
            return
    for line, expressions in examples:
        binding = None
        match expressions:
            case [["assign", ["var_field", ["@ident", variable, _]], value], *rest] if resolve_line(value):
                if any(node[0] == "var_field" and node[1][:2] == ["@ident", variable]
                       for node in specs.nodes(rest)):
                    continue
                binding = variable, resolve_line(value)
                expressions = rest
        for expr in expressions:
            ref, helper = error_block(expr)
            if helper is None:
                ref = assertion(expr, binding)
            dest = names.get(ref, ref)
            if type(dest) is int:
                yield line, dest, helper
    for children in groups:
        yield from witnesses(children, names)


def declaration(tree, owner, nullable=None):
    parsed = specs.group(tree)
    if not parsed or parsed[0] != owner:
        return None
    _, line, body = parsed
    match body:
        case [["command", ["@ident", "include", _], ["args_add_block", [
                ["var_ref", ["@const", "GraphqlHelpers", _]]], False]], *statements]:
            pass
        case _:
            return None
    laziness = False
    match statements:
        case [["command", ["@ident", "include", _], ["args_add_block", [mixin], False]], *rest] if (
                queries.constant(mixin) == "Gitlab::Graphql::Laziness"):
            statements, laziness = rest, True
    identifiers = Counter(ruby_sources.identifiers(statements))
    if (specs.UNRESOLVED | {"allow_any_instance_of"}).intersection(identifiers):
        return None
    helpers_by_name = {}
    match statements:
        case [*other, ["def", ["@ident", name, _], _, ["bodystmt", [expr], None, None, None]]] if (
                name.startswith("resolve_") and helper_line(expr, laziness)):
            helpers_by_name[name] = helper_line(expr, laziness)
            if any(n[0] in ("def", "defs", "class", "module", "sclass") for n in specs.nodes(expr)):
                return None
            match other:
                case [*previous, ["vcall", ["@ident", "private", _]]]:
                    other = previous
            statements = other
    calls = []
    protected = {"expect", "force", ERROR_HELPER, "have_nullable_graphql_type"}
    subjects = {"described_class", "resolve", "subject", "is_expected", *protected, *helpers_by_name}
    matchers = Counter()
    locals_ = set()
    for node in specs.nodes(statements):
        match node:
            case (["@const", "Resolvers" | "RSpec", _] | ["class" | "module" | "def" | "defs" | "sclass" | "alias", *_]
                  | ["@label", "skip:" | "pending:" | "described_class:", _]):
                return None
            case ["method_add_block", *_]:
                match specs.block(node):
                    case (name, _, _, _) if name in ("fdescribe", "fcontext", "fit", "xdescribe", "xspecify"):
                        return None
                    case ("subject", _, [["symbol_literal", ["symbol", ["@ident", key, _]]]], _):
                        if key in protected:
                            return None
                        subjects.add(key)
                    case ("it" | "specify", _, _, children):
                        matchers.update(matcher(expr, nullable) for expr in children)
                    case (name, _, [["symbol_literal", ["symbol", ["@ident", key, _]]], *_], _) if name.startswith("let"):
                        locals_.add(key)
        if call := resolve_line(node):
            calls.append(call)
    calls.extend(helpers_by_name.values())
    if (locals_ & subjects or not calls or len(calls) != identifiers["resolve"]
            or identifiers["include"] != matchers["include"]
            or len(calls) + matchers["type"] != identifiers["described_class"]):
        return None
    pairs = set(witnesses(statements, helpers_by_name))
    if len(calls) != len(set(calls)) or set(calls) != {call for _, call, _ in pairs}:
        return None
    errors = sorted((n, helper, call) for n, call, helper in pairs if helper is not None)
    proof = dict(line=line, call_lines=sorted(calls), expectation_lines=sorted({n for n, _, _ in pairs}))
    if matchers["type"]:
        proof["nullable_connection"] = "Types::"+nullable+".connection_type"
    if errors:
        proof["error_blocks"] = [dict(example_line=n, helper_line=h, call_line=c) for n, h, c in errors]
    return proof


def propose(files, methods, roots, schema, trees, reviewed, specs_by_path, spec_trees):
    nullable = {}

    def declarations():
        for path, tree in trees:
            nullable[path] = nullable_type(tree)
            yield path, tree

    declared, mounted = queries.parsed_declarations(declarations())
    originals = {p: dict(ce_sources.source_row("graphql", p, p, 1), ce_blob=row["ce_blob"])
                 for p, row in files.items()}
    _, proofs, _ = queries.propose(originals, {}, roots, schema, declared, mounted, set())
    names = Counter(key.rsplit("@", 1)[0] for key in methods)
    by_spec = {}
    for proof in proofs:
        path = proof["id"]
        resolver = declared[path][1]
        if (resolver and roots[proof["target"][1]]["routing_hint"] != "unclassified"
                and helpers.reviewed_resolver(path, originals[path], dict(proof, resolver_line=resolver),
                                              files, methods, names, reviewed)):
            spec = DIRECTORY + path.removeprefix(queries.DIRECTORY).removesuffix(".rb") + "_spec.rb"
            ledger.require(spec not in by_spec, "ambiguous query ownership")
            by_spec[spec] = dict(proof, resolver_id=path+"#resolve@1", resolver_line=resolver)
    patches, anchors, skipped, seen = [], [], Counter(), set()
    for path, tree in spec_trees:
        ledger.require(path in specs_by_path and path not in seen, "duplicate or unknown resolver spec")
        seen.add(path)
        proof = by_spec.get(path)
        if not proof:
            skipped["no_reviewed_resolver"] += 1
            continue
        row = specs_by_path[path]
        original = dict(ce_sources.source_row("spec", path, path, 1), ce_blob=row["ce_blob"])
        if (row != original or inventory.key(row) in reviewed or row["domain"] != proof["family"]
                or row["routing_hint"] in ("reviewed", "unclassified")):
            skipped["reserved"] += 1
            continue
        site = declaration(tree, proof["owner"], nullable.get(proof["id"]) if proof["nullable"] else None)
        if not site:
            skipped["no_direct_expectation"] += 1
            continue
        patch = ui_bindings.proposal(row, disposition="linked", target=proof["target"])
        patches.append(patch)
        anchors.append(proof | patch | site | dict(ce_blob=row["ce_blob"], implementation_blob=proof["ce_blob"]))
    ledger.require(seen == specs_by_path.keys(), "missing resolver specs")
    return patches, anchors, skipped


def run(args):
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(
        args, ("ce_graphql", "graphql_roots", "ce_method", "ce_spec", "ce_library"))
    check_laziness(rows["ce_library"])
    specs.check_dependencies(rows["ce_spec"])
    pinned, validated, context = graphql_inventory.read_plan(args.scope, args.ce_source)
    schema = queries.fields(context["schema"])
    ledger.require(lock == pinned and schema.keys() == {k for k in validated if k.startswith("Query.")},
                   "query register changed")
    entry = rows["ce_graphql"][queries.ROOT]
    files = {p: r for p, r in rows["ce_graphql"].items() if p.startswith(queries.DIRECTORY) and p.endswith(".rb")}
    sources = {p: r for p, r in rows["ce_spec"].items() if p.startswith(DIRECTORY) and p.endswith("_spec.rb")}
    trees = ruby_sources.trees(args.ce_source, {queries.ROOT: entry, **files})
    patches, evidence, skipped = propose(files, rows["ce_method"], rows["graphql_roots"], schema, trees, reviewed,
                                         sources, ruby_sources.trees(args.ce_source, sources))
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped,
                                dependencies={**specs.PINS, LAZINESS: LAZINESS_BLOB},
                                mount_blob=entry["ce_blob"], schema_sha256=graphql_inventory.CE_SOURCE,
                                query_roots=len(schema), sources=len(sources), requests_executed=0, examples_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
