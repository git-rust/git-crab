"""Draft F01 links between literal CE API declarations and the exact registered REST v4 paths."""
from collections import Counter, defaultdict
import hashlib
import os
import re

import inventory
import ledger
import rest
import ruby_sources
import ui_bindings

MOUNT = "lib/api/api.rb"
VERBS = {"get", "post", "put", "patch", "delete", "head"}


def pathless_verb(call):
    """Recognize a bare Grape verb or one with only static metadata."""
    match call:
        case ["method_add_arg", ["fcall", ["@ident", verb, [line, _]]], []] if verb in VERBS:
            return line, verb.upper()
        case ["command", ["@ident", verb, [line, _]], ["args_add_block", [["bare_assoc_hash", pairs]], False]] if verb in VERBS:
            allowed = {"urgency:", "feature_category:"}
            if not pairs:
                return None
            for pair in pairs:
                match pair:
                    case ["assoc_new", ["@label", key, _],
                          ["symbol_literal", ["symbol", ["@ident", _, _]]]] if key in allowed:
                        allowed.remove(key)
                    case _:
                        return None
            return line, verb.upper()
    return None


def route_parameter(args):
    """Accept a single symbol and the literal Integer metadata used by CE."""
    match args:
        case ["args_add_block", [["symbol_literal", ["symbol", ["@ident", key, _]]], *extra], False]:
            if not re.fullmatch(r"[a-z_]\w*", key):
                return None
            match extra:
                case []:
                    return ":" + key
                case [["bare_assoc_hash", [
                    ["assoc_new", ["@label", "type:", _], ["var_ref", ["@const", "Integer", _]]],
                    ["assoc_new", ["@label", "desc:", _],
                     ["string_literal", ["string_content", ["@tstring_content", _, _]]]],
                ]]]:
                    return ":" + key
    return None


def methods(statements, prefix=""):
    for node in statements:
        if node[0] != "method_add_block" or node[2][0] != "do_block" or node[2][2][0] != "bodystmt":
            continue
        match node:
            case ["method_add_block", ["method_add_arg", ["fcall", ["@ident", "resource" | "namespace", _]], []],
                  ["do_block", None, ["bodystmt", body, None, None, None]]] if prefix:
                yield from methods(body, prefix)
                continue
        if prefix and (implicit := pathless_verb(node[1])):
            line, verb = implicit
            yield line, verb + " " + prefix
            continue
        if node[1][0] != "command":
            continue
        _, ident, args = node[1]
        name = ident[1]
        if args[0] != "args_add_block" or not args[1]:
            continue
        value = args[1][0]
        if name == "route_param":
            if parameter := route_parameter(args):
                yield from methods(node[2][2][1], prefix + "/" + parameter)
            continue
        if name == "segment" and (value[0] != "string_literal" or len(args[1]) != 1 or args[2] is not False):
            continue
        if value[0] == "symbol_literal" and value[1][0] == "symbol" and value[1][1][0] == "@ident":
            segment = value[1][1][1]
        elif (value[0] == "string_literal" and len(value[1]) == 2
              and value[1][0] == "string_content" and value[1][1][0] == "@tstring_content"):
            segment = value[1][1][1]
        else:
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_:/.-]+", segment) or "//" in segment or ".." in segment:
            continue
        full = (prefix + "/" + segment.strip("/")).rstrip("/") or "/"
        if name in ("resource", "resources", "namespace", "segment"):
            yield from methods(node[2][2][1], full)
        elif name in VERBS and value[0] == "string_literal":
            yield ident[2][0], name.upper() + " " + full


def classes(statements, mounted=None, prefix=""):
    for name, base, body in ruby_sources.classes(statements, prefix):
        if base is None and mounted and mounted.get(name):
            # A reopened API class can wrap a separately mounted child.
            yield from classes(body, mounted, name + "::")
        elif (base and base[0] == "const_path_ref" and base[1][0] == "top_const_ref"
                and base[1][1][:2] == ["@const", "API"] and base[2][:2] == ["@const", "Base"]):
            yield name, body


def mounts(raw):
    lines = raw.decode().splitlines()
    ledger.require(len(lines) >= 466 and lines[67].strip() == "version 'v4', using: :path"
                   and lines[230] == "    namespace do" and lines[465] == "    end", "changed v4 mount")
    result = defaultdict(list)
    for line in range(237, 466):
        match = re.fullmatch(r"      mount ::(API::[A-Za-z0-9_:]+)", lines[line-1])
        if match:
            result[match[1]].append(line)
    return result


QUALIFIED = {
    "lib/api/error_tracking/client_keys.rb": (
        "9dde280ade783287ef56250d7dfc647a07e9c86e",
        "spec/requests/api/error_tracking/client_keys_spec.rb",
        "1d38bbc871d16f814f3554239a3817ab8440f749",
    ),
    "lib/api/error_tracking/project_settings.rb": (
        "4502157503470766762c6f412337c0e464c69a99",
        "spec/requests/api/error_tracking/project_settings_spec.rb",
        "ddd2481807314095f457716ef0727159c8f6e4d1",
    ),
}


def blob_id(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()


def qualified_class(tree):
    """Match one relative two-part class name directly under module API."""
    match tree:
        case ["program", [["module", ["const_ref", ["@const", "API", _]],
                           ["bodystmt", body, None, None, None]]]]:
            match [node for node in body if node != ["void_stmt"]]:
                case [["class", ["const_path_ref", ["var_ref", ["@const", scope, _]], ["@const", name, _]],
                       ["const_path_ref", ["top_const_ref", ["@const", "API", _]], ["@const", "Base", _]],
                       ["bodystmt", statements, None, None, None]]]:
                    return f"API::{scope}::{name}", statements
    return None


def qualified_routes(checkout, path, source, declaration, mounted):
    expected, spec, digest = QUALIFIED[path]
    ledger.require(declaration is not None, "unexpected qualified API declaration")
    owner, body = declaration
    ledger.require(source == expected and len(mounted.get(owner, [])) == 1, "wrong qualified API owner")
    raw = rest.git_blob(checkout, ledger.CE, spec)
    ledger.require(blob_id(raw) == digest, "changed request spec")
    lines = raw.decode().splitlines()
    heading = f"RSpec.describe {owner}, feature_category: :observability do"
    ledger.require([line for line in lines if line.startswith("RSpec.describe ")] == [heading],
                   "different request spec owner")
    requests = {}
    for number, line in enumerate(lines, 1):
        if match := re.fullmatch(r'  describe "([A-Z]+ /[^"]+)" do', line):
            ledger.require(match[1] not in requests, "duplicate request description")
            requests[match[1]] = number
    declarations = list(methods(body))
    ledger.require(len(declarations) == len(requests) == 3 and {route for _, route in declarations} == requests.keys(),
                   "unmatched qualified API route")
    for line, route in declarations:
        yield dict(path=path, line=line, owner=owner, mounts=mounted[owner], ce_blob=source, route=route,
                   request_spec=dict(path=spec, line=requests[route], ce_blob=digest))


ENTRYPOINTS = {
    "lib/api/ml/mlflow/entrypoint.rb":
        ("5bdf99b547f584be0bdeedd6e9004bea7763065a", "API::Ml::Mlflow", 43),
    "lib/api/ml/mlflow_artifacts/entrypoint.rb":
        ("b6d87658a97847431b63fab10939ec2fabd0c2fd", "API::Ml::MlflowArtifacts", 39),
}


def entrypoint(lines, namespace, mounted, resource):
    """Read only the two reviewed project-scoped MLflow mounts."""
    parent = namespace + "::Entrypoint"
    count = 5 if namespace == "API::Ml::Mlflow" else 1
    match = re.fullmatch(r"        MLFLOW_API_PREFIX = '(:id/ml/mlflow/api/2[.]0/mlflow(?:-artifacts)?)/'", lines[10])
    ledger.require(match and match[1].endswith("-artifacts") == namespace.endswith("Artifacts")
                   and len(mounted.get(parent, [])) == 1
                   and lines[resource-1] == "        resource :projects, requirements: ::API::NAMESPACE_OR_PROJECT_REQUIREMENTS do"
                   and lines[resource+4] == "          namespace MLFLOW_API_PREFIX do"
                   and lines[resource+5+count] == "          end", "unexpected MLflow entrypoint")
    result = {}
    for i in range(resource+5, resource+5+count):
        mount = re.fullmatch(r"            mount ::(" + re.escape(namespace) + r"::[A-Z][A-Za-z0-9]*)", lines[i])
        ledger.require(mount and mount[1] not in result and mount[1] not in mounted, "ambiguous MLflow mount")
        result[mount[1]] = dict(parent=parent, mounts=mounted[parent], prefix="/projects/"+match[1], line=i+1)
    return result


def nested_mounts(checkout, files, mounted):
    children = {}
    for path, (blob, namespace, resource) in ENTRYPOINTS.items():
        raw = rest.git_blob(checkout, ledger.CE, path)
        ledger.require(blob_id(raw) == files[path]["ce_blob"] == blob, "changed entrypoint blob")
        for owner, edge in entrypoint(raw.decode().splitlines(), namespace, mounted, resource).items():
            children[owner] = dict(edge, path=path, ce_blob=blob)
    return children


def collect(checkout, files, paths):
    return declarations(checkout, files, ruby_sources.trees(checkout, {p: files[p] for p in paths}))


def declarations(checkout, files, trees):
    mounted = mounts(rest.git_blob(checkout, ledger.CE, MOUNT))
    nested = nested_mounts(checkout, files, mounted)
    owners = defaultdict(set)
    result = []
    for path, tree in trees:
        blob = files[path]["ce_blob"]
        declaration = qualified_class(tree)
        if declaration is not None:
            owners[declaration[0]].add(path)
        if path in QUALIFIED:
            result.extend(qualified_routes(checkout, path, blob, declaration, mounted))
            continue
        for owner, body in classes(tree[1], mounted):
            owners[owner].add(path)
            via = nested.get(owner)
            if owner not in mounted and not via:
                continue
            lines = via["mounts"] if via else mounted[owner]
            for line, route in methods(body, via["prefix"] if via else ""):
                item = dict(path=path, line=line, owner=owner, mounts=lines, ce_blob=blob, route=route)
                if via:
                    item["entrypoint"] = via
                result.append(item)
    ledger.require(all(len(owners[item["owner"]]) == 1 for item in result if "request_spec" in item),
                   "multiple files for qualified API owner")
    return result


def propose(sources, targets, declarations, reviewed):
    locations = defaultdict(list)
    counts = Counter(item["route"] for item in declarations)
    for item in declarations:
        locations[f"{item['path']}#L{item['line']}"].append(item)
    patches, evidence, skipped = [], [], Counter()
    for key, source in sorted(sources.items()):
        matches = locations[source["ce_source"]]
        if (inventory.key(source) in reviewed or source["routing_hint"] in {"unclassified", "reviewed"}
                or source["disposition"] != "needs_review" or source["scenario_ids"]
                or source["required_legs"] or source["exclusion"] is not None or source["suite"] != "T02"):
            skipped["reserved"] += 1
            continue
        if len(matches) != 1 or not matches[0]["mounts"] or counts[matches[0]["route"]] != 1:
            skipped["unresolved"] += 1
            continue
        item, = matches
        route = item["route"]
        target = targets.get(route)
        if (not target or target["routing_hint"] == "unclassified"
                or target["domain"] != source["domain"] or target["suite"] != "T02"
                or target["disposition"] != "required" or target["required_legs"] != list(ledger.LEGS)
                or target["exclusion"] is not None or target["route_catalog"] != rest.CAPTURE):
            skipped["no_exact_target"] += 1
            continue
        verb = route.split(" ", 1)[0]
        ledger.require(key == source["id"] and key.startswith(item["path"] + "#" + verb.lower() + " ")
                       and inventory.key(target) == ("rest", route), "inconsistent declaration")
        patch = ui_bindings.proposal(source, disposition="linked", target=["rest", route])
        patches.append(patch)
        evidence.append(dict(patch, **item, family=verb, domain=source["domain"], source_only=True,
                             mount_blob=target["ce_blob"]))
    return patches, evidence, skipped


def registration(checkout, lock, files, targets):
    capture = ledger.read_file(ledger.ROOT, rest.CAPTURE)
    mount = rest.check_ce(checkout)
    ledger.require(ledger.digest(capture) == lock["inputs"][rest.CAPTURE] == rest.CAPTURE_SHA
                   and files[MOUNT]["ce_blob"] == mount and all(t["ce_blob"] == mount for t in targets.values())
                   and set(targets) == {" ".join(pair) for pair in ledger.decode(capture)["routes"]},
                   "different REST registration")


def resource_pairs(checkout, files, sources, targets, reviewed):
    """Only the four reviewed loops, with both registrations for each shared declaration."""
    raw = rest.git_blob(checkout, ledger.CE, MOUNT)
    ledger.require(blob_id(raw) == inventory.ce.MOUNT_BLOB, "different v4 registry")
    mounted = mounts(raw)
    resource = "resource source_type.pluralize, requirements: ::API::NAMESPACE_OR_PROJECT_REQUIREMENTS do"
    links = inventory.ResourceLinks()
    for family in (files, sources, targets):
        for row in family.values():
            links.observe(row)
    proposals, evidence, skipped = [], [], Counter()
    for path, (blob, owner, loop, scope, declarations) in inventory.ce.RESOURCE_LOOPS.items():
        source = rest.git_blob(checkout, ledger.CE, path)
        lines = source.decode().splitlines()
        ledger.require(blob_id(source) == blob == files[path]["ce_blob"] and len(mounted[owner]) == 1
                       and re.fullmatch(r"%w\[(?:group project|project group)\]\.each do \|source_type\|",
                                        lines[loop - 1].strip()) and lines[scope - 1].strip() == resource,
                       "different resource loop")
        for line, symbol in declarations.items():
            key = f"{path}#{symbol}@1"
            original, pair = inventory.RESOURCE_PAIRS[key]
            if inventory.key(original) in reviewed:
                skipped["reserved"] += 1
                continue
            ledger.require(sources[key] == original and lines[line-1].strip() in
                           (symbol + " do", symbol + ", urgency: :low do"), "wrong resource endpoint")
            update = dict(disposition="linked", targets=pair)
            row = inventory.review(original, update, {})
            links.observe(row)
            ledger.require(links.valid(row), "missing or conflicting registered sibling")
            patch = dict(kind=row["kind"], id=key, **update)
            proposals.append(patch)
            evidence.append(dict(patch, path=path, ce_blob=blob, owner=owner, mounts=mounted[owner],
                                 mount_blob=inventory.ce.MOUNT_BLOB, scope_lines=[loop, scope], line=line,
                                 domain=row["domain"], family=symbol.split()[0].upper(), source_only=True))
    return proposals, evidence, skipped


def options(parser):
    parser.add_argument("--resource-pairs", action="store_true",
                        help="draft the two exact registrations of each reviewed group/project declaration")


def run(args):
    kinds = ("ce_api_route", "ce_api", "rest")
    lock, prior, reviews, reviewed, rows = ruby_sources.draft(args, kinds)
    sources, files, targets = (rows[k] for k in kinds)
    registration(args.ce_source, lock, files, targets)
    if args.resource_pairs:
        patches, evidence, skipped = resource_pairs(args.ce_source, files, sources, targets, reviewed)
    else:
        paths = sorted({row["ce_source"].split("#")[0] for row in sources.values()})
        declarations = collect(args.ce_source, files, paths)
        patches, evidence, skipped = propose(sources, targets, declarations, reviewed)
    return ruby_sources.publish(args, lock, prior, reviews, patches, evidence, skipped,
                                sources=len(sources), routes=len(targets), requests_executed=0)


if __name__ == "__main__":
    os.umask(0o077)
    ruby_sources.main(__doc__, run, options=options)
