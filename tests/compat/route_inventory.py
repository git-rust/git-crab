"""Compare installed CE method/path signatures with explicit routes mounted in Forge v4."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import subprocess

from public_tracking import REST_SECTIONS, followup
from rest_contract_catalog import (
    CE_REVISION, browser_evidence, internal_client, normalize_ce_path, protocol_client, route_evidence,
    tracking, upstream_evidence,
)


def call(text,start):
    """Return the arguments of a route call, ignoring parentheses inside Rust string literals."""
    depth=1
    quoted=escaped=False
    for index in range(start,len(text)):
        char=text[index]
        if quoted:
            if escaped:
                escaped=False
            elif char=="\\":
                escaped=True
            elif char=='"':
                quoted=False
        elif char=='"':
            quoted=True
        elif char=="(":
            depth+=1
        elif char==")":
            depth-=1
            if depth==0:
                return text[start:index]
    raise ValueError("Unbalanced Rust route")


def forge_routes(root):
    result=set()
    def visit(file, prefix, function="routes", path_argument=None):
        text=file.read_text()
        body=re.search(rf"(?:pub[^\n]* )?fn {re.escape(function)}\([^)]*\) -> Router<App> \{{(.*?)^\}}",text,re.S|re.M)
        if not body:
            raise ValueError(f"Missing mounted router in {file}")
        source=body[1]
        # A local Router bound with nest() has a different prefix from
        # adjacent routes in the function, even when both use literal paths.
        for segment, variable in re.findall(r'\.nest\("([^"]+)", (\w+)\)', source):
            local = re.search(rf'let {variable} = Router::new\(\)([^;]*);', source)
            if local and '.merge(' not in local[1] and '.nest(' not in local[1]:
                routes = re.sub(r'(\.route\(\s*")', lambda m, prefix=segment: m[1]+prefix, local[1])
                source = source.replace(local[0], routes).replace(f'.nest("{segment}", {variable})', '')
        if file.name == "terraform.rs":
            for key, base in re.findall(r'let (\w+) = "([^"]+)";', source):
                source = source.replace(f'.route({key},', f'.route("{base}",')
                source = re.sub(rf'&format!\("\{{{key}\}}([^"]*)"\)',
                                lambda m, prefix=base: '"'+prefix+m[1].replace("{{","{").replace("}}","}")+'"',source)
        for match in re.finditer(r"\.(route|merge|nest)\(",source):
            args=call(source,match.end()).strip()
            if match[1]!="route":
                child=re.search(r"([\w:]+)::(routes|api_routes)\(",args)
                if match[1] == "merge":
                    # The routes of inline and local routers are already in the current function body.
                    if args.startswith("Router::new()") or (file.name == "invitations.rs" and args == "scoped"):
                        continue
                if not child and file.name=="ci_variables.rs" and match[1]=="merge":
                    local = re.fullmatch(r'variable_routes\(\s*"([^"]+)"\s*,\s*OwnerKind::\w+\s*,?\s*\)',args)
                    if local:
                        visit(file,prefix,"variable_routes",local[1])
                        continue
                if args == "admin_accounts::instance_routes()":
                    visit(file.parent / "admin_accounts/instance.rs", prefix, "instance_routes")
                    continue
                draft = re.fullmatch(r'"([^"]+)",\s*web_repository::stock_merge_request::draft_routes\(\),?', args)
                if match[1] == "nest" and draft:
                    visit(file.parent / "web_repository/stock_merge_request/drafts/rest.rs", prefix + draft[1])
                    continue
                if not child: raise ValueError(f"Unrecognized router in {file}: {args}")
                modules = child[1].split("::")
                if modules[0] == "crate":
                    target = (root / "src").joinpath(*modules[1:])
                else:
                    directory=file.parent if file.name=="mod.rs" else file.with_suffix("")
                    target = directory.joinpath(*modules)
                file_path = target.with_suffix(".rs")
                if not file_path.exists(): file_path = target / "mod.rs"
                segment=re.match(r'"([^"]+)"',args)[1] if match[1]=="nest" else ""
                literal_argument = re.match(r'\s*"([^"]+)"\s*\)', args[child.end():])
                visit(file_path, prefix+segment, child[2], path_argument=literal_argument[1] if literal_argument else None)
                continue
            literal=re.match(r'"([^"]+)"\s*,(.*)',args,re.S)
            if literal:
                path,handlers=literal.groups()
                paths=[path]
            elif constant := re.fullmatch(r'([A-Z_]+)\s*,(.*)', args, re.S):
                name, handlers = constant.groups()
                path = re.search(rf'const {name}: &str = "([^"]+)";', text)
                if not path:
                    raise ValueError(f"Unknown route constant {name} in {file}")
                paths = [path[1]]
            elif file.parent.name == "packages" and args.startswith('&format!("{prefix}/-/npm/v1/security/{path}"'):
                pattern, handlers = re.match(r'&format!\("([^"]+)"\)\s*,(.*)', args, re.S).groups()
                prefixes = re.search(r'for \(prefix, scope\) in \[([^]]+)\]', source)[1]
                suffixes = re.search(r'for path in \[([^]]+)\]', source)[1]
                paths = [pattern.format(prefix=base, path=path)
                         for base in re.findall(r'\("([^"]+)"', prefixes)
                         for path in re.findall(r'"([^"]+)"', suffixes)]
            elif path_argument is not None:
                route,handlers=args.split(",",1)
                if route == "path":
                    paths=[path_argument]
                else:
                    suffix=re.fullmatch(r'&format!\("\{(?:path|base)\}([^"]+)"\)',route)
                    if not suffix:
                        raise ValueError(f"Unrecognized variable route in {file}: {route}")
                    paths=[path_argument+suffix[1].replace("{{","{").replace("}}","}")]
            elif file.name=="archive.rs" and args.startswith(("root,",'&format!("{root}.{ext}"')):
                # The archive format and its aliases are represented by (.:format) on CE.
                paths=[re.search(r'let root = "([^"]+)"',source)[1]]
                handlers="get(download)"
            elif file.parent.name=="templates" and args.startswith('&format!("/templates/{kind}'):
                pattern,handlers=re.match(r'&format!\("([^"]+)"\)\s*,(.*)',args,re.S).groups()
                values=re.search(r'for kind in \[([^]]+)\]',source)[1]
                paths=[pattern.replace("{kind}",kind).replace("{{name}}","{name}")
                       for kind in re.findall(r'"([^"]+)"',values)]
            elif file.name == "integrations.rs":
                route, handlers = args.split(",", 1)
                scopes = re.search(r'for \(base, kind\) in \[([^]]+)\]', source)[1]
                paths = re.findall(r'\("([^"]+)"', scopes)
                if route != "base":
                    suffix = re.fullmatch(r'&format!\("\{base\}([^"]+)"\)', route)[1]
                    paths = [base + suffix.replace("{{", "{").replace("}}", "}") for base in paths]
            elif file.name == "resource_events.rs":
                route, handlers = args.split(",", 1)
                feeds = re.search(r'for \(segment, parent, kind\) in \[([^]]+)\]', source)
                root_format = re.search(r'let root = format!\("([^"]+)"\)', source)
                suffix = re.fullmatch(r'&format!\("\{root\}([^"]+)"\)', route)
                if not feeds or not root_format or (route != "&root" and not suffix):
                    raise ValueError(f"Unrecognized event route in {file}: {route}")
                pattern = root_format[1] + (suffix[1] if suffix else "")
                feed = re.compile(r'\("([^"]+)",\s*Kind::\w+,\s*"([^"]+)"\)')
                pairs = feed.findall(feeds[1])
                if not pairs or feed.sub("", feeds[1]).replace(",", "").strip():
                    raise ValueError(f"Unrecognized resource feeds in {file}")
                paths = [pattern.format(segment=segment, kind=kind) for segment, kind in pairs]
            elif file.name=="issue_awards.rs":
                pattern=re.search(r'let root = format!\("([^"]+)"\)',source)[1]
                group=re.search(r'for \(segment, kind\) in \[([^]]+)\]',source)[1]
                route,handlers=args.split(",",1)
                if route!='&root':
                    suffix=re.fullmatch(r'&format!\("\{root\}([^"]+)"\)',route)[1]
                    pattern+=suffix
                paths=[pattern.replace("{segment}",segment).replace("{{","{").replace("}}","}")
                       for segment in re.findall(r'\("([^"]+)"',group)]
            elif file.name == "invitations.rs":
                route, handlers = args.split(",", 1)
                pattern = re.search(r'let singular = format!\("([^"]+)"\)', source)[1]
                scopes = re.search(r'for \(name, source\) in \[([^]]+)\]', source)[1]
                if route != "&singular":
                    pattern += re.fullmatch(r'&format!\("\{singular\}([^"]+)"\)', route)[1]
                paths = [pattern.replace("{name}", name).replace("{{", "{").replace("}}", "}")
                         for name in re.findall(r'\("([^"]+)"', scopes)]
            else:
                raise ValueError(f"Unrecognized route registration in {file}: {args[:70]}")
            notes = re.fullmatch(r'(?:super::)?notes::(issue_activity|issue_reply)\(\)', handlers.strip().rstrip(","))
            if notes:
                helper = (file.parent / "notes.rs").read_text()
                handlers = re.search(rf"fn {notes[1]}\(\) -> [^{{]+\{{(.*?)^\}}", helper, re.S | re.M)[1]
            methods=re.findall(r"(?:^|\.|::|\s)(get|post|put|patch|delete|head|options)\s*\(",handlers)
            if not methods:
                raise ValueError(f"Unrecognized handlers for {paths} in {file}")
            for path in paths:
                path=(prefix+path).rstrip("/") or "/"
                path=re.sub(r"\{\*[^}]+\}","*",path)
                path=re.sub(r"\{[^}]+\}",":",path)
                for method in methods:
                    result.add((method.upper(),path))
    visit(root/"src/v4/mod.rs","")
    return result


def section(path):
    fields=path.strip("/").split("/")
    if fields[:2]==["projects",":"]:
        item=fields[2] if len(fields)>2 else ""
        if item in {"repository","protected_branches","protected_tags"}:
            return "project_repository"
        if item in {"issues","labels","milestones","boards","work_items","iterations"}:
            return "project_planning"
        if item in {"merge_requests","approvals","approval_rules"}:
            return "project_reviews"
        if item in {"jobs","pipeline","pipelines","pipeline_schedules","variables","runners","triggers","ci"}:
            return "project_ci"
        if item in {"packages","registry","container_registry","dependency_proxy"}:
            return "project_registries"
        return "project_other"
    if fields[0] in {"groups","group","namespaces"}:
        return "groups_namespaces"
    if fields[0] in {"user","users","personal_access_tokens","service_accounts"}:
        return "users_credentials"
    if fields[0] in {"jobs","runners","job","pipelines"}:
        return "instance_runner"
    if fields[0] in {"internal","admin"}:
        return "admin_internal"
    return "instance_other"


def route_sets(source, tree):
    assert source["version"]=="19.6.2" and source["release"]=="CE"
    registered = defaultdict(set)
    for method, path in source["routes"]:
        registered[(method, normalize_ce_path(path))].add(path)
    ce = set(registered)
    forge=forge_routes(tree)
    common=ce & forge
    # Grape prints the optional /-/ prefix as (-/). Count the single stock
    # signature only when Forge registers both of its concrete method/paths.
    aliases=set()
    for method,path in ce:
        if "(-/)" in path:
            forms={(method,path.replace("(-/)",part)) for part in ("","-/")}
            if forms<=forge:
                common.add((method,path))
                aliases.update(forms)
    return registered, forge, common, aliases


def summarize(source, registered, forge, common, aliases):
    ce = set(registered)
    groups=defaultdict(Counter)
    for entry in ce:
        group=groups[section(entry[1])]
        group["installed_ce"]+=1
        group["same_signature"]+=entry in common
    return {"release":"GitLab FOSS CE 19.6.2","registered_unique_method_paths":len(source["routes"]),
            "normalized_ce":len(ce),"explicit_forge":len(forge),"same_signature":len(common),
            "groups":{key:dict(value) for key,value in sorted(groups.items())},
            "matched":[f"{method} {path}" for method,path in sorted(common)],
            "forge_without_exact_ce_signature":[f"{m} {p}" for m,p in sorted(forge-ce-aliases)]}


def compare(source, tree):
    return summarize(source, *route_sets(source, tree))


def digest_routes(routes):
    normalized = json.dumps(sorted(routes), separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(normalized).hexdigest()


def candidate(signature, forge, slugs):
    """Recognize only dispatchers mounted in the inspected tree. Never infer a pass."""
    if signature in forge:
        return None
    method, path = signature
    slug = re.fullmatch(r"(/projects/:/(?:integrations|services)|/groups/:/integrations)/([a-z0-9-]+)", path)
    if method == "PUT" and slug and (method, slug[1] + "/:") in forge and slug[2] in slugs:
        return {"kind": "integration_slug", "route": slug[1] + "/:", "slug": slug[2],
                "scope_allowed": not (path.startswith("/groups/") and slugs[slug[2]].get("project_only", False)),
                "handler": "src/v4/integrations.rs#update",
                "catalog": "src/v4/integrations/catalog.json", "guard": "src/v4/integrations/catalog.rs#spec"}
    prefix = "/projects/:/jobs/artifacts/"
    if (method == "GET" and (method, prefix + "*") in forge
            and path in {prefix + ":/download", prefix + ":/raw/*"}):
        return {"kind": "artifact_ref", "route": prefix + "*",
                "handler": "src/v4/coordinator/artifacts/by_ref.rs#download"}
    files = "/projects/:/repository/files/:"
    if method == "HEAD" and ("GET", path) in forge and path in {files, files + "/blame"}:
        handler = "files.rs#file" if path == files else "files/blame.rs#get"
        return {"kind": "implicit_head", "route": "GET " + path, "handler": "src/v4/" + handler}
    return None


# The client and the catalog independently evaluate these same measurements.
DENIED = {401, 403, 404}
PROJECT = ("PUT", "/projects/:/integrations/asana")
GROUP = ("PUT", "/groups/:/integrations/asana")
ARTIFACT = ("GET", "/projects/:/jobs/artifacts/:/raw/*")
HEAD = ("HEAD", "/projects/:/repository/files/:")
FILE_HEADERS = {"file-path", "file-name", "size", "encoding", "execute-filemode", "commit-id",
                "last-commit-id", "blob-id", "content-sha256", "ref"}
MATRIX = {PROJECT: "project", GROUP: "group", ARTIFACT: "artifact", HEAD: "file_head"}


def checks(probe, row):
    """Report each strict control separately, without echoing any measured value."""
    if probe == "unknown_slug":
        return {"status": type(row["status"]) is int and row["status"] in (400, 404),
                "denied": type(row["denied"]) is int and row["denied"] in DENIED,
                "headers": isinstance(row["headers"].get("type"), str) and bool(row["headers"]["type"]),
                "response": row["response"]["redacted"] is True and type(row["response"]["empty"]) is bool,
                "persisted": type(row["persisted"]["lookup"]) is int and row["persisted"]["lookup"] in (400, 404)
                and row["persisted"]["unchanged"] is True}
    required = {"status": row["status"] == 200, "denied": row["denied"] in DENIED,
                "denial_redacted": row["denial_redacted"] is True}
    if probe == "file_head":
        headers = dict.fromkeys(FILE_HEADERS, "match")
        body, persisted = {"empty": True}, {"status": 200, "unchanged": True}
    elif probe == "artifact":
        # CE's by-ref handler sends a Workhorse attachment, including on private projects.
        headers = {"type": "application/octet-stream", "etag": "match"}
        body, persisted = {"bytes": True}, {"status": 200, "archive": True}
    else:
        headers = {"type": "application/json"}
        body = dict.fromkeys(("slug", "active", "events", "properties", "redacted"), True)
        persisted = body | {"status": 200}
    # Keep JSON booleans distinct from integers, including in the read-back.
    return required | {"headers": row["headers"] == headers,
                       "response": same(row["response"], body),
                       "persisted": same(row["persisted"], persisted)}


def same(first, second):
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def probe_result(name, forge, ce):
    def failures(row):
        return [field for field, ok in checks(name, row).items() if not ok]

    result = {"name": name, "forge_failed": failures(forge)}
    if ce is not None:
        result["ce_failed"] = failures(ce)
        fields = ("status", "response", "headers", "denied", "denial_redacted", "persisted")
        result["different"] = [field for field in fields if not same(ce.get(field), forge.get(field))]
        if "headers" in result["different"]:
            result["different_headers"] = [key for key in sorted(FILE_HEADERS | {"type", "etag"})
                                           if ce["headers"].get(key) != forge["headers"].get(key)]
    result["passed"] = not any(result.get(key) for key in ("ce_failed", "forge_failed", "different"))
    return result


def matrix_probes(case):
    signature = case["method"], case["template"]
    forge, ce = case["forge"], case.get("ce")
    probes = [probe_result(MATRIX[signature], forge, ce)]
    if signature == PROJECT:
        unknown = ce["unknown_slug"] if ce is not None else None
        probes.append(probe_result("unknown_slug", forge["unknown_slug"], unknown))
    return probes


def behavior(case):
    ce, forge = case.get("ce"), case.get("forge")
    required = {"status", "response", "headers", "denied", "persisted"}
    for result in (ce, forge):
        if not isinstance(result, dict) or not required <= result.keys():
            return "untested"
        if any(type(result[key]) is not int or not 100 <= result[key] <= 599 for key in ("status", "denied")):
            return "untested"
        if (result["persisted"] is None or not isinstance(result["headers"], dict)
                or not result["headers"]
                or not all(isinstance(value, str) and value for value in result["headers"].values())):
            return "untested"
        if result["response"] is None and case["method"] != "HEAD" and result["status"] != 204:
            return "untested"
    if not 200 <= ce["status"] < 300 or ce["denied"] not in (401, 403, 404):
        return "untested"
    probes = case.get("probes", [])
    if (case["method"], case["template"]) in MATRIX:
        try:
            if not same(probes, matrix_probes(case)):
                return "untested"
        except (KeyError, AttributeError, TypeError):
            return "untested"
    if "probes" in case and (not probes or any(probe.get("ce_failed") != [] for probe in probes)):
        return "untested"
    if forge["status"] in (405, 501):
        return "unsupported"
    if any(probe.get("passed") is not True for probe in probes):
        return "divergent"
    # JSON comparison distinguishes false, zero and null, including inside the response.
    return "verified" if json.dumps(ce, sort_keys=True) == json.dumps(forge, sort_keys=True) else "divergent"


def apply_observations(rows, artifact, revision, dirty):
    if not artifact:
        return None

    def unique(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("Repeated key in paired observations")
        return values

    payload = artifact.read_bytes()
    data = json.loads(payload, object_pairs_hook=unique)
    if not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError("Expected at least one paired case")
    if dirty or data["ce_revision"] != CE_REVISION or data["forge_revision"] != revision:
        raise ValueError("Paired contract evidence must match both clean revisions")
    binding = None
    if artifact.name == "ce.route_observations.json" or any("probes" in case for case in data["cases"]):
        signatures = [(case["method"], case["template"]) for case in data["cases"]]
        digest = data.get("forge_binary_sha256")
        if signatures != list(MATRIX) or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Incomplete or unbound route matrix observations")
        binding = {"scenario": "ce.route_observations", "forge_binary_sha256": digest,
                   "observations_sha256": hashlib.sha256(payload).hexdigest()}
    lookup = {(row["method"], row["template"]): row for row in rows}
    for i, case in enumerate(data["cases"]):
        signature = case["method"], case["template"]
        if signature not in lookup or "evidence" in lookup[signature]:
            raise ValueError(f"Unknown or repeated paired contract {signature}")
        row = lookup[signature]
        row["behavior"] = behavior(case)
        row["evidence"] = f"{artifact.name}#/cases/{i}"
    return binding


def catalog(source, source_bytes, tree, registered, forge, common, aliases, checkout=None, capture=None, paired=None):
    evidence = route_evidence(registered, Path(__file__).resolve().parents[2])
    source_evidence = upstream_evidence(checkout, registered) if checkout else {}
    observed = browser_evidence(capture, registered) if capture else {}
    ce_revision = source.get("revision")
    if ce_revision and ce_revision not in {CE_REVISION, CE_REVISION[:11]}:
        raise ValueError(f"REST registry revision differs from pinned CE: {ce_revision}")
    owners = defaultdict(list)
    for method, original_path, endpoints in source.get("route_metadata", []):
        signature = method, normalize_ce_path(original_path)
        if original_path not in registered.get(signature, ()):
            raise ValueError(f"Metadata refers to a route outside the CE registry: {method} {original_path}")
        for endpoint in endpoints:
            if endpoint not in owners[signature]:
                owners[signature].append(endpoint)
    slugs = json.loads((tree / "src/v4/integrations/catalog.json").read_text())
    rows = []
    for method, path in sorted(registered):
        signature = method, path
        sector = section(path)
        subsystem = tracking(path, sector)
        probes = evidence.get(signature, [])
        references = source_evidence.get(signature, [])
        browser = observed.get(signature, [])
        endpoints = owners.get(signature, [])
        clients = {item["client"] for item in probes + references + browser}
        feature = None
        feature_source = None
        protocol = protocol_client(method, path)
        service = internal_client(path)
        work_item_experiment = any(endpoint.get("owner", "").startswith("API::WorkItems::")
                                   and endpoint.get("lifecycle") == "experiment" for endpoint in endpoints)
        workhorse_upload = any(endpoint.get("authorization", {}).get("skip_granular_token_authorization")
                               == "workhorse_pre_authorization" for endpoint in endpoints)
        if workhorse_upload:
            service = "GitLab Workhorse"
        if path.startswith("/internal/") or workhorse_upload:
            applicability = "internal"
            if service:
                clients.add(service)
        elif work_item_experiment:
            applicability = "conditional"
            feature = "work_item_rest_api"
            feature_source = "config/feature_flags/wip/work_item_rest_api.yml"
            clients.add("GitLab CE Work Items REST API client")
        elif protocol:
            applicability = "conditional"
            client, feature = protocol
            clients.add(client)
        elif probes or browser:
            applicability = "required"
        elif any(reference["kind"] in {"documented_request", "openapi_operation"} for reference in references):
            applicability = "documented_ce"
        elif references:
            applicability = "request_spec"
        else:
            applicability = "unknown"
        rows.append({
            "method": method, "template": path,
            "ce_templates": sorted(registered[signature]),
            "section": sector, "subsystem": subsystem,
            "tracking": {**followup(subsystem),
                         "scope": "rest_compatibility" if subsystem in REST_SECTIONS else "resource_family"},
            "applicability": applicability,
            "clients": sorted(clients),
            "client_status": ("observed" if browser else "known" if probes else
                              "documented_or_tested_in_source" if references else
                              "protocol_or_service" if clients else "unknown"),
            **({"feature": feature} if feature else {}),
            **({"feature_source": feature_source} if feature_source else {}),
            "tests": probes,
            "ce_sources": references,
            "ce_browser": browser,
            "ce_endpoints": endpoints,
            "behavior": "untested",
            "candidate": None if signature in common else candidate(signature, forge, slugs),
            "forge_signature": "match" if signature in common else "no_exact_match",
        })
    forge_revision = subprocess.check_output(["git", "-C", tree, "rev-parse", "HEAD"], text=True).strip()
    forge_route_status = subprocess.check_output(
        ["git", "-C", tree, "status", "--porcelain", "--", "src/v4"], text=True,
    )
    binding = None
    if paired:
        status = subprocess.check_output(["git", "-C", tree, "status", "--porcelain"], text=True)
        binding = apply_observations(rows, paired, forge_revision, bool(status))
    outcomes = Counter(row["behavior"] for row in rows)
    return {
        "format": 3,
        **({"paired": binding} if binding else {}),
        "ce": {
            "version": source["version"], "edition": source["release"],
            "revision": CE_REVISION if checkout or ce_revision else "unknown",
            "installed_revision": ce_revision,
            "registry_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "normalized_sha256": digest_routes(registered),
        },
        "forge": {
            "revision": forge_revision, "v4_source_dirty": bool(forge_route_status),
            "normalized_sha256": digest_routes(forge),
        },
        "normalization": {
            "ce_export": "strip /api/:version and trailing (.:format); deduplicate method/path pairs",
            "path_parameters": "replace named parameters by : and named wildcards by *",
            "optional_namespace_alias": "(-/) matches only when Forge registers both concrete templates",
            "scope": "explicit v4 registrations; signature match does not establish behavior",
        },
        "evidence_policy": {
            "scope_allowed": "integration scope guard only; does not establish authorization or behavior",
            "required": "selected by an exact checked-in client scenario or observed in the CE browser fixture",
            "documented_ce": "explicit method/path example in pinned CE API documentation",
            "request_spec": "explicit method/path reference in a pinned CE request spec",
            "internal": "registered CE service API; verify through its owning service flow",
            "conditional": "registered interface for a named protocol or configured feature",
            "unknown": "no route-specific applicability evidence recorded in this catalog",
            "tests": "source references, independent of whether a test was run against this Forge revision",
            "ce_endpoints": "handler and settings exported from installed Grape; no inference of effective authorization",
        },
        "totals": {
            "ce_routes": len(rows), "forge_routes": len(forge), "matching_signatures": len(common),
            "candidate_dispatch": dict(Counter(r["candidate"]["kind"] for r in rows if r["candidate"])),
            "behavior": {key: outcomes[key] for key in ("untested", "verified", "divergent", "unsupported")},
            "forge_probe_sources": len(evidence), "ce_doc_or_spec_sources": len(source_evidence),
            "ce_browser_observed": len(observed), "ce_handler_sources": len(owners),
            "applicability": dict(sorted(Counter(row["applicability"] for row in rows).items())),
            "client_status": dict(sorted(Counter(row["client_status"] for row in rows).items())),
        },
        "routes": rows,
        "forge_only_signatures": [f"{method} {path}" for method, path in sorted(forge - set(registered) - aliases)],
    }


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ce",type=Path)
    parser.add_argument("--forge",type=Path,default=Path.cwd())
    parser.add_argument("--catalog", type=Path, help="Write the full REST contract catalog to this JSON file")
    parser.add_argument("--paired", type=Path, help="Paired client observations from these revisions")
    parser.add_argument("--ce-checkout", type=Path, help="Git repository containing the pinned CE docs and request specs")
    parser.add_argument("--ce-browser-capture", type=Path, help="CE frontend-contracts controls.json from the disposable fixture")
    args=parser.parse_args()
    if args.paired and not args.catalog:
        parser.error("--paired requires --catalog")
    source_bytes = args.ce.read_bytes()
    source = json.loads(source_bytes)
    sets = route_sets(source, args.forge)
    if args.catalog:
        result = catalog(source, source_bytes, args.forge, *sets, args.ce_checkout, args.ce_browser_capture, args.paired)
        args.catalog.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(summarize(source, *sets), indent=2))
