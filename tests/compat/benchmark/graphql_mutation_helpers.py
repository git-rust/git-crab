"""Trace private CE mutation methods back to reviewed GraphQL resolver declarations."""

from collections import Counter, defaultdict, deque
import os

import ce_sources
import graphql_inventory
import graphql_mutations as mutations
import graphql_queries as queries
import inventory
import ledger
import ruby_sources
import ui_bindings

BASE = "Mutations::BaseMutation"
RELAY = "GraphQL::Schema::RelayClassicMutation"
METADATA = {"graphql_name", "argument", "field", "description", "authorize", "authorize_granular_token"}
DYNAMIC = {"prepend", "prepend_mod", "prepend_mod_with", "extend", "include", "alias_method", "define_method",
           "class_eval", "module_eval", "instance_eval", "eval", "instance_exec", "module_exec", "class_exec",
           "method_missing", "method", "public_method", "define_singleton_method", "send", "public_send", "__send__"}
HOOKS = {"initialize", "authorized?", "authorize!", "authorized_find!", "find_object", "ready?", "resolve"}


def single_class(tree):
    statements = tree[1]
    while True:
        match [node for node in statements if node != ["void_stmt"]]:
            case [["module", _, ["bodystmt", body, None, None, None]]]:
                statements = body
            case [["class", _, _, ["bodystmt", _, None, None, None]]]:
                return True
            case _:
                return False


def classes(node, prefix=""):
    """Inspect all openings, including classes without a GraphQL name."""
    if not isinstance(node, list) or not node:
        return
    if node[0] in ("class", "module"):
        ledger.require(node[1][0] == "const_ref" and node[1][1][0] == "@const", "unknown mutation namespace")
        owner = prefix + node[1][1][1]
        if node[0] == "class":
            ref = node[2]
            parent = queries.constant(ref) if ref else None
            if ref:
                ledger.require(parent, "unknown mutation parent")
                while ref[0] == "const_path_ref":
                    ref = ref[1]
                if ref[0] == "top_const_ref":
                    parent = "::" + parent
            yield owner, parent, node[3][1]
        prefix = owner + "::"
    for child in node:
        yield from classes(child, prefix)


def parents(owner, reference, registry):
    if not reference:
        return []
    if reference.startswith("::"):
        return [reference[2:]] if reference[2:] in registry else []
    parts = owner.split("::")[:-1]
    candidates = ("::".join(parts[:i] + [reference]) for i in range(len(parts) + 1))
    return [candidate for candidate in candidates if candidate in registry]


def lineage(owner, registry):
    chain = []
    while owner not in chain and len(registry.get(owner, [])) == 1:
        chain.append(owner)
        parent, _ = registry[owner][0]
        if owner == BASE and parent == RELAY:
            return chain
        options = parents(owner, parent, registry)
        if len(options) != 1:
            break
        owner, = options
    return []


def private_calls(body, ancestors):
    """Follow unqualified calls from the public resolver through private definitions."""
    inherited = set(ruby_sources.identifiers(list(ancestors.values())))
    counts = Counter(ruby_sources.identifiers(body))
    if counts["resolve"] != 1 or counts["private"] != 1 or DYNAMIC.intersection(counts):
        return
    private = False
    definitions, callers = {}, {}
    for node in body:
        match node:
            case ["command", ["@ident", name, _], _] if name in METADATA:
                continue
            case ["assign", ["var_field", ["@const", _, _]], value] if queries.constant(value):
                continue
            case ["assign", ["var_field", ["@const", _, _]], ["aref", value, _]] if (
                    queries.constant(value) == "Types::GlobalIDType"):
                continue
            case ["vcall", ["@ident", "private", _]]:
                private = True
            case ["def", ["@ident", name, [line, _]], signature, statements]:
                if not private:
                    if name == "resolve":
                        callers[name] = statements
                    continue
                if (name in HOOKS or name in inherited or counts[name] != 2
                        or not any(statement != ["void_stmt"] for statement in statements[1])):
                    continue
                params = signature[1] if signature[0] == "paren" else signature
                match params:
                    case ["params", required, None, None, None, None, None, None]:
                        if all(arg[0] == "@ident" for arg in required or []):
                            definitions[name, len(required or [])] = line
                            callers[name] = statements
            case _:
                return
    queue = deque([("resolve", [])])
    while queue:
        caller, chain = queue.popleft()
        for signature, call_line in ruby_sources.calls(callers.get(caller)):
            if signature in definitions:
                name, arity = signature
                edge = dict(name=name, arity=arity, line=definitions.pop(signature), call_line=call_line)
                yield chain + [edge]
                queue.append((name, chain + [edge]))


def mounted_resolvers(files, roots, schema, trees):
    registry = defaultdict(list)
    standalone = set()

    def inspected():
        for path, tree in trees:
            if path != mutations.ROOT:
                if single_class(tree):
                    standalone.add(path)
                for owner, parent, body in classes(tree):
                    registry[owner].append((parent, body))
            yield path, tree

    declared, mounted, resolvers = mutations.parsed_declarations(inspected())
    originals = {p: dict(ce_sources.source_row("graphql", p, p, 1), ce_blob=row["ce_blob"])
                 for p, row in files.items()}
    _, proofs, _ = mutations.propose(originals, roots, schema, declared, mounted, set())
    bases = {base for name, entries in registry.items() for ref, _ in entries
             for base in parents(name, ref, registry)}
    for proof in proofs:
        path, owner = proof["id"], proof["owner"]
        chain = lineage(owner, registry)
        if (not chain or owner in bases or path not in resolvers or path not in standalone
                or originals[path]["routing_hint"] == "unclassified"
                or roots[proof["target"][1]]["routing_hint"] == "unclassified"):
            continue
        ancestors = {base: registry[base][0][1] for base in chain[1:]}
        anchor = dict(proof, graphql_name_line=proof["line"], resolver_line=resolvers[path], ancestry=chain)
        yield path, originals[path], anchor, registry[owner][0][1], ancestors


def reviewed_resolver(path, original, proof, files, methods, names, reviewed):
    resolver = path + "#resolve@1"
    source = ce_sources.source_row("method", resolver, path, proof["resolver_line"])
    link = dict(disposition="linked", target=proof["target"])
    return (inventory.key(original) in reviewed and inventory.key(source) in reviewed
            and files[path] == inventory.review(original, link, {})
            and names[path+"#resolve"] == 1 and methods.get(resolver) == inventory.review(source, link, {})
            and source["routing_hint"] not in ("reviewed", "unclassified") and source["domain"] == proof["family"])


def replay(files, roots, schema, trees, trace=private_calls):
    for path, original, proof, body, ancestors in mounted_resolvers(files, roots, schema, trees):
        for calls in trace(body, ancestors):
            yield path, original, dict(proof, calls=calls, line=calls[-1]["line"])


def propose(files, methods, roots, schema, trees, reviewed, *, trace=private_calls):
    names = Counter(key.rsplit("@", 1)[0] for key in methods)
    patches, evidence, skipped = [], [], Counter()
    accepted, seen = set(), set()
    for path, original, proof in replay(files, roots, schema, trees, trace):
        calls = proof["calls"]
        key = path + "#" + calls[-1]["name"] + "@1"
        if key not in methods:
            continue
        ledger.require(key not in seen, "duplicate helper candidate")
        seen.add(key)
        target = proof["target"]
        link = dict(disposition="linked", target=target)
        resolver = path + "#resolve@1"
        if not reviewed_resolver(path, original, proof, files, methods, names, reviewed):
            skipped["no_reviewed_resolver"] += 1
            continue
        method = ce_sources.source_row("method", key, path, proof["line"])
        if (names[key[:-2]] != 1 or methods.get(key) != method or inventory.key(method) in reviewed
                or method["routing_hint"] in ("reviewed", "unclassified") or method["domain"] != proof["family"]
                or any(path+"#"+call["name"]+"@1" not in accepted for call in calls[:-1])):
            skipped["reserved"] += 1
            continue
        patch = ui_bindings.proposal(method, **link)
        accepted.add(key)
        patches.append(patch)
        evidence.append(dict(proof, **patch, resolver_id=resolver))
    for key in methods.keys() - seen:
        skipped["reserved" if inventory.key(methods[key]) in reviewed else "no_unique_call_chain"] += 1
    return patches, evidence, skipped


def run(args):
    lock, prior, reviews, reviewed, rows, schema, sources, helper = mutations.draft(args)
    entry = rows["ce_graphql"][mutations.ROOT]
    trees = ruby_sources.trees(args.ce_source, {mutations.ROOT: entry, **sources})
    methods = {k: row for k, row in rows["ce_method"].items() if k.startswith(mutations.DIRECTORY)}
    patches, evidence, skipped = propose(sources, methods, rows["graphql_roots"], schema, trees, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped,
                                mount_blob=entry["ce_blob"], helper_blob=helper["ce_blob"],
                                schema_sha256=graphql_inventory.CE_SOURCE, mutation_roots=len(schema),
                                sources=len(methods), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
