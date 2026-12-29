"""Draft exact T02 links for named wildcard declarations corroborated by CE request specs."""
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

# The handler and its independent request spec, both from the pinned CE tree.
PINS = {
    "lib/api/go_proxy.rb": (
        "86266d7a1e97e27177ca4af08a0be7da75a7b5e0", "b46a321a71b03a9316ced0f6a116e3ef9ba9b9c6"),
    "lib/api/maven_packages.rb": (
        "3ef5c9d7ed49d4973661ef00481a0d68eaba43fe", "890f06822c9b91ca0615825fb338008c95631ff4"),
    "lib/api/npm_project_packages.rb": (
        "11be9a5e7ed0ac33a9c7e5e757e86fbf0bb0fc5c", "d02413c5b0909fe81e1add55aba85dfb03b5876b"),
    "lib/api/nuget_project_packages.rb": (
        "e61f39fc6bbd972f5dfbc5eaf4d3bcc24c91ede4", "797164ea1985c89671c4e5f6cfadfaa2aa6f71b8"),
    "lib/api/pypi_packages.rb": (
        "9481bb1fa3479583571219e76aa09b2c174496e3", "5a488f34ca67058ce643143f71fc660c966de9e0"),
    "lib/api/releases.rb": (
        "4571ea00b868a55382085dbb3290f32979db4628", "3c1f17e2545427c5802a7e9053bf5ea3e5069298"),
}
PART = re.compile(r"(?:[a-z][a-z0-9_]*|-|@v|[:*][a-z][a-z0-9_]*|:module_version[.](?:info|mod|zip))")


def blocks(statements):
    for statement in statements:
        match statement:
            case ["method_add_block", ["command", ["@ident", name, [line, _]],
                                        ["args_add_block", [first, *options], False]],
                  ["do_block", None, ["bodystmt", body, None, None, None]]]:
                match first:
                    case ["string_literal", ["string_content", ["@tstring_content", text, _]]]:
                        yield name, line, text, options, body
                    case ["symbol_literal", ["symbol", ["@ident", text, _]]] if name == "resource":
                        yield name, line, text, options, body


def constant(node):
    match node:
        case ["var_ref", ["@const", name, _]]:
            return name
        case ["top_const_ref", ["@const", name, _]]:
            return "::" + name
        case ["const_path_ref", parent, ["@const", name, _]]:
            if scope := constant(parent):
                return scope + "::" + name
    return None


def requirement(value):
    match value:
        case ["method_add_arg", ["call", base, ["@period", ".", _], ["@ident", "merge", _]],
              ["arg_paren", ["args_add_block", [suffix], False]]]:
            return (constant(base) in ("RELEASE_ENDPOINT_REQUIREMENTS",
                                       "::API::Helpers::Packages::Npm::NPM_ENDPOINT_REQUIREMENTS")
                    and constant(suffix) == "::API::NO_FORMAT_SUFFIX_REQUIREMENT")
    return constant(value) in {
        "::API::NAMESPACE_OR_PROJECT_REQUIREMENTS", "::API::NO_FORMAT_SUFFIX_REQUIREMENT",
        "::API::JSON_FORMAT_SUFFIX_REQUIREMENT", "::API::TXT_FORMAT_SUFFIX_REQUIREMENT",
        "MODULE_VERSION_REQUIREMENTS", "MAVEN_ENDPOINT_REQUIREMENTS", "PACKAGE_FORMAT_SUFFIX_REQUIREMENT",
    }


def metadata(options):
    if not options:
        return True
    if len(options) != 1 or options[0][0] != "bare_assoc_hash":
        return False
    seen = set()
    for pair in options[0][1]:
        match pair:
            case ["assoc_new", ["@label", name, _], value] if name not in seen:
                seen.add(name)
            case _:
                return False
        match name, value:
            case "requirements:", _ if requirement(value):
                continue
            case "urgency:", ["symbol_literal", ["symbol", ["@ident", "low", _]]]:
                continue
            case "format:", ["symbol_literal", ["symbol", ["@ident", "json" | "txt", _]]]:
                continue
            case "format:", ["array", [["symbol_literal", ["symbol", ["@ident", "nupkg", _]]],
                                        ["symbol_literal", ["symbol", ["@ident", "snupkg", _]]]]]:
                continue
            case _:
                return False
    return bool(seen)


def handlers(statements, prefix="", scopes=(), *, collisions=False):
    for name, line, text, options, body in blocks(statements):
        if not collisions and not metadata(options):
            continue
        path = prefix + "/" + text.removeprefix("/")
        parts = path.split("/")[1:]
        names = re.findall(r"[:*]([a-z][a-z0-9_]*)", path)
        if not all(PART.fullmatch(part) for part in parts) or len(names) != len(set(names)):
            continue
        if name in ("resource", "namespace") or (collisions and name in ("resources", "segment")):
            yield from handlers(body, path, (*scopes, line), collisions=collisions)
        elif name in routes.VERBS and "*" in path:
            yield line, name.upper() + " " + path, list(scopes)


def descriptions(tree, owner):
    groups = [node for node in tree[1] if node[0] == "method_add_block"]
    match groups:
        case [["method_add_block", ["command_call", ["var_ref", ["@const", "RSpec", _]], ["@period", ".", _],
                                    ["@ident", "describe", _], ["args_add_block", [subject, *_], False]],
               ["do_block", None, ["bodystmt", statements, None, None, None]]]] if constant(subject) == owner:
            pass
        case _:
            return {}
    headings = defaultdict(list)
    candidates = list(blocks(statements))
    for name, _, title, opts, body in tuple(candidates):
        if owner == "API::PypiPackages" and name == "context" and title == "file download endpoint" and not opts:
            candidates.extend(blocks(body))
    for name, line, title, opts, _ in candidates:
        if name != "describe" or opts or "*" not in title:
            continue
        verb, _, path = title.partition(" ")
        route = verb + " " + path.removeprefix("/api/v4") if path.startswith("/api/v4/") else title
        headings[route].append(dict(line=line, title=title))
    shapes = Counter(map(inventory.normalize, headings))
    return {route: values[0] for route, values in headings.items()
            if len(values) == 1 and shapes[inventory.normalize(route)] == 1}


def reviewed_inputs(checkout, files):
    originals, specs, source = {}, {}, {}
    for path, (blob, spec_blob) in PINS.items():
        raw = rest.git_blob(checkout, ledger.CE, path)
        ledger.require(routes.blob_id(raw) == files[path]["ce_blob"] == blob, "changed wildcard handler")
        seen = Counter()
        for kind, symbol, line in ce_sources.declarations(path, raw):
            if kind == "api_route":
                seen[symbol] += 1
                key = f"{path}#{symbol}@{seen[symbol]}"
                originals[key] = ce_sources.source_row(kind, key, path, line)
        spec = "spec/requests/api/" + path.removeprefix("lib/api/").removesuffix(".rb") + "_spec.rb"
        source[spec] = rest.git_blob(checkout, ledger.CE, spec)
        ledger.require(routes.blob_id(source[spec]) == spec_blob, "changed wildcard request spec")
        specs[path] = dict(path=spec, ce_blob=spec_blob)
    tables = ruby_sources.parse({item["path"]: item for item in specs.values()}, source.items(), ".rb")
    return originals, specs, tables


def propose(checkout, files, sources, targets, reviewed):
    raw = rest.git_blob(checkout, ledger.CE, routes.MOUNT)
    mount_blob = routes.blob_id(raw)
    ledger.require(files[routes.MOUNT]["ce_blob"] == mount_blob, "wrong mount source")
    mounted = routes.mounts(raw)
    originals, specs, tables = reviewed_inputs(checkout, files)
    owners, shapes = Counter(), Counter()
    headings, declarations = {}, []
    for path, tree in ruby_sources.trees(checkout, files):
        owners.update(files_api.openings(tree))
        for owner, body in routes.classes(tree[1]):
            if not mounted.get(owner):
                continue
            # A competing literal still counts when its metadata or source is ineligible.
            shapes.update(inventory.normalize(route) for _, route, _ in handlers(body, collisions=True))
            if path not in specs:
                continue
            headings[path, owner] = descriptions(tables[specs[path]["path"]], owner)
            for line, route, scopes in handlers(body):
                declarations.append(dict(path=path, line=line, route=route, scope_lines=scopes,
                                         owner=owner, mounts=mounted[owner], ce_blob=files[path]["ce_blob"]))
    positions = Counter(row["ce_source"] for row in sources.values())
    registered = Counter(map(inventory.normalize, targets))
    used = {tuple(row["target"]) for row in sources.values() if "target" in row}
    patches, anchors = [], []
    _, proofs, skipped = routes.propose(sources, targets, declarations, reviewed)
    for proof in proofs:
        path, owner, key, route = (proof[k] for k in ("path", "owner", "id", "route"))
        heading = headings.get((path, owner), {}).get(route)
        shape = inventory.normalize(route)
        if (not heading or owners[owner] != 1 or len(proof["mounts"]) != 1
                or positions[sources[key]["ce_source"]] != 1 or shapes[shape] != 1
                or registered[shape] != 1 or ("rest", route) in used):
            skipped["no_unique_proof"] += 1
            continue
        if (sources[key] != originals.get(key) or inventory.key(files[path]) in reviewed
                or files[path] != dict(ce_sources.source_row("api", path, path, 1), ce_blob=proof["ce_blob"])
                or files[path]["domain"] != proof["domain"] or targets[route]["matrix_id"] != shape
                or proof["mount_blob"] != mount_blob or targets[route]["ce_source"] != routes.MOUNT + "#L4"):
            skipped["changed_source"] += 1
            continue
        patches.append({k: proof[k] for k in ("kind", "id", "disposition", "target")})
        anchors.append(dict(proof, request_spec=specs[path] | heading))
    return patches, anchors, skipped


def run(args):
    kinds = ("ce_api", "ce_api_route", "rest")
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, kinds)
    files, sources, targets = (rows[k] for k in kinds)
    routes.registration(args.ce_source, lock, files, targets)
    patches, anchors, skipped = propose(args.ce_source, files, sources, targets, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, anchors, skipped,
                                sources=len(sources), routes=len(targets), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run)
