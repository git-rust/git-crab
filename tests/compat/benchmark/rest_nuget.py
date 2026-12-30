"""Private NuGet v2 and v3 feeds, package files and OData contracts."""

import base64
import http.client
import io
import re
import zipfile
from datetime import datetime
from functools import lru_cache
from urllib.parse import urlencode
from xml.etree import ElementTree

import ledger
import rest
import rest_client as client
import rest_npm as npm
import rest_snippet_notes as common
from rest_merge_actions import wait

GROUP = "t02-nuget"
PATH = GROUP + "/sample"
MODE = "single_engine_nuget"
FIXTURE = "private-nuget-project"
STATE = "normalized-symbols-and-prereleases"
ROLES = npm.ROLES
MEMBERS = npm.MEMBERS
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
NAME = "Atlas.Tools"
OTHER = "Beacon.Dev"
PREVIEW = "Aardvark.Beta"
SHORT, HIGH, BETA = "1.2", "1.10.0", "2.0.0-beta.2"
ACTIVE = (BETA, HIGH, SHORT)
GONE, SPARE = "1.0.0", "1.1.0"
VERSIONS = {NAME: ACTIVE, OTHER: ("0.5.0",), PREVIEW: ("0.1.0-beta.1",)}
PREFIX = "/projects/:id/packages/nuget"
GROUP_PREFIX = "/groups/:id/-/packages/nuget"
ODATA = PREFIX.replace(":id", ":project_id") + "/v2/"
PUBLIC = ("index", "v2", "edmx", "find", "filter", "entry")
XML = PUBLIC[1:]
UPLOADS = ("push", "push2", "symbols")
OPERATIONS = {
    "index": "GET " + PREFIX + "/index",
    "query": "GET " + PREFIX + "/query",
    "registry": "GET " + PREFIX + "/metadata/*package_name/index",
    "version": "GET " + PREFIX + "/metadata/*package_name/*package_version",
    "versions": "GET " + PREFIX + "/download/*package_name/index",
    "file": "GET " + PREFIX + "/download/*package_name/*package_version/*package_filename",
    "push": "PUT " + PREFIX, "push2": "PUT " + PREFIX + "/v2", "symbols": "PUT " + PREFIX + "/symbolpackage",
    "remove": "DELETE " + PREFIX + "/*package_name/*package_version",
    "v2": "GET " + PREFIX + "/v2", "edmx": "GET " + PREFIX + "/v2/$metadata",
    "find": "GET " + ODATA + r"FindPackagesById\(\)",
    "filter": "GET " + ODATA + r"Packages\(\)",
    "entry": "GET " + ODATA + r"Packages\(Id='*package_name',Version='*package_version'\)",
}
ROUTES = {route: "nuget." + name for name, route in OPERATIONS.items()}
SCHEMAS = "spec/fixtures/api/schemas/public_api/v4/packages/nuget/"
FILES = dict(index="service_index", registry="packages_metadata", version="package_metadata",
             versions="download_versions", query="search")
PINS = ledger.unique((path, sha) for sha, path in (
    ("ed1e1ac82a80f1154775ec9a613f2211d69317222bfc1785e05a4209913b3f13", "app/finders/packages/nuget/package_finder.rb"),
    ("02c10b8a82815a017d839036b5fbce29de83cd25176eac9d0e920788eb2ba2fd", "app/finders/packages/package_file_finder.rb"),
    ("5ac8586b8d1820aba6a3efd1a7c8dfe423e8cd233404cdfaacfcbc809ca7f3f1", "app/models/concerns/packages/nuget/version_normalizable.rb"),
    ("95cc8690749db858c1d7d9d2f5b5e5b3875e90a8b4d27bf2d7ee494b9764ed70", "app/models/namespace/package_setting.rb"),
    ("d7f41e5c509eff0e2b18c0ebaae3bd63147249ee58a08fff08841dc4d84b7dcc", "app/models/packages/nuget/metadatum.rb"),
    ("4f7189a0aed34bd3285e19cc16c3ec807323dfe27b3d939797141c26244ec103", "app/models/packages/nuget/package.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("a074657e3406b2a498714bf41008710720f97a43a1ef072d5346527414f67264", "app/presenters/packages/nuget/package_metadata_presenter.rb"),
    ("62832ad248a30f23a150d65ab1345db0fb51114dbbb788642a90c945cb97ccd7", "app/presenters/packages/nuget/packages_metadata_presenter.rb"),
    ("daa8f4c40cb4458f8bce4f67b5728e6923e89ca32fa1be62b3a0f4fba8961308", "app/presenters/packages/nuget/packages_versions_presenter.rb"),
    ("b401354626399f0e32d1d069909e7b5a821c091c43f309481942599339048730", "app/presenters/packages/nuget/presenter_helpers.rb"),
    ("dc168e27a4f3310e69af4acc8dce7577b71ee3a89055a353b1bc51270bbedaef", "app/presenters/packages/nuget/search_results_presenter.rb"),
    ("6864bbd6deb9136054a5f3e173e61d832095d6312f9713624d242d9251081bd0", "app/presenters/packages/nuget/service_index_presenter.rb"),
    ("56bc6b8d91aaf7f5ce4d3a491b814d399a1327fe323a1763fe53516cfcbd49fa", "app/presenters/packages/nuget/v2/metadata_index_presenter.rb"),
    ("e99824b0e2e2950b60abf5f9b44412d4b3c08cb0609ddedd53268943b3fb252a", "app/presenters/packages/nuget/v2/service_index_presenter.rb"),
    ("7e9cab680070f98f182a841baab34ad77e0842248386492c02d8068e9345498f", "app/presenters/packages/nuget/version_helpers.rb"),
    ("9522b908a8c9012844e3f6ea3ef4e4de83820a704996f73ccb71a5ca0cbe404a", "app/services/packages/nuget/create_dependency_service.rb"),
    ("032cbb0f17d401a13b30e717bb2f78517ca54b39320badcc108149b3e19602ec", "app/services/packages/nuget/create_or_update_package_service.rb"),
    ("f74f9df3fa3f2c735bb8693f5ac1f4b73ff53ed7f124c1fd91f60f21c4dbe49c", "app/services/packages/nuget/create_temporary_package_service.rb"),
    ("d7e0ee81d1076eeee7cf09090a3e098489171ab1fe3db06bec2b5c9b25247701", "app/services/packages/nuget/extract_metadata_content_service.rb"),
    ("53a2c02e552c094354349ba476d58c0dc1dd6a15e18ab703ebfc1d304a624909", "app/services/packages/nuget/extract_metadata_file_service.rb"),
    ("5af2271e2819168672c1f3adbdd089cf0191ab3434abb34186d63b55143cc2dc", "app/services/packages/nuget/odata_package_entry_service.rb"),
    ("1ae891bf7a476418f18c20b0cbd3de0559cd66f6cd2103142d0fff5f2d872532", "app/services/packages/nuget/process_package_file_service.rb"),
    ("e13ea7099277a844eda8f90e2853494f98fa82525d9dedf327a093186e7f7dd4", "app/services/packages/nuget/search_service.rb"),
    ("b6d88c3932118dd497ea689424c05048a8cdb0eed0349ec78035a2a0cbbc464f", "app/services/packages/nuget/symbols/create_symbol_files_service.rb"),
    ("0d68e1f1c753d8f0776687eb2c29a9cf8f2b581e5c05e8921f9948fcac53229b", "app/services/packages/nuget/sync_metadatum_service.rb"),
    ("e2763864222a9d328d1a258c0f7d510c09c27633f5e4cd63d6852779f10fd794", "app/services/packages/nuget/update_package_from_metadata_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("526dcd9f173f7f5cfd51cf8744c7247acfa8dd5f052d142791ccb0996d695533", "config/feature_flags/gitlab_com_derisk/nuget_warning_header.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("2688995d0e07d6bf268cf46c3ca51abc7d1b1bff55529f8a83c2d658e71fa3ed", "lib/api/concerns/packages/nuget/private_endpoints.rb"),
    ("5248c3294dd8b49b37d6464debe175083ed047095c7fe034e5a3e603d559582b", "lib/api/concerns/packages/nuget/public_endpoints.rb"),
    ("c924c9082fab5d9937074527763f5720361bc5e4dfc42b4d7325353957ee8f96", "lib/api/entities/nuget/dependency.rb"),
    ("4f62b9852e3ac7d3861402c6aedbf46bee44edfc9cc7eb4f121f1cbc2a1dec00", "lib/api/entities/nuget/dependency_group.rb"),
    ("4ba9b9dec0d7b4e7da4e3579d090120f27fab140b42707ced51e08505a0d0b6f", "lib/api/entities/nuget/metadatum.rb"),
    ("a11d725fba9f6dc481baf60c1708a1e08cfdbc9a82f320129c2a89c05006e6ec", "lib/api/entities/nuget/package_metadata.rb"),
    ("7d0d92258ee7f42c75a41bf4d8a2121188b297bf1a3b8cef26c8894e9db6f194", "lib/api/entities/nuget/package_metadata_catalog_entry.rb"),
    ("b14e4775eb2ae7493f658c29622da9f02fa611625fff67ff6c648951a639036c", "lib/api/entities/nuget/packages_metadata.rb"),
    ("3ced38c8acf9b109bd835d86838caeae3af5b0c1766e262a7bafdba4b96a4a85", "lib/api/entities/nuget/packages_metadata_item.rb"),
    ("c480c14aafd157dfede57e43d13f2bbeb723a47970ea080c301c9cd7465eebc1", "lib/api/entities/nuget/packages_versions.rb"),
    ("50eee81f5b8f9b0a411e5e5503cbc59af8c363e474530cc0e26026c7a46a8683", "lib/api/entities/nuget/search_result.rb"),
    ("bb7859b72fe47018dabaaddc42120c885130a0e08eabe64f839126210738264d", "lib/api/entities/nuget/search_result_version.rb"),
    ("97b5469946d0b203136c5b3ddd86df8e9a3bcbb73bdfe1de0f7f25bc07467730", "lib/api/entities/nuget/search_results.rb"),
    ("a8d09d0a04619ce33d4aaec7112508b5df2e4ca8e5eee24d97a6b1113376b3ea", "lib/api/entities/nuget/service_index.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("054b8f3329bfe8849c4a766ffb29f0c3db19466eb60cf3180035e37b10e2a4bb", "lib/api/helpers/packages/basic_auth_helpers.rb"),
    ("c5bedc64d8d976632b2a0c94ef0013ab280c6708d2761730dfbf4072ce0cb82f", "lib/api/helpers/packages/nuget.rb"),
    ("7bf57d070f730c7314baa3b2a4d2e5b01e5b8ed907f4ecefe840ce5e3b673178", "lib/api/helpers/packages/nuget/warning_header.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("7788bec559bd84d7e8a7acba4df79d6bedd79e97c7d0284d0e6c46e75977fd45", "lib/api/nuget_group_packages.rb"),
    ("89f1391017e395f641a00cffefdda5b0cd4ae2b8892c00334203720158c3082c", "lib/api/nuget_project_packages.rb"),
    ("a878a2a4e8c7f3a08e503b1047a6c6f1492ba3fcb90f02fb1fea507df958a3c9", "spec/fixtures/api/schemas/public_api/v4/packages/nuget/dependency_group.json"),
    ("9a54b4f495020dc4318dda95b3ef536a5fa668dafff4c729a4e81b6228f50837", "spec/fixtures/api/schemas/public_api/v4/packages/nuget/download_versions.json"),
    ("5f436bb0d7d97bb8047505ad921153c43acb7c21f19809ce853f043a640e30c5", "spec/fixtures/api/schemas/public_api/v4/packages/nuget/package_metadata.json"),
    ("ea915cd4e9a2094c828da15dec8519e689a96348adef4d2c362180a87d433c89", "spec/fixtures/api/schemas/public_api/v4/packages/nuget/packages_metadata.json"),
    ("0e886963ca392f3e3638c0446ee3878ca7d0012c6867d7f99d182dd28ca95325", "spec/fixtures/api/schemas/public_api/v4/packages/nuget/search.json"),
    ("3af5a683f3ee642b242f7c59ab4b0eb26c2a737d05e0503a5491039dd113a4d7", "spec/fixtures/api/schemas/public_api/v4/packages/nuget/service_index.json"),
    ("4441135f42935da5a4c200f01b6014d1c965995e5d4963cabc27e20fbe5dc04d", "spec/requests/api/nuget_group_packages_spec.rb"),
    ("1104c92baaff27b019020c9aed2b85dd6c2a2b18d1ad3cf8a94f87e9331dc9e5", "spec/requests/api/nuget_project_packages_spec.rb"),
    ("d8b094e4c06fc32661ce1474eb9f74ecc3b9a7863475d82738dcb6cb79b811e9", "spec/support/shared_contexts/requests/api/nuget_packages_shared_context.rb"),
    ("ebb7c6a9e48f6dc3531b90e1a782480bfcb850004b77ef832206339831ce9436", "spec/support/shared_examples/requests/api/nuget_endpoints_shared_examples.rb"),
    ("d065eaee732b14659946c378d3566af38107d1728800ecd9df653de84ec8f942", "spec/support/shared_examples/requests/api/nuget_packages_shared_examples.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    schemas = {}
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed NuGet source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {344: "Group", 345: "Project"}
            ledger.require(all(lines[n - 1].strip() == f"mount ::API::Nuget{kind}Packages"
                               for n, kind in mounts.items()), "missing CE NuGet mount")
        if path.startswith(SCHEMAS):
            schemas[path.removeprefix(SCHEMAS).removesuffix(".json")] = ledger.decode(raw)
    ledger.require(schemas.keys() == set(FILES.values()) | {"dependency_group"}, "missing NuGet schema")
    return schemas


def conforms(value, rule, schemas):
    """Only the vocabulary in the six pinned NuGet schemas is supported."""
    if "$ref" in rule:
        ledger.require(rule == {"$ref": "./dependency_group.json"}, "unexpected NuGet schema reference")
        return conforms(value, schemas["dependency_group"], schemas)
    if "const" in rule:
        return ledger.encode(value) == ledger.encode(rule["const"])
    kind = rule["type"]
    if kind == "object":
        props = rule["properties"]
        return (isinstance(value, dict) and set(rule.get("required", ())) <= value.keys()
                and all(conforms(value[k], props[k], schemas) for k in value.keys() & props.keys()))
    if kind == "array":
        return isinstance(value, list) and all(conforms(v, rule["items"], schemas) for v in value)
    return type(value) is {"integer": int, "string": str}[kind]


def item(name, role, step, expected=200, *, package=NAME, version=SHORT, group=False, **args):
    route = OPERATIONS[name]
    if group:
        route = route.replace(PREFIX, GROUP_PREFIX)
    if expected in (401, 403, 404) and "error" not in args:
        message = {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found"}[expected]
        args["error"] = {"message": message}
    return dict(id=route, name=name, role=role, step=step, expected=expected, package=package,
                version=version, group=group, **args)


def missing(name, role, step, version, **args):
    resource = "Packages" if name in ("registry", "versions") else "Package"
    return item(name, role, step, 404, version=version, error={"message": f"404 {resource} Not Found"}, **args)


def writes():
    for role, version in (("owner", SHORT), ("developer", HIGH), ("maintainer", BETA)):
        yield item("push", role, "new", 201, version=version)
    for role, package, version in (("owner", NAME, GONE), ("developer", OTHER, VERSIONS[OTHER][0]),
                                   ("maintainer", NAME, SPARE), ("owner", PREVIEW, VERSIONS[PREVIEW][0])):
        yield item("push2", role, "prerelease" if package == PREVIEW else "new", 201,
                   package=package, version=version)
    for role, version in (("developer", SHORT), ("maintainer", HIGH), ("owner", BETA)):
        yield item("symbols", role, "attach", 201, version=version)
    # A distinct synthetic file revision makes a permitted replacement
    # distinguishable even if the package count and version do not change.
    yield item("push", "owner", "replace", 201, version=HIGH, variant="updated")
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        for name in UPLOADS:
            yield item(name, role, "denied", status, variant="forbidden")
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401), ("developer", 403)):
        yield item("remove", role, "denied", status)
    for role, version in (("owner", GONE), ("maintainer", SPARE)):
        yield item("remove", role, "delete", 204, version=version)
        yield missing("remove", role, "retry", version)


def reads(group=False):
    for role in ROLES:
        for name in PUBLIC[:3] if group else PUBLIC:
            yield item(name, role, "discover", group=group)
        for name in (("query", "registry", "version") if group else ("query", "registry", "version", "versions", "file")):
            if role in MEMBERS:
                yield item(name, role, "visible", group=group, conditional=name == "file" and role == "reporter")
            else:
                yield item(name, role, "hidden", 401 if role == "anonymous" else 404, group=group)
    for pos, package in enumerate((NAME, OTHER, None)):
        query = {"prerelease": "false", "take": 1, "skip": pos}
        yield item("query", "reporter", f"page.{pos}", group=group, query=query,
                   results=[] if package is None else [package], total=2)
    yield item("query", "reporter", "mixed", group=group, query={"q": "tLaS"}, results=[NAME], total=1)
    yield item("query", "reporter", "empty", group=group, query={"q": "absent"}, results=[], total=0)
    yield item("query", "reporter", "zero", 400, group=group, query={"take": 0}, error={"error": "take is invalid"})
    yield item("query", "reporter", "negative", 400, group=group, query={"skip": -1}, error={"error": "skip is invalid"})
    for version in (HIGH, BETA):
        yield item("version", "reporter", "release." + version, version=version, group=group)
    yield item("version", "reporter", "modern", version="1.2.0", client="6.1.0", group=group)
    yield missing("version", "reporter", "legacy", "1.2.0", client="2.8.6", group=group)
    yield missing("registry", "reporter", "absent", SHORT, package="Absent.Feed", group=group)
    for version in (GONE, SPARE):
        yield missing("version", "reporter", "deleted." + version, version, group=group)
    if group:
        return
    yield missing("versions", "reporter", "absent", SHORT, package="Absent.Feed")
    for version in ACTIVE:
        yield item("file", "reporter", "symbols." + version, version=version, symbols=True)
        if version != SHORT:
            yield item("file", "reporter", "release." + version, version=version, variant="updated" if version == HIGH else "")
    yield item("file", "reporter", "modern", version="1.2.0", client="6.1.0")
    yield missing("file", "reporter", "legacy", "1.2.0", client="2.8.6")
    yield missing("file", "reporter", "other_file", SHORT, wrong_name=True)
    for version in (GONE, SPARE):
        yield missing("file", "reporter", "deleted." + version, version)
    for package in (OTHER, PREVIEW):
        for resource in ("version", "file"):
            yield item(resource, "reporter", "retained." + package.lower(), package=package, version=VERSIONS[package][0])
    yield item("file", "reporter", "range", 206, range="bytes=-19")
    yield item("entry", "anonymous", "descriptor", package="Absent.Feed", version="1.0.0")
    yield missing("file", "reporter", "no_archive", "1.0.0", package="Absent.Feed")
    yield item("find", "anonymous", "missing", 400, error={"error": "id is missing"})
    yield item("filter", "anonymous", "missing", 400, error={"error": "$filter is missing"})


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def filename(name, version, symbol):
    return f"{name}.{version}.".lower() + ("snupkg" if symbol else "nupkg")


def description(name, version):
    return f"Local {name} & {version}"


@lru_cache(maxsize=24)
def archive(name, version, symbol=False, variant=""):
    """Build deterministic ZIPs in memory. The symbol payload is opaque fixture data."""
    desc = description(name, version).replace("&", "&amp;")
    spec = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">
  <metadata>
    <id>{name}</id><version>{version}</version><authors>Fixture</authors>
    <description>{desc}</description><tags>local</tags>
    <dependencies>
      <group targetFramework="net8.0"><dependency id="Local.Lib" version="[2.0,3.0)" /></group>
    </dependencies>
  </metadata>
</package>"""
    content = b"\x00\xff" + f"{name}:{version}:{symbol}:{variant}".encode()
    file = f"lib/net8.0/{name}.pdb" if symbol else "content/sample.bin"
    ext = "pdb" if symbol else "bin"
    types = f"""<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="nuspec" ContentType="application/octet"/>
  <Default Extension="{ext}" ContentType="application/octet-stream"/>
</Types>"""
    links = f"""<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Type="http://schemas.microsoft.com/packaging/2010/07/manifest" Target="/{name}.nuspec" Id="R1"/>
</Relationships>"""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as package:
        for path, value in ((name + ".nuspec", spec), ("[Content_Types].xml", types), ("_rels/.rels", links), (file, content)):
            member = zipfile.ZipInfo(path, date_time=(2026, 1, 2, 0, 0, 0))
            member.create_system = 3
            package.writestr(member, value)
    return data.getvalue()


BOUNDARY = "T02-Nuget-Multipart"


def multipart(req):
    name, version = req["package"], req["version"]
    symbol = req["name"] == "symbols"
    prefix = (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="package"; '
              f'filename="{filename(name, version, symbol)}"\r\nContent-Type: application/octet-stream\r\n\r\n')
    body = archive(name, version, symbol, req.get("variant", ""))
    return prefix.encode() + body + f"\r\n--{BOUNDARY}--\r\n".encode()


def target(req, ids):
    name, package, version = req["name"], req["package"], req["version"]
    method, path = req["id"].split()
    key = str(ids["group" if req["group"] else "project"])
    path = path.replace(":project_id", key).replace(":id", key).replace("\\", "")
    if name not in PUBLIC:
        package = package.lower()
    query = req.get("query", {})
    if name in ("index", "registry", "versions", "version"):
        path += ".json"
    elif name == "find" and req["step"] != "missing":
        query = {"id": f"'{package}'"}
    elif name == "filter" and req["step"] != "missing":
        query = {"$filter": f"(tolower(Id) eq '{package.lower()}')"}
    elif name == "file":
        part = filename(OTHER if req.get("wrong_name") else package, version, req.get("symbols", False))
        path = path.replace("*package_filename", part)
    path = path.replace("*package_name", package).replace("*package_version", version)
    return method, "/api/v4" + path + ("?" + urlencode(query) if query else "")


def digest_plan(routes, plan, restart):
    ids = dict(project=47, group=17)
    wire = [[*target(r, ids), ledger.digest(multipart(r)) if r["name"] in UPLOADS else None] for r in plan]
    checks = [readbacks(r) for r in plan if not r["id"].startswith("GET ")]
    return ledger.digest(ledger.encode([PINS, routes, PATH, USERS, plan, restart, wire, checks]))


def digest():
    return digest_plan(ROUTES, list(requests(False)), list(requests(True)))


def exchange(origin, token, req, ids, *, modified=None):
    method, path = target(req, ids)
    headers = {"Accept": "*/*"}
    if token:
        if method != "GET" and req["role"] == "owner":
            headers["X-NuGet-ApiKey"] = token
        else:
            local = (USERS[req["role"]] + ":" + token).encode()
            headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    data = None
    if method == "PUT":
        headers["Content-Type"] = "multipart/form-data; boundary=" + BOUNDARY
        data = multipart(req)
    if "client" in req:
        headers["X-NuGet-Client-Version"] = req["client"]
    if "range" in req:
        headers["Range"] = req["range"]
    if modified is not None:
        ledger.require(req.get("conditional") and npm.http_date(modified), "invalid NuGet cache validator")
        headers["If-Modified-Since"] = modified
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        try:
            conn.request(method, path, data, headers)
            response = conn.getresponse()
        except BrokenPipeError:
            response = conn.getresponse()
            ledger.require(response.status >= 400, "incomplete NuGet upload")
        raw = response.read(client.BOUND+1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete NuGet response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-range", "last-modified", "accept-ranges",
                                           "www-authenticate", "content-security-policy", "x-nuget-warning",
                                           "x-checksum-sha256"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def service(root, group):
    services = []
    for path, kind, comment in (("query", "SearchQueryService", "Filter and search for packages by keyword."),
                                ("metadata", "RegistrationsBaseUrl", "Get package metadata.")):
        for suffix in ("", "/3.0.0-beta", "/3.0.0-rc"):
            services.append({"@id": f"{root}/{path}", "@type": kind + suffix, "comment": comment})
    if not group:
        for path, kind, comment in (("/download", "PackageBaseAddress/3.0.0", "Get package content (.nupkg)."),
                                    ("", "PackagePublish/2.0.0", "Push and delete (or unlist) packages."),
                                    ("/symbolpackage", "SymbolPackagePublish/4.9.0", "Push symbol packages.")):
            services.append({"@id": root + path, "@type": kind, "comment": comment})
    return dict(version="3.0.0", resources=services)


def address(root, package, version):
    return f"{root}/metadata/{package}/{version}.json"


def details(package, version):
    text = description(package, version)
    return dict(id=package, version=version, authors="Fixture", description=text, summary=text, tags="local")


def registration(root, package, version, stamp):
    url = address(root, package, version)
    content = f"{root}/download/{package}/{version}/{filename(package, version, False)}"
    group = url + "#dependencyGroup/net8.0"
    dependency = {"@id": group + "/local.lib", "@type": "PackageDependency", "id": "Local.Lib", "range": "[2.0,3.0)"}
    framework = {"@id": group, "@type": "PackageDependencyGroup", "targetFramework": "net8.0",
                 "dependencies": [dependency]}
    links = {"@id": url, "packageContent": content}
    entry = dict(links, **details(package, version), published=stamp, dependencyGroups=[framework])
    return dict(links, catalogEntry=entry)


def registered(row, root, package, version, stamps):
    stamp = row["catalogEntry"].get("published")
    if not isinstance(stamp, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", stamp) is None:
        return False
    try:
        datetime.fromisoformat(stamp[:-1])
    except ValueError:
        return False
    return (row == registration(root, package, version, stamp)
            and stamps.setdefault((package, version), stamp) == stamp)


def query(req, root):
    results = []
    for package in req.get("results", sorted(VERSIONS)):
        versions = VERSIONS[package]
        if req.get("query", {}).get("prerelease") == "false":
            versions = tuple(v for v in versions if "-" not in v)
        # Each retained version of a name was deliberately published in ascending precedence.
        releases = [{"@id": address(root, package, version), "version": version, "downloads": 0} for version in versions]
        data = dict(details(package, versions[0]), title=package, totalDownloads=0, verified=True, versions=releases)
        results.append({"@type": "Package", **data})
    return dict(totalHits=req.get("total", len(results)), data=results)


def json_body(req, row, root, groups, stamps):
    name = req["name"]
    if name == "index":
        return row == service(groups if req["group"] else root, req["group"])
    if name == "query":
        return row == query(req, root)
    if name == "version":
        version = SHORT if req["step"] == "modern" else req["version"]
        return registered(row, root, req["package"], version, stamps)
    if name == "versions":
        return row == dict(versions=sorted(ACTIVE))
    if name == "registry":
        if len(row["items"]) != 1 or type(row["count"]) is not int:
            return False
        page = row["items"][0]
        expected = {"@id": address(root, NAME, BETA), "lower": SHORT, "upper": BETA, "count": len(ACTIVE)}
        return (row.keys() == {"items", "count"} and row["count"] == 1
                and page == dict(expected, items=page["items"]) and len(page["items"]) == len(ACTIVE)
                and all(registered(r, root, NAME, v, stamps) for r, v in zip(page["items"], ACTIVE)))
    raise ValueError("unplanned NuGet response")


APP = "http://www.w3.org/2007/app"
ATOM = "http://www.w3.org/2005/Atom"
EDMX = "http://schemas.microsoft.com/ado/2007/06/edmx"
EDM = "http://schemas.microsoft.com/ado/2006/04/edm"
DATA = "http://schemas.microsoft.com/ado/2007/08/dataservices"
META = DATA + "/metadata"


def metadata_xml():
    fields = ("Id", "Version", "Authors", "Dependencies", "Description", "DownloadCount", "IconUrl",
              "Published", "ProjectUrl", "Tags", "Title", "LicenseUrl")
    properties = []
    for name in fields:
        kind = {"DownloadCount": "Int64", "Published": "DateTime"}.get(name, "String")
        nullable = ' Nullable="false"' if name in ("Id", "Version", "DownloadCount", "Published") else ""
        properties.append(f'<Property Name="{name}" Type="Edm.{kind}"{nullable}/>')
    return f"""<edmx:Edmx xmlns:edmx="{EDMX}" Version="1.0">
<edmx:DataServices xmlns:m="{META}" m:DataServiceVersion="2.0" m:MaxDataServiceVersion="2.0">
<Schema xmlns="{EDM}" Namespace="NuGetGallery.OData">
<EntityType Name="V2FeedPackage" m:HasStream="true">
<Key><PropertyRef Name="Id"/><PropertyRef Name="Version"/></Key>
{''.join(properties)}</EntityType></Schema>
<Schema xmlns="{EDM}" Namespace="NuGetGallery">
<EntityContainer Name="V2FeedContext" m:IsDefaultEntityContainer="true">
<EntitySet Name="Packages" EntityType="NuGetGallery.OData.V2FeedPackage"/>
<FunctionImport Name="FindPackagesById" ReturnType="Collection(NuGetGallery.OData.V2FeedPackage)" EntitySet="Packages">
<Parameter Name="id" Type="Edm.String" FixedLength="false" Unicode="false"/>
</FunctionImport></EntityContainer></Schema></edmx:DataServices></edmx:Edmx>"""


def document(req, root):
    name, v2 = req["name"], root + "/v2"
    if name == "edmx":
        return metadata_xml()
    if name == "v2":
        return f"""<service xmlns="{APP}" xmlns:a="{ATOM}" xml:base="{v2}">
<workspace><a:title type="text">Default</a:title>
<collection href="Packages"><a:title type="text">Packages</a:title></collection>
</workspace></service>"""
    package = req["package"].lower() if name == "filter" else req["package"]
    version = req["version"] if name == "entry" else ""
    src = f"{root}/download/{package}/{version}/{package}.{version}.nupkg" if version else v2
    return f"""<entry xmlns="{ATOM}" xmlns:d="{DATA}" xmlns:m="{META}" xml:base="{v2}">
<id>{v2}/Packages(Id='{package}',Version='{version}')</id>
<category term="V2FeedPackage" scheme="{DATA}/scheme"/>
<title type="text">{package}</title><content type="application/zip" src="{src}"/>
<m:properties><d:Version>{version}</d:Version></m:properties></entry>"""


def xml_body(raw, expected):
    try:
        text = raw.decode("utf-8")
        if "<!" in text or "\0" in text:
            return False, False

        def content(value):
            return value if value and not value.isspace() else ""

        def events(source):
            # Child counts preserve nesting in the flat, ordered XML walk.
            return [((e.tag, len(e), e.attrib.keys()), e.attrib, content(e.text), content(e.tail))
                    for e in ElementTree.fromstring(source).iter()]

        got, wanted = events(text), events(expected)
        return got == wanted, [e[0] for e in got] == [e[0] for e in wanted]
    except (ValueError, ElementTree.ParseError, RecursionError):
        return False, False


def file_body(req, fields, raw):
    version = SHORT if req["step"] == "modern" else req["version"]
    expected = archive(req["package"], version, req.get("symbols", False), req.get("variant", ""))
    span, body = None, expected
    if "range" in req:
        span, body = f"bytes {len(expected)-19}-{len(expected)-1}/{len(expected)}", expected[-19:]
    shape = (fields.get("content-length") == str(len(body)) and fields.get("content-range") == span
             and npm.http_date(fields.get("last-modified")) and fields.get("accept-ranges") == "bytes")
    return (raw == body and shape and fields.get("x-checksum-sha256", ledger.digest(expected)) == ledger.digest(expected),
            shape if req["expected"] == 200 else None)


def valid(req, fields, raw, ids, base, schemas, stamps):
    name, expected = req["name"], req["expected"]
    if expected == 204:
        return not raw, None
    if expected < 400 and name == "file":
        return file_body(req, fields, raw)
    project = f"{base}/api/v4/projects/{ids['project']}/packages/nuget"
    groups = f"{base}/api/v4/groups/{ids['group']}/-/packages/nuget"
    if expected == 200 and name in XML:
        return xml_body(raw, document(req, groups if req["group"] else project))
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None
    if expected == 201:
        return row == {"message": "201 Created"}, isinstance(row, dict) and isinstance(row.get("message"), str)
    shape = conforms(row, schemas[FILES[name]], schemas)
    return shape and json_body(req, row, project, groups, stamps), shape


def media_ok(req, fields):
    media = "application/json"
    if req["expected"] == 204:
        media = ""
    elif req["expected"] < 400:
        if req["name"] in XML:
            media = "application/xml"
        if req["name"] == "file":
            media = "application/octet-stream"
    return fields.get("content-type", "").split(";")[0] == media


def protocol(req, fields):
    challenge = 'Basic realm="GitLab Packages Registry"' if req["expected"] == 401 else None
    if fields.get("www-authenticate") != challenge or "x-nuget-warning" in fields:
        return False
    if req["name"] in ("v2", "edmx") and req["expected"] == 200:
        return re.fullmatch(r"nonce-[A-Za-z0-9+/]{21}[AQgw]==", fields.get("content-security-policy", "")) is not None
    return True


def observe(read, origin, token, ids, handles):
    status, fields, raw = exchange(origin, token, read, ids)
    ok, _ = valid(read, fields, raw, ids, origin.base, handles["schemas"], handles["stamps"])
    return (status == read["expected"] and ok and media_ok(read, fields) and not npm.unexpected(fields)
            and protocol(read, fields))


def cached(req, origin, token, ids, modified):
    if not npm.http_date(modified):
        return False
    status, fields, raw = exchange(origin, token, req, ids, modified=modified)
    return (status == 304 and not raw and "content-type" not in fields and "content-range" not in fields
            and fields.get("last-modified", modified) == modified and not npm.unexpected(fields)
            and protocol(req, fields))


def readbacks(req):
    options = dict(package=req["package"], version=req["version"])
    if req["name"] == "remove" and req["step"] != "denied":
        checks = [missing(name, "reporter", "check", **options) for name in ("version", "file")]
    else:
        checks = [item("version", "reporter", "check", **options),
                  item("file", "reporter", "check", variant="updated" if req["step"] == "replace" else "", **options)]
        if req["name"] == "symbols":
            checks.append(item("file", "reporter", "check", symbols=True, **options))

    return checks


def alternate(req, origin, token, ids, handles):
    checks = readbacks(req)

    def ready():
        return all([observe(read, origin, token, ids, handles) for read in checks])

    return wait(ready) if req["name"] == "symbols" and req["expected"] == 201 else ready()


def project(req, status, media, headers, body, schema_ok, protocol_ok, alternate_ok, conditional_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    write = not req["id"].startswith("GET ")
    ledger.require(type(protocol_ok) is bool, "missing NuGet response header comparison")
    ledger.require(type(alternate_ok) is bool if write else alternate_ok is None, "invalid NuGet readback")
    ledger.require(not body or schema_ok is not False, "inconsistent NuGet entity comparison")
    ledger.require(type(conditional_ok) is bool if req.get("conditional") else conditional_ok is None,
                   "invalid NuGet conditional read")
    if conditional_ok:
        ledger.require(status == 200 and body, "missing NuGet cache source")
    for key, value in (("protocol", protocol_ok), ("alternate", alternate_ok), ("conditional", conditional_ok)):
        if value is False:
            row["differences"].append(key)
    return dict(row, protocol_ok=protocol_ok, alternate_ok=alternate_ok, conditional_ok=conditional_ok)


def run(plan, origin, credentials, ids, handles, count):
    rows, snapshots = [], []
    for req in plan:
        status, fields, raw = exchange(origin, credentials[req["role"]], req, ids)
        ok, shape = valid(req, fields, raw, ids, origin.base, handles["schemas"], handles["stamps"])
        other = None
        if not req["id"].startswith("GET "):
            other = alternate(req, origin, credentials["reporter"], ids, handles)
        conditional = None
        if req.get("conditional"):
            conditional = status == 200 and ok and cached(
                req, origin, credentials[req["role"]], ids, fields.get("last-modified"))
        checked = protocol(req, fields)
        rows.append(project(req, status, media_ok(req, fields), npm.unexpected(fields), ok,
                            shape if status == req["expected"] else None, checked, other, conditional))
        # A fresh v2 nonce is expected. Compare the policy, never a nonce across responses.
        if req["name"] in ("v2", "edmx"):
            fields.pop("content-security-policy", None)
        snapshots.append([status, fields, checked, conditional, ledger.digest(raw)])
    return rows, snapshots[-count:]


def read(origin, credentials, _commit, _pid, *, ids, handles):
    restart = "stamps" in handles
    handles.setdefault("stamps", {})
    return run(requests(restart), origin, credentials, ids, handles, len(list(reads())))
