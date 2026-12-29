"""Draft T02 source links for endpoint-local Grape helper methods with one direct caller."""

from collections import Counter, defaultdict
import os
import re

import ce_sources
import inventory
import ledger
import rest
import rest_declarations as routes
import rest_file_links as files_api
import ruby_sources
import ui_bindings

# Reviewed classes, including their mixins, and the corresponding CE request specs.
PINS = {
    "lib/api/ci/jobs.rb": (
        "e0ddeaa0d2be1b5fdd93da543a33a1fbc9c31e0c", "a1cc2bd12b152c6005dfcfa5db907b3ebb20b491"),
    "lib/api/commits.rb": (
        "044116b1d6712a1772b5af08d7967d002b359902", "c58473512ff62cdcaae41f7aed025d6d12e2b215"),
    "lib/api/feature_flags.rb": (
        "af7a63cd3b607e66f5ffb618a1c1b9a8eeb6eaba", "e95ddabf131811d82459a287f4c33496a6884d3c"),
    "lib/api/files.rb": (
        "2bc4e8dfd48f277c2b21f064567f7b977fde3452", "7ca347d134ddfe0a0eb8e124d75a6f0d8eec5d71"),
    "lib/api/group_import.rb": (
        "7b2b5b9abcecaadebbc046087f8673fef3aa442a", "ce9cbf59a87573027e2cf6d9128fc105f1c95e37"),
    "lib/api/lint.rb": (
        "1810c369efd4dc8545a97abc6f6d3b46ef841414", "baab493494452ce829aa9def05e26cb33e95c93a"),
    "lib/api/organizations.rb": (
        "c8236f939998d3d4e8dbd86bb78fc730aecaf350", "80f206a25f33e620a77928809dbcd08c83d2a346"),
    "lib/api/project_container_repositories.rb": (
        "0ddd8cc32171641a5a0dec3b4ec747816a60eecf", "6b48cbad1e4d2eceea174f3dcc59464e09c0e090"),
    "lib/api/suggestions.rb": (
        "7437dcb68f376f387999e4a3200edb2fffa0e935", "92d9a744713dbbe0c22fb90e7bef1894f396840b"),
    "lib/api/web_commits.rb": (
        "d6d33db6dfbe38c9c38922c0e3af0f7068d80572", "c4f8e6674f0570157c3f38610256463e1d82ee9f"),
}


def helpers(body):
    for statement in body:
        match statement:
            case ["method_add_block", ["method_add_arg", ["fcall", ["@ident", "helpers", _]], []],
                  ["do_block", None, ["bodystmt", members, None, None, None]]]:
                for member in members:
                    if member[0] != "def" or member[1][0] != "@ident":
                        continue
                    ident, params = member[1:3]
                    if params[0] == "paren":
                        params = params[1]
                    match params:
                        case ["params", required, None, None, None, None, None, None]:
                            if all(arg[0] == "@ident" for arg in required or []):
                                yield (ident[1], len(required or [])), ident[2][0]


def calls(node):
    """Only unqualified positional calls within the handler's own lexical scope."""
    if not isinstance(node, list) or not node:
        return
    match node:
        case ["method_add_block" | "lambda" | "def" | "defs" | "class" | "sclass" | "module", *_]:
            return
        case ["vcall", ["@ident", name, [line, _]]] | ["method_add_arg", ["fcall", ["@ident", name, [line, _]]], []]:
            yield (name, 0), line
        case (["method_add_arg", ["fcall", ["@ident", name, [line, _]]], ["arg_paren", ["args_add_block", args, False]]]
              | ["command", ["@ident", name, [line, _]], ["args_add_block", args, False]]):
            if all(isinstance(arg, list) and arg and arg[0] in ("var_ref", "vcall", "aref") for arg in args):
                yield (name, len(args)), line
    for child in node:
        yield from calls(child)


def handlers(body):
    for node in body:
        match node:
            case ["method_add_block", call, ["do_block", None, ["bodystmt", statements, None, None, None]]]:
                name = files_api.call_name(call)
                if name in routes.VERBS:
                    ident = call[1] if call[0] == "command" else call[1][1]
                    yield ident[2][0], statements
                elif name in ("resource", "resources", "namespace", "route_param", "segment"):
                    yield from handlers(statements)


def direct_calls(path, owner, body):
    defined = dict(helpers(body))
    for route_line, statements in handlers(body):
        for signature, call_line in calls(statements):
            if signature in defined:
                name, arity = signature
                yield f"{path}#{name}@1", dict(owner=owner, path=path, helper=name, arity=arity,
                                              line=defined[signature], call_line=call_line, route_line=route_line)


def identifiers(node):
    if isinstance(node, list) and node:
        if node[0] == "@ident":
            yield node[1]
        for child in node:
            yield from identifiers(child)


def request_specs(checkout, path, owner):
    spec = "spec/requests/api/" + path.removeprefix("lib/api/").removesuffix(".rb") + "_spec.rb"
    raw = rest.git_blob(checkout, ledger.CE, spec)
    blob = routes.blob_id(raw)
    ledger.require(blob == PINS[path][1], "changed request spec")
    lines = raw.decode().splitlines()
    headings = [line for line in lines if line.startswith("RSpec.describe ")]
    pattern = r"RSpec\.describe " + re.escape(owner) + r",(?: :\w+,)? feature_category: :\w+ do"
    if len(headings) != 1 or not re.fullmatch(pattern, headings[0]):
        return {}
    descriptions = defaultdict(list)
    for i, line in enumerate(lines, 1):
        if match := re.fullmatch(r"""  describe (['"])([A-Z]+ /[^'"]+)\1(?:, :\w+)? do""", line):
            descriptions[match[2]].append(i)
    return {route: dict(path=spec, line=positions[0], ce_blob=blob)
            for route, positions in descriptions.items() if len(positions) == 1}


def scan(checkout, files, targets):
    words, tokens, owners = Counter(), Counter(), Counter()
    originals, consumers, specs = {}, {}, {}
    for path, data in ce_sources.blobs(checkout, {p: row["ce_blob"] for p, row in files.items()}):
        # Count literal references in strings too, including send("method_name").
        words.update(re.findall(r"\b[a-z_]\w*[!?]?", data.decode()))
        if path not in PINS:
            continue
        ledger.require(routes.blob_id(data) == files[path]["ce_blob"] == PINS[path][0], "changed helper source")
        seen = Counter()
        for kind, symbol, line in ce_sources.declarations(path, data):
            if kind == "api_route":
                seen[symbol] += 1
                key = f"{path}#{symbol}@{seen[symbol]}"
                originals[key] = ce_sources.source_row(kind, key, path, line)

    def inspected():
        for path, tree in ruby_sources.trees(checkout, files):
            owners.update(files_api.openings(tree))
            tokens.update(identifiers(tree))
            if path in PINS:
                classes = list(routes.classes(tree[1]))
                if len(classes) == 1:
                    owner, body = classes[0]
                    specs[path] = request_specs(checkout, path, owner)
                    consumers.update(direct_calls(path, owner, body))
            yield path, tree

    declarations = routes.declarations(checkout, files, inspected())
    _, proofs, _ = routes.propose(originals, targets, declarations, set())
    exact = {(item["path"], item["line"]): item for item in proofs}
    for key, call in consumers.items():
        path, name, owner = call["path"], call["helper"], call["owner"]
        proof = exact.get((path, call["route_line"]))
        if (words[name] != 2 or tokens[name] != 2 or owners[owner] != 1 or not proof
                or proof["owner"] != owner or len(proof["mounts"]) != 1 or "entrypoint" in proof
                or proof["route"] not in specs[path]):
            continue
        yield key, originals[proof["id"]], proof | call | dict(request_spec=specs[path][proof["route"]])


def propose(checkout, files, sources, targets, methods, reviewed):
    matches = {key: (original, proof) for key, original, proof in scan(checkout, files, targets)}
    uses = Counter(tuple(row["target"]) for row in sources.values() if "target" in row)
    names = Counter(key.rsplit("@", 1)[0] for key in methods)
    patches, anchors, skipped = [], [], Counter()
    for key, method in sorted(methods.items()):
        if key not in matches:
            skipped["unresolved"] += 1
            continue
        original, proof = matches[key]
        path, target = proof["path"], proof["target"]
        link = dict(disposition="linked", target=target)
        file = files[path]
        if (inventory.key(method) in reviewed or inventory.key(file) in reviewed
                or inventory.key(original) not in reviewed or uses[tuple(target)] != 1
                or sources.get(original["id"]) != inventory.review(original, link, {})
                or targets[proof["route"]]["ce_source"] != routes.MOUNT + "#L4"
                or file != dict(ce_sources.source_row("api", path, path, 1), ce_blob=proof["ce_blob"])
                or method != ce_sources.source_row("method", key, path, proof["line"])
                or names[key.rsplit("@", 1)[0]] != 1
                or any(row["routing_hint"] in ("reviewed", "unclassified") or row["domain"] != proof["domain"]
                       for row in (file, method))):
            skipped["reserved"] += 1
            continue
        patch = ui_bindings.proposal(method, **link)
        patches.append(patch)
        anchors.append(dict(proof, **patch, declaration_id=original["id"]))
    return patches, anchors, skipped


def run(args):
    kinds = ("ce_api", "ce_api_route", "rest", "ce_method")
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, kinds)
    files, sources, targets, methods = (rows[k] for k in kinds)
    routes.registration(args.ce_source, lock, files, targets)
    api_methods = {key: row for key, row in methods.items() if key.startswith("lib/api/")}
    patches, anchors, skipped = propose(args.ce_source, files, sources, targets, api_methods, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, anchors, skipped,
                                sources=len(api_methods), declarations=len(sources), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
