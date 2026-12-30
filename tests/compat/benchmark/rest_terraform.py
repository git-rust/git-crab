"""Private Terraform module publication, discovery and archive retrieval."""

import base64
import gzip
import http.client
import io
import re
import tarfile
from functools import lru_cache
from urllib.parse import quote

import ledger
import rest
import rest_client as client
import rest_npm as npm
import rest_snippet_notes as common

GROUP = "t02-terraform"
PATH = GROUP + "/sample"
MODE = "single_engine_terraform"
FIXTURE = "private-terraform-module"
STATE = "published-modules-and-providers"
ROLES = npm.ROLES
MEMBERS = npm.MEMBERS
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
MODULE, SYSTEM = "quartz", "local"
LOW, HIGH, MIDDLE = "1.2.0", "1.10.0", "1.3.0"
CREATED = (LOW, HIGH, MIDDLE)
OTHER, PROVIDER, ABSENT = "basalt", "other", "9.9.9"
PROJECT = "/projects/:id/packages/terraform/modules/:module_name/:module_system"
ROOT = "/packages/terraform/modules/v1/:module_namespace/:module_name/:module_system"
VERSION = "/*module_version"
OPERATIONS = {
    "publish": "PUT " + PROJECT + VERSION + "/file",
    "project": "GET " + PROJECT,
    "exact": "GET " + PROJECT + VERSION,
    "versions": "GET " + ROOT + "/versions",
    "latest": "GET " + ROOT,
    "detail": "GET " + ROOT + VERSION,
    "redirect": "GET " + ROOT + "/download",
    "download": "GET " + ROOT + VERSION + "/download",
    "file": "GET " + ROOT + VERSION + "/file",
}
ROUTES = {route: "terraform." + name for name, route in OPERATIONS.items()}
METADATA = ("versions", "latest", "detail")
ARCHIVES = ("project", "exact", "file")
SCHEMAS = "spec/fixtures/api/schemas/public_api/v4/packages/terraform/modules/v1/"
PINS = ledger.unique((path, sha) for sha, path in (
    ("387785988d0d0d545d4299f3df75efb03dea7f832b885a4299403485c6e3c2ce", "app/finders/concerns/packages/finder_helper.rb"),
    ("3da401cc38977120a3bd87c99eb6f5e3f49dfd00b95f520a5047cb92630c59bc", "app/finders/packages/packages_finder.rb"),
    ("ec00f14c36a8bea63aea7aa716d40c057c377343705bdf525d96f0acd21d1b7b", "app/finders/packages/projects_finder.rb"),
    ("3ff96f163f3f75636e2f69505d3eb9eda2e627f9b090d1fd04282af343bda250", "app/finders/packages/terraform_module/packages_finder.rb"),
    ("daaefd9fe14ba988f7b134eb7d210f913bcb700bd460622ebf820826e9b823c6", "app/models/concerns/semantic_versionable.rb"),
    ("95cc8690749db858c1d7d9d2f5b5e5b3875e90a8b4d27bf2d7ee494b9764ed70", "app/models/namespace/package_setting.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("c3ce2352a6ce13864c3675b5bd66249c175e47ea559b7c7cca0e8dad35f72475", "app/models/packages/terraform_module/metadatum.rb"),
    ("38e07972c4fddcbc69825e794bf310a52f33adbb260f657e6d7318bb574403c3", "app/models/packages/terraform_module/package.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("e09c5a1c1fd03d785d8bb063357251612030fd23dac47debfc807e56cc8b2b67", "app/presenters/terraform/module_version_presenter.rb"),
    ("7b99d799ca2ffa8f912c8c801adb340d7b987d889d1513c19d64457eee7f055a", "app/presenters/terraform/modules_presenter.rb"),
    ("76626ac1af3fae8882bc4e77f60df42665507735cbc6b8d107cff2ba7f791f4a", "app/services/packages/terraform_module/create_package_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("7b991cb94c4a48d5473d8bfb9467b4b32b06b0ce47232732c7dd0503666e28fc", "lib/api/entities/terraform/module_version.rb"),
    ("7735fa727987de7bac68c8cbed0a1053a6ec8251a47748a5ba1748a02fe3d6fe", "lib/api/entities/terraform/module_versions.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("054b8f3329bfe8849c4a766ffb29f0c3db19466eb60cf3180035e37b10e2a4bb", "lib/api/helpers/packages/basic_auth_helpers.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("44feaa4b0bf7bdf96db203fe092d225a441f4911490c3e513d783d182a2bde41", "lib/api/terraform/modules/v1/namespace_packages.rb"),
    ("68149e08a751164133d1b302c22b7dccb4206921e8f055b01b47349bff51d523", "lib/api/terraform/modules/v1/project_packages.rb"),
    ("1971f97a15f4befb39f103ea8e6f8218be753cff1cc43b096589287c64c531e9", "spec/fixtures/api/schemas/public_api/v4/packages/terraform/modules/v1/module.json"),
    ("6853bdb4586b2072cd1c05a6763442a1ef2b29596651e6c36651a9755de7f232", "spec/fixtures/api/schemas/public_api/v4/packages/terraform/modules/v1/modules.json"),
    ("277bd6b353b5146b752a4d16a13e259d13e33f9059df5a1ee70333777796c346", "spec/fixtures/api/schemas/public_api/v4/packages/terraform/modules/v1/single_version.json"),
    ("1b99976800bdd57a045d98305852f4c0ed32ac6265e051a42a77acad7b7f6351", "spec/fixtures/api/schemas/public_api/v4/packages/terraform/modules/v1/version.json"),
    ("82b699367211a5e2001f8db9817d0b0e2c2f40a93405be653fba76dd9a29a680", "spec/fixtures/api/schemas/public_api/v4/packages/terraform/modules/v1/versions.json"),
    ("ff02e231ebe9c5a60aabd9f73489e7f9a8539fef4286cbb6d78ce56468ac1df6", "spec/requests/api/terraform/modules/v1/namespace_packages_spec.rb"),
    ("bc442f24a7cdc6d561b8879e7ecefb8ef931df7c1c461cc3ffe16b943714d65d", "spec/requests/api/terraform/modules/v1/project_packages_spec.rb"),
    ("f4c4b9a88d88f1cb6136e56c705fb159f38c02bfd74f85c48479ebbe1a86ee05", "spec/support/shared_examples/requests/api/terraform/modules/v1/packages_shared_examples.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    schemas = {}
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed Terraform source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {391: "Namespace", 392: "Project"}
            ledger.require(all(lines[n - 1].strip() == f"mount ::API::Terraform::Modules::V1::{kind}Packages"
                               for n, kind in mounts.items()), "missing CE Terraform mount")
        if path.startswith(SCHEMAS):
            schemas[path.removeprefix(SCHEMAS).removesuffix(".json")] = ledger.decode(raw)
    ledger.require(schemas.keys() == {"module", "modules", "version", "versions", "single_version"},
                   "missing Terraform schema")
    return schemas


def conforms(value, rule, schemas):
    """Only the vocabulary in the five pinned module schemas is supported."""
    if "$ref" in rule:
        ref = rule["$ref"]
        ledger.require(ref in ("./version.json", "./module.json"), "unexpected Terraform schema reference")
        return conforms(value, schemas[ref[2:-5]], schemas)
    kind = rule.get("type")
    if kind == "object":
        props = rule["properties"]
        return (isinstance(value, dict) and set(rule["required"]) <= value.keys()
                and all(conforms(value[k], props[k], schemas) for k in value.keys() & props.keys()))
    if kind == "string":
        return isinstance(value, str)
    # The two collection properties declare items without an explicit array type.
    ledger.require(kind == "array" or (kind is None and "items" in rule), "unexpected Terraform schema")
    return (isinstance(value, list) and rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", len(value))
            and all(conforms(v, rule["items"], schemas) for v in value))


def item(name, role, step, expected=200, *, module=MODULE, system=SYSTEM, version=HIGH, **options):
    if expected >= 400 and "error" not in options:
        options["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found"}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, module=module,
                system=system, version=version, **options)


def writes():
    for role, version in zip(("owner", "developer", "maintainer"), CREATED, strict=True):
        yield item("publish", role, "new", 201, version=version)
    yield item("publish", "owner", "provider", 201, system=PROVIDER)
    yield item("publish", "developer", "module", 201, module=OTHER)
    error = {"message": "A module with the same name & version already exists in the project."}
    yield item("publish", "developer", "repeat", 403, error=error)
    yield item("publish", "maintainer", "replace", 403, error=error, variant="replacement")
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        yield item("publish", role, "denied", status, version=ABSENT)


def reads():
    for role in ROLES:
        if role not in MEMBERS:
            for name in ("project", "exact"):
                yield item(name, role, "denied", 404 if role == "outsider" else 401)
            for name in (*METADATA, "redirect", "download"):
                yield item(name, role, "denied", 403 if role == "outsider" else 401)
            if role == "anonymous":
                yield item("file", role, "missing-grant", 401)
            continue
        # The project finder sorts version text. The namespace finder uses semver.
        for name, version in (("project", MIDDLE), ("exact", HIGH)):
            yield item(name, role, "direct", version=version)
            yield item(name, role, "discover", 204, version=version, query="terraform-get=1")
            yield item(name, role, "archive", version=version, query="archive=tgz")
        for name in METADATA:
            yield item(name, role, "visible")
        yield item("redirect", role, "latest", 302)
        yield item("download", role, "locate", 204)
        yield item("file", role, "archive")
    for step, options in (("low", {"version": LOW}), ("middle", {"version": MIDDLE}),
                          ("provider", {"system": PROVIDER}), ("module", {"module": OTHER})):
        for name in ("exact", "detail", "download", "file"):
            yield item(name, "reporter", step, 204 if name == "download" else 200, **options)
        if step in ("provider", "module"):
            for name in ("project", "versions", "latest", "redirect"):
                yield item(name, "reporter", step, 302 if name == "redirect" else 200, **options)
    for name in ("exact", "detail", "download"):
        yield item(name, "reporter", "absent", 404, version=ABSENT)
    for name in ("exact", "file"):
        yield item(name, "reporter", "range", 206, range="bytes=-19")
    for name in ("project", "exact"):
        yield item(name, "reporter", "invalid", 400, query="terraform-get=0", error={"error": "terraform-get is invalid"})
    yield item("versions", "reporter", "empty", module="absent")


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def readbacks(req):
    opts = {key: req[key] for key in ("module", "system", "version")}
    if req["step"] == "denied":
        return [item(name, "reporter", "check", 404, **opts) for name in ("exact", "detail")]
    return [item(name, "reporter", "check", **opts) for name in ("exact", "file")]


@lru_cache(maxsize=8)
def archive(module, system, version, variant=""):
    data = io.BytesIO()
    body = f'output "identity" {{\n  value = "{module}/{system}/{version}{variant}"\n}}\n'.encode()
    with gzip.GzipFile(fileobj=data, mode="wb", mtime=0, compresslevel=9) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            entry = tarfile.TarInfo("main.tf")
            entry.size = len(body)
            tar.addfile(entry, io.BytesIO(body))
    return data.getvalue()


def payload(req):
    return archive(req["module"], req["system"], req["version"], req.get("variant", ""))


def target(req, ids):
    method, path = req["id"].split()
    project_id = quote(PATH, safe="") if req["role"] == "reporter" else str(ids["project"])
    path = path.replace(":id", project_id).replace(":module_namespace", GROUP)
    path = path.replace(":module_name", req["module"]).replace(":module_system", req["system"])
    path = path.replace("*module_version", req["version"])
    return method, "/api/v4" + path + ("?" + req["query"] if "query" in req else "")


def digest():
    plan = list(requests(False))
    wire = [[*target(r, {"project": 47}), ledger.digest(payload(r)) if r["name"] == "publish" else None] for r in plan]
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, USERS, plan, list(reads()), wire,
                                        [readbacks(r) for r in writes()]]))


def metadata(req, base):
    module, provider, version = req["module"], req["system"], req["version"]
    source = f"{base}/{PATH}"
    if req["name"] != "versions":
        return dict(name=f"{module}/{provider}", provider=provider, providers=[provider], root={"dependencies": []},
                    source=source, submodules=[], version=version, versions=[version])
    if req["step"] == "empty":
        return {"modules": [{"versions": []}]}
    versions = CREATED if (module, provider) == (MODULE, SYSTEM) else (HIGH,)
    root = dict(dependencies=[], providers=[{"name": provider, "version": ""}])
    entries = [dict(version=v, submodules=[], root=root) for v in versions]
    return {"modules": [dict(source=source, versions=entries)]}


def valid(req, fields, raw, base, schemas):
    expected, name = req["expected"], req["name"]
    if expected in (204, 302):
        return not raw, None, None
    if expected < 400 and name in ARCHIVES:
        data = payload(req)
        span, body = None, data
        if expected == 206:
            span, body = f"bytes {len(data)-19}-{len(data)-1}/{len(data)}", data[-19:]
        shape = (fields.get("content-length") == str(len(body)) and fields.get("content-range") == span
                 and npm.http_date(fields.get("last-modified")) and fields.get("accept-ranges") == "bytes")
        return (raw == body and shape and fields.get("x-checksum-sha256", ledger.digest(data)) == ledger.digest(data),
                shape if expected == 200 else None, None)
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None, None
    if expected == 201:
        return row == {"message": "201 Created"}, isinstance(row, dict) and isinstance(row.get("message"), str), None
    wanted = metadata(req, base)
    if name == "versions":
        shape = (conforms(row, schemas["versions"], schemas)
                 and conforms(row["modules"], schemas["modules"], schemas))
        if not shape or row.keys() != {"modules"} or len(row["modules"]) != 1:
            return False, shape, False
        row, wanted = row["modules"][0], wanted["modules"][0]
    else:
        shape = conforms(row, schemas["single_version"], schemas)
        if not shape:
            return False, False, False
    versions = row.pop("versions") == wanted.pop("versions")
    return row == wanted, shape, versions


def media_ok(req, fields):
    media = "application/json"
    if req["expected"] in (204, 302):
        media = ""
    elif req["name"] in ARCHIVES and req["expected"] in (200, 206):
        media = "application/octet-stream"
    return fields.get("content-type", "").split(";")[0] == media


def grant(req, ids, fields):
    _, path = target(req, ids)
    file = path.removesuffix("/download") + "/file"
    matched = re.fullmatch(re.escape(file) + r"\?token=([A-Za-z0-9_.-]{16,2048})&archive=tgz",
                           fields.get("x-terraform-get", ""))
    return matched[1] if matched else None


def protocol(req, ids, base, fields):
    challenge = 'Basic realm="GitLab Packages Registry"' if req["expected"] == 401 else None
    if fields.get("www-authenticate") != challenge:
        return False
    _, path = target(req, ids)
    location = None
    if req["expected"] == 302:
        location = path.removesuffix("/download") + f"/{req['version']}/download"
    if fields.get("location") != location:
        return False
    if req["expected"] != 204:
        return "x-terraform-get" not in fields
    if req["name"] == "download":
        return grant(req, ids, fields) is not None
    return fields.get("x-terraform-get") == base + path.split("?")[0] + "?archive=tgz"


def exchange(origin, token, req, ids):
    method, path = target(req, ids)
    headers, body = {"Accept": "*/*"}, None
    if method == "PUT":
        headers["Content-Type"] = "application/octet-stream"
        body = payload(req)
        if token:
            headers["PRIVATE-TOKEN"] = token
    elif token and req["name"] == "file":
        # Only the opaque query value may cross into a fresh, credential-free file request.
        locator = item("download", req["role"], "locate", 204, module=req["module"],
                       system=req["system"], version=req["version"])
        status, fields, raw = exchange(origin, token, locator, ids)
        ledger.require(status == 204 and not raw and not npm.unexpected(fields) and media_ok(locator, fields)
                       and protocol(locator, ids, origin.base, fields), "missing private Terraform locator")
        path += f"?token={grant(locator, ids, fields)}&archive=tgz"
    elif token and req["name"] in ("project", "exact"):
        local = (USERS[req["role"]] + ":" + token).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    elif token:
        headers["Authorization"] = "Bearer " + token
    if "range" in req:
        headers["Range"] = req["range"]
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
        except BrokenPipeError:
            response = conn.getresponse()
            ledger.require(response.status >= 400, "incomplete Terraform upload")
        raw = response.read(client.BOUND+1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete Terraform response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-range", "last-modified", "accept-ranges",
                                           "www-authenticate", "x-terraform-get", "x-checksum-sha256"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def project(req, status, media, headers, body, schema_ok, protocol_ok, alternate_ok, versions_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    write = req["name"] == "publish"
    metadata_read = req["name"] in METADATA and req["expected"] == 200
    ledger.require(type(protocol_ok) is bool, "missing Terraform protocol check")
    ledger.require(type(alternate_ok) is bool if write else alternate_ok is None, "missing Terraform readback")
    ledger.require(type(versions_ok) is bool if metadata_read else versions_ok is None, "invalid version check")
    ledger.require(schema_ok is not False or not (body or versions_ok), "inconsistent Terraform entity comparison")
    ledger.require(req["expected"] != 302 or "location" not in headers, "unexpected redirect comparison")
    for key, value in (("protocol", protocol_ok), ("alternate", alternate_ok), ("versions", versions_ok)):
        if value is False:
            row["differences"].append(key)
    return dict(row, protocol_ok=protocol_ok, alternate_ok=alternate_ok, versions_ok=versions_ok)


def observe(req, origin, credentials, ids, schemas):
    status, fields, raw = exchange(origin, credentials[req["role"]], req, ids)
    ok, shape, versions = valid(req, fields, raw, origin.base, schemas)
    other = None
    if req["name"] == "publish":
        results = [observe(read, origin, credentials, ids, schemas)[0] for read in readbacks(req)]
        other = all(not row["differences"] for row in results)
    unexpected = npm.unexpected(fields)
    if req["expected"] == 302 and "location" in unexpected:
        unexpected.remove("location")
    checked = protocol(req, ids, origin.base, fields)
    row = project(req, status, media_ok(req, fields), unexpected, ok,
                  shape if status == req["expected"] else None, checked, other, versions)
    # Fresh grants rotate. Store their validation result only, including in restart comparisons.
    fields.pop("x-terraform-get", None)
    return row, [row, fields, ledger.digest(raw)]


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for req in requests(handles.get("published", False)):
        row, snapshot = observe(req, origin, credentials, ids, handles["schemas"])
        rows.append(row)
        if req["name"] != "publish":
            snapshots.append(snapshot)
    handles["published"] = True
    return rows, snapshots
