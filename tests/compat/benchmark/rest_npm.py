"""Private npm publication, resolution across three scopes and Workhorse downloads."""

import base64
import gzip
import hashlib
import http.client
import io
import re
import tarfile
from email.utils import format_datetime, parsedate_to_datetime
from functools import lru_cache
from urllib.parse import quote

import ledger
import rest
import rest_client as client
import rest_snippet_notes as common
from rest_merge_actions import wait

GROUP = "t02-npm"
PATH = GROUP + "/sample"
NAME = "@" + GROUP + "/tree"
DEVELOPER = "labdeveloper"
MODE = "single_engine_npm"
FIXTURE = "private-npm-registries"
STATE = "scoped-versions-and-tags"
ROLES = ("owner", "maintainer", "developer", "reporter", "outsider", "anonymous")
MEMBERS = ROLES[:4]
HIGH, LOW, MIDDLE = "1.10.0", "1.2.0", "1.3.0"
VERSIONS = (HIGH, LOW, MIDDLE)
TAGS = {HIGH: "stable", LOW: "latest", MIDDLE: "rc"}
FINAL = {"stable": HIGH, "latest": HIGH, "rc": MIDDLE}
SCOPES = {"project": "/projects/:id/packages/npm", "group": "/groups/:id/-/packages/npm",
          "instance": "/packages/npm"}
PROJECT = SCOPES["project"]
ROUTES = {"PUT " + PROJECT + "/:package_name": "npm.publish",
          "GET " + PROJECT + "/*package_name/-/*file_name": "npm.tarball"}
for scope, root in SCOPES.items():
    tags = root + "/-/package/*package_name/dist-tags"
    ROUTES.update({"GET " + root + "/*package_name": f"npm.{scope}.metadata",
                   "GET " + tags: f"npm.{scope}.tags",
                   "PUT " + tags + "/:tag": f"npm.{scope}.set",
                   "DELETE " + tags + "/:tag": f"npm.{scope}.remove"})
OPERATIONS = {slug: path for path, slug in ROUTES.items()}
PINS = ledger.unique((path, sha) for sha, path in (
    ("10e410ba39b2e62ccfdb179f15df0d2423f355ca799f680137b219864d1ddb13", "app/finders/packages/npm/package_finder.rb"),
    ("4f50f4d3640aa4a30aca53ff79219ac717607620619bbabb8d3c1ec3ea538c1e", "app/finders/packages/tags_finder.rb"),
    ("ca8172fc0e6a951b69225a7a4d266b5d22e550303e3e05433354cfce3a7e2a28", "app/models/packages/npm/package.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("6046db67bb3960b0414cb80c69e5d015ef01023f4ccd1c6283f741bfdb6e2a0c", "app/services/packages/create_temporary_package_service.rb"),
    ("5367cf27e17d6fa94603fb551e58accfcb899cacab788789ed1e0cf7824fcfed", "app/services/packages/npm/check_manifest_coherence_service.rb"),
    ("535a54f2f39c7848c24eaa29c88bb26b8e8ec80761d2a92e197d74cf9a2cf33f", "app/services/packages/npm/create_package_service.rb"),
    ("c23c6260976bfd238b62d77f271526fa0a71d0659c5c4eef68f53ede27ebb2a5", "app/services/packages/npm/create_tag_service.rb"),
    ("3a138672f9d56875037723b4d2a32cb7fc08f4b43a1f51dbb27e191c439f5492", "app/services/packages/npm/create_temporary_package_service.rb"),
    ("3dcb7cfa237a4538c2ad75be09d74a3467512f1f53cf525a2f10cacabef828ab", "app/services/packages/npm/generate_metadata_service.rb"),
    ("09045639ad0384fa653cbb0a49d14879f0f5a374bf85f14f287c9ce0f31952ba", "app/services/packages/npm/process_package_file_service.rb"),
    ("2ff6ab40d1b159192ac9add9911bb7402135fe46106c23ffd9046731d2828615", "app/services/packages/npm/process_temporary_package_file_service.rb"),
    ("5a2a002aa585a4a430a3107ab089610fcf40bfb79c723eb7083c64542d9624a2", "app/services/packages/remove_tag_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("6493e2c61f77653ef1fad28f1d3743bfd70627398387b5145aab54337cacbf2b", "config/feature_flags/development/npm_allow_packages_in_multiple_projects.yml"),
    ("bdbec4c32392ce21d2dd64392fb56ce2415f36fabff2df36585724588ca7f4bd", "config/feature_flags/gitlab_com_derisk/npm_metadata_time.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("b6a48c0d5e2831c3f06309c87b080d9ab5e2d95b0fc64a8582363af2f85a4bea", "lib/api/concerns/packages/npm_endpoints.rb"),
    ("7514cda68c812f19e757e96c976463310203695b59b4dec03fa124bdfaa4885d", "lib/api/concerns/packages/npm_namespace_endpoints.rb"),
    ("d53176d70c228afb8b18c03c3a2ce22436b74559ea8df0dd14764d35db0e110a", "lib/api/entities/npm_package.rb"),
    ("500f00cdbb78555142f6b902eaa0dfadc2cfc48d595b4bc516721bffd2c07ae1", "lib/api/entities/npm_package_tag.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("c46901aa8cd03b12dcfc7f47657c91cf82a910aacae6aba3443dc2cc94103bf0", "lib/api/helpers/packages/npm.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("dd2fa91413a25a82ef532161cf9101545aad75fc22acb3e54de2e37dba62a013", "lib/api/npm_group_packages.rb"),
    ("a98c20223f5b9ce50f2f2bc864b366bf2937c480fe80a9bd9c6d57d01264e3e0", "lib/api/npm_instance_packages.rb"),
    ("b9e7d7e484a282d7db3cbf014d613a5b38eefb0c4497d344376d41502e4cdf10", "lib/api/npm_project_packages.rb"),
    ("1fef8b2c162894aed10b7bd76218a4184f93b8b17a7816ea5ae911ef1d1201d3", "spec/fixtures/api/schemas/public_api/v4/packages/npm_package.json"),
    ("b16d0d557a3abe836292567d9da57579f111cfc4aad8e51705155d29d556b8e4", "spec/fixtures/api/schemas/public_api/v4/packages/npm_package_tags.json"),
    ("e5997def9df92a2fa12ae5b64cc38a1e7565bdb484ed369c0d978f9c5d352175", "spec/fixtures/api/schemas/public_api/v4/packages/npm_package_version.json"),
    ("a5eb5678d5755ddb99ef5b5f6f0b92d0c5de34e05ac317a535bccae164088b65", "spec/requests/api/npm_group_packages_spec.rb"),
    ("e4af101a9647efc4d63df4b407f3df836e27ea19501daa03ea3d925b26af8d53", "spec/requests/api/npm_instance_packages_spec.rb"),
    ("557a0fcd6442c535e6872026eba4b9046768ccc1542bf28b942b27411119100b", "spec/requests/api/npm_project_packages_spec.rb"),
    ("043b730778955555231e0247e59ee4bd944b34f3cc1c54aa88f37813c2a18c9b", "spec/support/shared_contexts/requests/api/npm_packages_metadata_shared_examples.rb"),
    ("9f381573fea2da3afcaf14ef05305fb9e9a8ec6fb73499ca71af4e7570caaed4", "spec/support/shared_examples/requests/api/npm_packages_shared_examples.rb"),
    ("0f0f4339b3d29369e431a339fb15eb423521c924237b7525dcf716065944d527", "spec/support/shared_examples/requests/api/npm_packages_tags_shared_examples.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed npm source")
        if path == "lib/api/api.rb":
            mounts = {341: "Group", 342: "Instance", 343: "Project"}
            lines = raw.decode().splitlines()
            ledger.require(all(lines[n - 1].strip() == f"mount ::API::Npm{kind}Packages"
                               for n, kind in mounts.items()), "missing CE npm mount")


def manifest(version):
    return dict(name=NAME, version=version, dependencies={"sample-peer": "^" + version},
                devDependencies={"sample-dev": "~" + version}, engines={"node": ">=20"})


def filename(version):
    return f"{NAME}-{version}.tgz"


@lru_cache(maxsize=4)
def archive(version):
    # No npm CLI or lifecycle scripts. Include a version-specific binary member.
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode="wb", mtime=0, compresslevel=9) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, body in (("package.json", ledger.encode(manifest(version))),
                               ("sample.bin", b"\x00\xff" + version.encode())):
                entry = tarfile.TarInfo("package/" + name)
                entry.size = len(body)
                tar.addfile(entry, io.BytesIO(body))
    return data.getvalue()


def checksums(version):
    body = archive(version)
    # Legacy npm wire field. Verify archive bytes independently on download.
    return dict(shasum=hashlib.sha1(body, usedforsecurity=False).hexdigest(),
                integrity="sha512-" + base64.b64encode(hashlib.sha512(body).digest()).decode())


def payload(version, tag):
    body = archive(version)
    metadata = dict(manifest(version), dist=checksums(version))
    attachment = dict(content_type="application/octet-stream", length=len(body), data=base64.b64encode(body).decode())
    return {"name": NAME, "versions": {version: metadata}, "dist-tags": {tag: version},
            "_attachments": {filename(version): attachment}}


def missing(label):
    reason = label + " not found"
    return dict(error=reason, message="404 " + reason.title())


def item(name, scope, role, step, expected=200, **args):
    slug = "npm." + (name if name in ("publish", "tarball") else scope + "." + name)
    if expected in (401, 403):
        args["error"] = {"message": "401 Unauthorized" if expected == 401 else "403 Forbidden"}
    if expected == 404 and "error" not in args:
        args["error"] = missing("Group" if scope == "group" else "Project")
    return dict(id=OPERATIONS[slug], name=name, scope=scope, role=role, step=step, expected=expected, **args)


def publications():
    current = {}
    for version, role in zip(VERSIONS, ("owner", "developer", "maintainer"), strict=True):
        tag = TAGS[version]
        current[tag] = version
        yield item("publish", "project", role, "new", version=version, tag=tag, count=len(current),
                   tags={"latest": HIGH, **current})
    for role, status in (("anonymous", 401), ("outsider", 404), ("reporter", 403)):
        yield item("publish", "project", role, "denied", status, version="1.4.0", tag="new",
                   count=3, tags=dict(current))
    # CE accepts a temporary package before duplicate detection in the worker.
    yield item("publish", "project", "owner", "duplicate", version=HIGH, tag="changed", count=3, tags=current)


def changes(scope, current):
    channel = "stage-" + scope

    def change(name, role, step, status, tag=channel, **args):
        if status == 204:
            if name == "set":
                current[tag] = args["version"]
            elif tag == "latest":
                current["latest"] = HIGH  # computed by VersionSorter, no explicit latest remains
            else:
                del current[tag]
        return item(name, scope, role, step, status, tag=tag, tags=dict(current), count=3, **args)

    for role, status in (("anonymous", 401), ("outsider", 404), ("reporter", 403)):
        yield change("set", role, "denied", status, version=HIGH)
    yield change("set", "owner", "absent", 404, version="8.0.0", error=missing("Package"))
    reason = '"Version" not given'
    yield change("set", "owner", "blank", 400, version=" ",
                 error=dict(error=reason, message="400 Bad request - " + reason))
    yield change("set", "developer", "create", 204, version=LOW)
    yield change("set", "developer", "repeat", 204, version=LOW)
    yield change("set", "maintainer", "move", 204, version=MIDDLE)
    for role, status in (("anonymous", 401), ("outsider", 404), ("reporter", 403), ("developer", 403)):
        yield change("remove", role, "denied", status)
    yield change("remove", "owner", "delete", 204)
    yield change("remove", "owner", "retry", 404, error=missing("Package tag"))
    # Select a lower version explicitly before testing the computed fallback.
    yield change("set", "owner", "override", 204, "latest", version=MIDDLE)
    yield change("remove", "maintainer", "fallback", 204, "latest")


def requests(restart):
    if not restart:
        yield from publications()
        current = {tag: version for version, tag in TAGS.items()}
        for scope in SCOPES:
            yield from changes(scope, current)
    for role in ROLES:
        for scope in SCOPES:
            for name in ("metadata", "tags"):
                if role in MEMBERS:
                    yield item(name, scope, role, "resolved", count=3, tags=FINAL)
                else:
                    yield item(name, scope, role, "hidden", 401 if role == "anonymous" else 404)
        if role not in MEMBERS:
            yield item("tarball", "project", role, "hidden", 404, version=HIGH)
            continue
        for version in VERSIONS:
            yield item("tarball", "project", role, TAGS[version], version=version)
    for step, value in (("prefix", "bytes=0-31"), ("suffix", "bytes=-23")):
        yield item("tarball", "project", "reporter", step, 206, version=HIGH, range=value)
    yield item("tarball", "project", "reporter", "cached", 304, version=HIGH)


def target(req, ids):
    method, path = req["id"].split()
    if ":id" in path:
        scope = req["scope"]
        key = (PATH if scope == "project" else GROUP) if req["role"] == "reporter" else str(ids[scope])
        path = path.replace(":id", quote(key, safe=""))
    package = NAME if req["name"] == "tarball" else quote(NAME, safe="@")
    path = path.replace(":package_name", package).replace("*package_name", package)
    if "*file_name" in path:
        path = path.replace("*file_name", filename(req["version"]))
    if ":tag" in path:
        path = path.replace(":tag", req["tag"])
    data = None
    if req["name"] == "publish":
        data = payload(req["version"], req["tag"])
    if req["name"] == "set":
        data = req["version"]
    return method, "/api/v4" + path, data


def digest():
    plan = list(requests(False))
    return ledger.digest(ledger.encode([PINS, ROUTES, GROUP, NAME, DEVELOPER, plan, list(requests(True)),
                                        [target(r, {"project": 47, "group": 17}) for r in plan]]))


def exchange(origin, token, req, ids, modified=None):
    method, path, data = target(req, ids)
    headers = {"Accept": "*/*"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = "application/json"
    if "range" in req:
        headers["Range"] = req["range"]
    if req["step"] == "cached":
        ledger.require(http_date(modified), "no valid npm cache validator")
        headers["If-Modified-Since"] = modified
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        conn.request(method, path, None if data is None else ledger.encode(data), headers)
        response = conn.getresponse()
        raw = response.read(client.BOUND+1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete npm response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-range", "last-modified", "accept-ranges"}
        observed = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, observed, raw
    finally:
        conn.close()


def http_date(value):
    try:
        return (isinstance(value, str) and len(value) == 29 and value.endswith(" GMT")
                and format_datetime(parsedate_to_datetime(value), usegmt=True) == value)
    except (ValueError, TypeError, OverflowError):
        return False


def download(req, headers, raw, modified):
    version = req["version"]
    if req["expected"] == 304:
        return (not raw and http_date(modified) and "content-range" not in headers
                and headers.get("last-modified", modified) == modified)
    body = archive(version)
    start, stop = 0, len(body)
    if req["step"] == "prefix":
        stop = 32
    if req["step"] == "suffix":
        start = stop - 23
    interval = f"bytes {start}-{stop-1}/{len(body)}" if "range" in req else None
    stamp = headers.get("last-modified")
    return (raw == body[start:stop] and headers.get("content-length") == str(stop-start)
            and headers.get("content-range") == interval and headers.get("accept-ranges") == "bytes"
            and http_date(stamp) and (modified is None or stamp == modified))


def strings(values):
    return isinstance(values, dict) and all(k and isinstance(v, str) for k, v in values.items())


def version_shape(row):
    return (isinstance(row, dict) and isinstance(row.get("name"), str) and isinstance(row.get("version"), str)
            and isinstance(row.get("dist"), dict)
            and all(isinstance(row["dist"].get(k), str) for k in ("shasum", "tarball"))
            and isinstance(row.get("engines", {}), dict)
            and all(strings(row.get(k, {})) for k in ("dependencies", "devDependencies", "peerDependencies",
                                                       "bundleDependencies"))
            and all(isinstance(row.get(k, ""), str) for k in ("bin", "deprecated"))
            and isinstance(row.get("directories", []), list)
            and all(type(row.get(k, False)) is bool for k in ("_hasShrinkwrap", "hasInstallScript")))


def metadata(req, row, ids, base):
    versions = row.get("versions")
    shape = (isinstance(row.get("name"), str) and isinstance(versions, dict)
             and all(version_shape(v) for v in versions.values()) and strings(row.get("dist-tags")))
    if not shape or set(versions) != set(VERSIONS[:req["count"]]):
        return False, shape, False
    # Keep wire additions separate so a wrong association with the same extra
    # fields still causes a body mismatch. Never follow a returned URL.
    exact = row.keys() == {"name", "versions", "dist-tags"}
    valid = row["name"] == NAME and row["dist-tags"] == req["tags"]
    for version, value in versions.items():
        url = f"{base}/api/v4/projects/{ids['project']}/packages/npm/{NAME}/-/{filename(version)}"
        fields = manifest(version)
        dist = value["dist"]
        sums = checksums(version)
        valid &= (all(value.get(k) == v for k, v in fields.items()) and dist["shasum"] == sums["shasum"]
                  and dist["tarball"] == url and dist.get("integrity", sums["integrity"]) == sums["integrity"])
        exact &= value.keys() == fields.keys() | {"dist"} and dist.keys() == {"shasum", "tarball"}
    return valid, True, exact


def valid(req, headers, raw, ids, base, modified=None):
    expected = req["expected"]
    if expected == 204:
        return not raw, None, None
    if req["name"] == "tarball" and expected < 400:
        ok = download(req, headers, raw, modified)
        return ok, ok if expected == 200 else None, None
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None, None
    if not isinstance(row, dict):
        return False, False, False if req["name"] == "metadata" else None
    if req["name"] == "tags":
        return row == req["tags"], strings(row), None
    if req["name"] == "publish":
        shape = (common.numeric(row.get("id")) and all(isinstance(row.get(k), str)
                 for k in ("name", "version", "status", "package_type")))
        temp = r"0\.0\.0-[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}"
        return (shape and row["name"] == NAME and row["package_type"] == "npm" and row["status"] == "processing"
                and re.fullmatch(temp, row["version"]) is not None), shape, None
    return metadata(req, row, ids, base)


def media_ok(req, headers):
    expected = req["expected"]
    media = "application/json"
    if expected in (204, 304):
        media = ""
    elif req["name"] == "tarball" and expected < 400:
        media = "application/octet-stream"
    return headers.get("content-type", "").split(";")[0] == media


def unexpected(headers):
    return sorted(headers.keys() & client.CONTRACT_HEADERS - {"content-type"})


def alternate(req, origin, token, ids, settled):
    # Every write is checked independently in the next scope as a Reporter.
    scope = {"project": "group", "group": "instance", "instance": "project"}[req["scope"]]
    reads = [item(name, scope, "reporter", "check", tags=req["tags"], count=req["count"])
             for name in ("tags", "metadata")]
    if req["name"] == "publish" and req["expected"] == 200:
        reads.append(item("tarball", "project", "reporter", "check", version=req["version"]))

    def check():
        ready = True
        for read in reads:
            status, headers, raw = exchange(origin, token, read, ids)
            ok, shape, _ = valid(read, headers, raw, ids, origin.base)
            ready &= status == 200 and media_ok(read, headers) and not unexpected(headers) and ok and shape
        return ready

    if req["step"] == "new" and settled:
        return wait(check)
    return check()


def project(req, status, media, headers, body, schema_ok, exact_ok, alternate_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    exact = req["name"] == "metadata" and req["expected"] == status == 200
    write = not req["id"].startswith("GET ")
    for key, needed, value in (("fields", exact, exact_ok), ("alternate", write, alternate_ok)):
        ledger.require(type(value) is bool if needed else value is None, "invalid npm comparison")
        if value is False:
            row["differences"].append(key)
    return dict(row, exact_ok=exact_ok, alternate_ok=alternate_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    restart = "started" in handles
    handles["started"] = True
    rows, snapshots, stamps = [], [], {}
    for req in requests(restart):
        modified = stamps.get(req.get("version")) if req["name"] == "tarball" else None
        status, headers, raw = exchange(origin, credentials[req["role"]], req, ids, modified)
        body, shape, exact = valid(req, headers, raw, ids, origin.base, modified)
        if req["name"] == "tarball" and status == req["expected"] == 200 and body:
            stamps[req["version"]] = headers["last-modified"]
        other = None
        if not req["id"].startswith("GET "):
            other = alternate(req, origin, credentials["reporter"], ids, status == req["expected"])
        if status != req["expected"]:
            shape = exact = None
        rows.append(project(req, status, media_ok(req, headers), unexpected(headers), body, shape, exact, other))
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))):]
