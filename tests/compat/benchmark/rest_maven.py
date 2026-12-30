"""T02 private Maven repository, version and snapshot metadata, checksums and range reads."""

import base64
import hashlib
import http.client
import io
import re
import zipfile
from functools import lru_cache
from urllib.parse import quote
from xml.etree import ElementTree

import ledger
import rest
import rest_client as client
import rest_npm as npm
import rest_snippet_notes as common

GROUP = "t02-maven"
ARTIFACT = "sample"
PATH = GROUP + "/" + ARTIFACT
MODE = "single_engine_maven"
FIXTURE = "private-maven-project"
STATE = "releases-and-timestamped-snapshots"
ROLES, MEMBERS = npm.ROLES, npm.MEMBERS
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
ROOTS = {"project": "/projects/:id/packages/maven", "group": "/groups/:id/-/packages/maven",
         "instance": "/packages/maven"}
WILDCARD = "/*path/:file_name"
UPLOAD = "PUT " + ROOTS["project"] + WILDCARD
ROUTES = {UPLOAD: "maven.upload", "GET " + ROOTS["project"] + WILDCARD: "maven.download"}
PINS = ledger.unique((path, sha) for sha, path in (
    ("1ba8dbafa75c0458493baf81b00b4d24c58fb4f68f09ff2871876d4904a43c89", "app/finders/packages/group_or_project_package_finder.rb"),
    ("ba4c1ac779809383e49e56b587224ebcbd2810d48e7858553f822ddda5d61a16", "app/finders/packages/maven/package_finder.rb"),
    ("02c10b8a82815a017d839036b5fbce29de83cd25176eac9d0e920788eb2ba2fd", "app/finders/packages/package_file_finder.rb"),
    ("95cc8690749db858c1d7d9d2f5b5e5b3875e90a8b4d27bf2d7ee494b9764ed70", "app/models/namespace/package_setting.rb"),
    ("73f2baac3ae8827feb1114ecbc9edd8f7e49b9d972d6e1ed968c64aae481af40", "app/models/packages/maven/metadatum.rb"),
    ("61eb4349efd61e86cf9e7b2a94f298bed9b59fcf113e50d6140cd95da5cc0c38", "app/models/packages/maven/package.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("3607137748f5f428b1a3d0e8b45927b4e9a7d411b8ec44719f96066fa14c7b84", "app/models/packages/package_file.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("a28f67929ef69214f2e72ce99c4d6ec77404dde76b176173c5cb4bd44b56745d", "app/services/packages/create_package_file_service.rb"),
    ("204915c8bd479fd3a0b3089243908c4c11feaa99286fdba6eedcdf2c90e21eb8", "app/services/packages/create_package_service.rb"),
    ("b2d8d304a22ce1dba9b971ee354a045ef77fffa3e5fb0f5e38ca9cb751fa477f", "app/services/packages/maven/create_package_service.rb"),
    ("1e12ff4c8754374fe3c8fbd3df621f0cab20bb335406bfb44f6ad9a036a28597", "app/services/packages/maven/find_or_create_package_service.rb"),
    ("b4fe861997de7aa8f349b37041708fcc6910dd123ce522d30c871de930b5a1e3", "app/services/packages/maven/metadata.rb"),
    ("cf0409345c19385dafea2ac34e9a084c759b61389d89f6ec57943b43eac36708", "app/services/packages/maven/metadata/create_versions_xml_service.rb"),
    ("21c90c049ca53e5d0f596357e4a0cc549bca66343b699447be2b30a845432d57", "app/services/packages/maven/metadata/sync_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("363ac6ae02b8492001f5e1b41cc5bb689193e8ab4bdbef78c778b296297dcd9f", "config/feature_flags/development/maven_central_request_forwarding.yml"),
    ("eef999f29742d5914452f51031dacfe7694bd711d343baa23204e0d27d2c1266", "config/feature_flags/gitlab_com_derisk/maven_problem_details_errors.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("054b8f3329bfe8849c4a766ffb29f0c3db19466eb60cf3180035e37b10e2a4bb", "lib/api/helpers/packages/basic_auth_helpers.rb"),
    ("5cbfca9d1386ffc2574444f9f17a469060a5c96faaac8f917604d7b87238b05e", "lib/api/helpers/packages/dependency_proxy_helpers.rb"),
    ("23470c3908b2b943f5c872ed3393cd870d9b460862aa9b4811827cdc4e6ca917", "lib/api/helpers/packages/maven.rb"),
    ("90fecbc626ec7ee82e70bc942f1b52c56c5c9cd0d859c34d21849789a07d0a2f", "lib/api/helpers/packages/maven/api_error_formatter.rb"),
    ("30b5f5923e1e75bed40cfda696b49d39781a3bbc0c87d06fb7070d79303b79e4", "lib/api/helpers/packages/maven/basic_auth_helpers.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("46ec75c0cfaeb232f516a99cbbbf6afcdf05fb52e4c3eee80bcd3ec38ff2b489", "lib/api/maven_packages.rb"),
    ("f5c36260ef81b711e2ef2cffc34fcde9d6a58e179b78d4ae0e102ea698b3ab93", "lib/gitlab/regex/packages.rb"),
    ("12afe889c31c97c21925d055bebdb48e019b41c0e1c34a3d4f7fbb5b37aec176", "spec/lib/api/helpers/packages/maven/api_error_formatter_spec.rb"),
    ("01037195b097d87465b3c3f0d1521918c7c64ab6b80220ae0ac0621e6616d402", "spec/lib/api/helpers/packages/maven_spec.rb"),
    ("744052884d7dfb0c1866f00da09e41aa08bdf5a0b57c7047f1efa10c6eff3f11", "spec/requests/api/maven_packages_spec.rb"),
    ("c6ed8c03fffc9eb44f8c5993281eb45f96787064c8294b76ab155c15679a7a12", "spec/services/packages/maven/find_or_create_package_service_spec.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE Maven source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[331].strip() == "mount ::API::MavenPackages",
                           "missing CE Maven mount")
        if path.endswith(".yml") and "feature_flags" in path:
            ledger.require(b"default_enabled: false" in raw, "changed Maven defaults")


LOW, RELEASE, SNAPSHOT = "1.2.0", "1.10.0", "2.0-SNAPSHOT"
VERSIONS = {"low": LOW, "first": RELEASE, "release": RELEASE, "one": SNAPSHOT, "two": SNAPSHOT}
BUILDS = {"one": ("20260405.123456", 1), "two": ("20260406.130000", 2)}
ROOT_VERSIONS = {"low": (LOW,), "release": (LOW, RELEASE), "two": (LOW, RELEASE, SNAPSHOT)}
PARTS = ("jar", "pom", "sources")
MANIFEST = "maven-metadata.xml"
POM_NS = "http://maven.apache.org/POM/4.0.0"


def checksum(raw, algorithm):
    return hashlib.new(algorithm, raw, usedforsecurity=False).hexdigest().encode()


def build(key):
    if key in BUILDS:
        stamp, number = BUILDS[key]
        return SNAPSHOT.removesuffix("SNAPSHOT") + f"{stamp}-{number}"
    return VERSIONS[key]


def coordinates(key, part):
    base, _, suffix = part.partition(".")
    folder = PATH if base == "root" else PATH + "/" + VERSIONS[key]
    if base in ("root", "snapshot"):
        name = MANIFEST
    else:
        tail = {"jar": ".jar", "sources": "-sources.jar", "pom": ".pom"}[base]
        name = ARTIFACT + "-" + build(key) + tail
    return folder, name + ("." + suffix if suffix else "")


def pom(key):
    return (f'<project xmlns="{POM_NS}"><modelVersion>4.0.0</modelVersion>'
            f'<groupId>{GROUP}</groupId><artifactId>{ARTIFACT}</artifactId>'
            f'<version>{VERSIONS[key]}</version><packaging>jar</packaging></project>\n').encode()


def members(key, part):
    directory = "META-INF/maven/" + PATH + "/"
    data = {"META-INF/MANIFEST.MF": (f"Manifest-Version: 1.0\r\nImplementation-Version: {build(key)}\r\n\r\n").encode(),
            directory + "pom.xml": pom(key),
            directory + "pom.properties": (f"groupId={GROUP}\nartifactId={ARTIFACT}\nversion={VERSIONS[key]}\n").encode()}
    if part == "sources":
        data["src/notes.txt"] = ("Source fixture " + key + "\n").encode()
    else:
        data["data/identity.bin"] = b"\0\xff" + key.encode() + bytes(range(256))
    return data


def jar(key, part):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for path, raw in members(key, part).items():
            entry = zipfile.ZipInfo(path, date_time=(2026, 4, 5, 12, 34, 56))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, raw)
    return data.getvalue()


def metadata(key, part):
    stamp = BUILDS[key][0].replace(".", "") if key in BUILDS else "20260401000000"
    start = f"<metadata><groupId>{GROUP}</groupId><artifactId>{ARTIFACT}</artifactId>"
    if part == "root":
        versions = ROOT_VERSIONS[key]
        published = "".join(f"<version>{v}</version>" for v in versions)
        stable = LOW if key == "low" else RELEASE
        body = (f"<versioning><latest>{versions[-1]}</latest><release>{stable}</release>"
                f"<versions>{published}</versions><lastUpdated>{stamp}</lastUpdated>")
    else:
        moment, number = BUILDS[key]
        entries = []
        for ext in PARTS:
            classifier = "<classifier>sources</classifier>" if ext == "sources" else ""
            extension = "jar" if ext == "sources" else ext
            entries.append(f"<snapshotVersion>{classifier}<extension>{extension}</extension>"
                           f"<value>{build(key)}</value><updated>{stamp}</updated></snapshotVersion>")
        body = (f"<version>{SNAPSHOT}</version><versioning><snapshot><timestamp>{moment}</timestamp>"
                f"<buildNumber>{number}</buildNumber></snapshot><lastUpdated>{stamp}</lastUpdated>"
                f"<snapshotVersions>{''.join(entries)}</snapshotVersions>")
    return (start + body + "</versioning></metadata>\n").encode()


@lru_cache(maxsize=40)
def content(key, part):
    base, _, suffix = part.partition(".")
    if suffix:
        ledger.require(suffix in ("sha256", "sha512"), "unexpected stored checksum")
        return checksum(content(key, base), suffix)
    if part in ("root", "snapshot"):
        return metadata(key, part)
    if part == "pom":
        return pom(key)
    ledger.require(part in ("jar", "sources"), "unknown Maven file")
    return jar(key, part)


def resolution(key, part, raw):
    """Derive local artifact selections from the exact, bounded fixture document."""
    if part not in ("root", "snapshot") or raw != metadata(key, part):
        return None
    doc = ElementTree.fromstring(raw)
    if doc.findtext("groupId") != GROUP or doc.findtext("artifactId") != ARTIFACT:
        return None
    versioning = doc.find("versioning")
    if part == "root":
        versions = tuple(node.text for node in versioning.findall("versions/version"))
        stable, latest = versioning.findtext("release"), versioning.findtext("latest")
        if versions != ROOT_VERSIONS[key] or latest != versions[-1] or stable not in (LOW, RELEASE):
            return None
        selected = "low" if stable == LOW else "release"
        result = [(selected, ext) for ext in PARTS]
        if latest == SNAPSHOT:
            result.append((key, "snapshot"))
        return result
    if doc.findtext("version") != SNAPSHOT:
        return None
    stamp = versioning.findtext("snapshot/timestamp")
    number = versioning.findtext("snapshot/buildNumber")
    target = SNAPSHOT.removesuffix("SNAPSHOT") + f"{stamp}-{number}"
    if target != build(key):
        return None
    result = []
    for node in versioning.findall("snapshotVersions/snapshotVersion"):
        kind = node.findtext("extension"), node.findtext("classifier")
        selected = {("jar", None): "jar", ("jar", "sources"): "sources", ("pom", None): "pom"}.get(kind)
        if selected is None or node.findtext("value") != target or node.findtext("updated") != stamp.replace(".", ""):
            return None
        result.append((key, selected))
    return result if result == [(key, ext) for ext in PARTS] else None


def error(message):
    return dict(error=message, message=message)


def item(role, step, key, part, expected=200, *, write=False, scope="project", algorithm=None, **opts):
    if expected >= 400 and "error" not in opts:
        opts["error"] = error({401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found",
                               409: "409 Conflict"}[expected])
    return dict(id=UPLOAD if write else "GET " + ROOTS[scope] + WILDCARD, role=role, step=step,
                key=key, part=part, expected=expected, scope=scope, algorithm=algorithm, **opts)


def publish(role, step, key, part="jar", status=200, **opts):
    return item(role, step, key, part, status, write=True, **opts)


def writes():
    for key in ("low", "release", "one", "two"):
        if key == "release":
            yield publish("maintainer", "original", "first")
        for role, part in zip(("developer", "maintainer", "owner"), PARTS, strict=True):
            yield publish(role, key + "-" + part, key, part)
        if key == "release":
            yield publish("developer", "retry", key)
        if key in BUILDS:
            yield publish("maintainer", key + "-metadata", key, "snapshot")
        if key in ROOT_VERSIONS:
            yield publish("owner", key + "-versions", key, "root")
    for part in ("jar.sha256", "jar.sha512", "root.sha256", "snapshot.sha512"):
        key = "release" if part.startswith("jar") else "two"
        yield publish("developer", "stored-" + part, key, part)
    for part in ("jar", "pom", "jar.sha256", "snapshot", "root"):
        key = "two" if part in ("root", "snapshot") else "release"
        yield publish("developer", part + "-sha1", key, part, 204, algorithm="sha1")
        yield publish("maintainer", part + "-md5", key, part, algorithm="md5")
    yield publish("owner", "stale-sha1", "release", status=409, algorithm="sha1", stale=True)
    yield publish("developer", "newline", "release", status=409, algorithm="sha1", newline=True)
    yield publish("maintainer", "stale-md5", "release", algorithm="md5", stale=True)
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        yield publish(role, "replace", "release", status=status, stale=True)


def ranges():
    size = len(content("release", "jar"))
    return [(0, 72), (73, size - 36), (size - 35, size - 1)]


def reads(scope="project"):
    for role in ROLES:
        status = 200 if role in MEMBERS else 401 if role == "anonymous" else 403 if scope == "instance" else 404
        for part in ("jar", "pom", "sources", "jar.sha256", "jar.sha512"):
            yield item(role, "release-" + part, "release", part, status, scope=scope)
        for algorithm in ("sha1", "md5"):
            yield item(role, "virtual-" + algorithm, "release", "jar", status, scope=scope, algorithm=algorithm)
        yield item(role, "snapshot", "two", "snapshot", status, scope=scope)
        yield item(role, "current", "two", "jar", status, scope=scope)
        if scope != "instance":
            yield item(role, "root", "two", "root", status, scope=scope)
        if scope == "project":
            yield item(role, "if-present", "release", "jar", 304 if status == 200 else status, tag="*")
    for key, parts in (("low", PARTS), ("one", PARTS), ("two", ("sources", "pom", "snapshot.sha512"))):
        for part in parts:
            yield item("reporter", key + "-" + part, key, part, scope=scope)
    if scope != "instance":
        yield item("reporter", "root-sha256", "two", "root.sha256", scope=scope)
    if scope == "project":
        for i, (first, last) in enumerate(ranges()):
            yield item("reporter", f"chunk-{i}", "release", "jar", 206, start=first, end=last)
        yield item("reporter", "different-tag", "release", "jar", tag='"prior"')
        yield item("reporter", "unknown-path", "release", "jar", 404, missing=True,
                   error=error("404 Project Not Found"))
        yield item("reporter", "absent", "two", "jar", 404, absent=True, error=error("404 Package Not Found"))
        yield item("reporter", "wrong-version", "low", "pom", 404, absent=True,
                   error=error("404 Package Not Found"))


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def readbacks(req):
    return [item("reporter", "check", req["key"], req["part"], algorithm=algo)
            for algo in (None, "sha1", "md5")]


def target(req, ids):
    scope = req["scope"]
    prefix = ROOTS[scope]
    if scope != "instance":
        entity = PATH if scope == "project" else GROUP
        identity = quote(entity, safe="") if req["role"] == "reporter" else str(ids[scope])
        prefix = prefix.replace(":id", identity)
    folder, name = coordinates(req["key"], req["part"])
    if req.get("missing"):
        folder, name = PATH + "/9.0.0", ARTIFACT + "-9.0.0.jar"
    if req.get("absent"):
        name = coordinates("release", req["part"])[1]
    if req["algorithm"]:
        name += "." + req["algorithm"]
    return req["id"].split()[0], f"/api/v4{prefix}/{folder}/{name}"


def payload(req):
    if req["id"] != UPLOAD:
        return None
    raw = content("first" if req.get("stale") else req["key"], req["part"])
    if req["algorithm"]:
        raw = checksum(raw, req["algorithm"])
    return raw + b"\n" if req.get("newline") else raw


def digest_plan(routes, plan, replay):
    checks = [readbacks(req) for req in plan if req["id"] == UPLOAD]
    wire = []
    for req in plan + [r for batch in checks for r in batch]:
        raw = payload(req)
        wire.append([*target(req, dict(project=47, group=17)), None if raw is None else ledger.digest(raw)])
    return ledger.digest(ledger.encode([PINS, routes, PATH, USERS, VERSIONS, BUILDS, plan, replay, checks, wire]))


def digest():
    return digest_plan(ROUTES, list(requests(False)), list(reads()))


def exchange(origin, token, req, ids):
    method, path = target(req, ids)
    headers = {"Accept": "*/*"}
    if token:
        local = (USERS[req["role"]] + ":" + token).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    if method == "PUT":
        headers["Content-Type"] = "application/octet-stream"
    if "tag" in req:
        headers["If-None-Match"] = req["tag"]
    if "start" in req:
        headers["Range"] = f'bytes={req["start"]}-{req["end"]}'
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        conn.request(method, path, payload(req), headers)
        response = conn.getresponse()
        raw = response.read(client.BOUND + 1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete Maven response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-disposition", "last-modified", "accept-ranges",
                                           "content-range", "x-checksum-sha1", "x-checksum-md5", "www-authenticate"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def valid(req, raw):
    if "error" in req:
        try:
            return ledger.decode(raw) == req["error"]
        except (ValueError, RecursionError):
            return False
    if req["expected"] == 304:
        return not raw
    if req["id"] == UPLOAD:
        return raw == b"" if req["algorithm"] else raw.strip(b" \t\r\n") == b"null"
    data = content(req["key"], req["part"])
    if req["algorithm"]:
        return raw == checksum(data, req["algorithm"])
    if "start" in req:
        return raw == data[req["start"]:req["end"] + 1]
    return raw == data


def shape(req, raw, body):
    # Only open XML or ZIP bytes already matched to the small local fixture.
    if not body or req["id"] == UPLOAD:
        return body
    key, part = req["key"], req["part"]
    algorithm = req["algorithm"] or part.partition(".")[2]
    if algorithm:
        width = 2 * hashlib.new(algorithm, usedforsecurity=False).digest_size
        return len(raw) == width and re.fullmatch(b"[a-f0-9]+", raw) is not None
    if part in ("root", "snapshot"):
        return resolution(key, part, raw) is not None
    if part == "pom":
        root = ElementTree.fromstring(raw)
        return (root.tag == f"{{{POM_NS}}}project" and
                [root.findtext(f"{{{POM_NS}}}{field}") for field in
                 ("modelVersion", "groupId", "artifactId", "version", "packaging")]
                == ["4.0.0", GROUP, ARTIFACT, VERSIONS[key], "jar"])
    files = members(key, part)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return archive.namelist() == list(files) and all(archive.read(path) == data for path, data in files.items())


def media(req):
    if req["expected"] in (204, 304):
        return ""
    if req["algorithm"] and req["expected"] in (200, 409):
        return "text/plain"
    if req["id"] == UPLOAD or req["expected"] >= 400:
        return "application/json"
    return "application/octet-stream"


def protocol(req, fields):
    challenge = 'Basic realm="GitLab Packages Registry"' if req["expected"] == 401 else None
    if fields.get("www-authenticate") != challenge:
        return False
    if req["expected"] not in (200, 206, 304) or req["id"] == UPLOAD:
        return True
    if req["algorithm"]:
        length = len(checksum(content(req["key"], req["part"]), req["algorithm"]))
        return (fields.get("content-length") == str(length)
                and not {"x-checksum-sha1", "x-checksum-md5", "content-range"} & fields.keys())
    key, part = req["key"], req["part"]
    raw = content(key, part)
    length, span = len(raw), None
    if "start" in req:
        first, last = req["start"], req["end"]
        length = last - first + 1
        span = f"bytes {first}-{last}/{len(raw)}"
    name = re.escape(coordinates(key, part)[1])
    if req["expected"] == 304:
        if fields.get("content-length") not in (None, str(length)):
            return False
    elif fields.get("content-length") != str(length) or fields.get("accept-ranges") != "bytes":
        return False
    return (fields.get("content-range") == span and npm.http_date(fields.get("last-modified"))
            and fields.get("x-checksum-sha1") == checksum(raw, "sha1").decode()
            and fields.get("x-checksum-md5") == checksum(raw, "md5").decode()
            and re.fullmatch(rf"""attachment; filename="{name}"(?:; filename\*=UTF-8''{name})?""",
                             fields.get("content-disposition", "")) is not None)


def is_metadata(req):
    return req["expected"] == 200 and req["part"] in ("root", "snapshot") and req["algorithm"] is None


def project(req, status, media_ok, headers, body, schema_ok, protocol_ok, alternate_ok, resolution_ok, assembly_ok):
    row = common.project(req, status, media_ok, headers, body, schema_ok)
    write = req["id"] == UPLOAD
    for key, value, active in (("protocol", protocol_ok, True), ("alternate", alternate_ok, write),
                               ("resolution", resolution_ok, is_metadata(req)),
                               ("assembly", assembly_ok, req["step"] == "chunk-2")):
        ledger.require(type(value) is bool if active else value is None, "invalid Maven " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not schema_ok or body, "inconsistent Maven file")
    ledger.require(not alternate_ok or resolution_ok is not False, "inconsistent Maven readback")
    ledger.require(write or not resolution_ok or (body and schema_ok), "unreadable Maven metadata")
    ledger.require(not assembly_ok or (body and protocol_ok and media_ok and not headers and status == 206),
                   "invalid reconstructed JAR")
    return row


def check_assembly(rows):
    parts = [r for r in rows if r["step"].startswith("chunk-")]
    expected = [f"chunk-{i}" for i in range(len(ranges()))]
    ledger.require([r["step"] for r in parts] == expected, "missing Maven range")
    complete = all(not (set(r["differences"]) - {"assembly"}) for r in parts)
    ledger.require(parts[-1]["assembly_ok"] is complete, "inconsistent Maven reconstruction")


def observe(req, origin, credentials, ids, chunks):
    status, fields, raw = exchange(origin, credentials[req["role"]], req, ids)
    body, wire = valid(req, raw), protocol(req, fields)
    schema = shape(req, raw, body) if status == req["expected"] == 200 else None
    media_ok = fields.get("content-type", "").split(";")[0] == media(req)
    headers = npm.unexpected(fields)
    alternate = resolved = assembled = None
    if req["id"] == UPLOAD:
        replies = [observe(r, origin, credentials, ids, chunks)[0] for r in readbacks(req)]
        alternate = all(not row["differences"] for row in replies)
        if is_metadata(req):
            resolved = replies[0]["resolution_ok"]
    elif is_metadata(req):
        selected = resolution(req["key"], req["part"], raw) if status == 200 else None
        replies = []
        for key, part in selected or ():
            child = item(req["role"], "resolve", key, part, scope=req["scope"])
            replies.append(observe(child, origin, credentials, ids, chunks)[0])
        resolved = bool(replies) and all(not row["differences"] for row in replies)
    if "start" in req:
        ok = status == 206 and body and wire and media_ok and not headers
        chunks.append(raw if ok else b"")
        if req["step"] == "chunk-2":
            assembled = len(chunks) == 3 and b"".join(chunks) == content("release", "jar")
    row = project(req, status, media_ok, headers, body, schema, wire, alternate, resolved, assembled)
    return row, [row, fields, ledger.digest(raw)]


def run(plan, origin, credentials, ids):
    rows, snapshots, chunks = [], [], []
    for req in plan:
        row, snapshot = observe(req, origin, credentials, ids, chunks)
        rows.append(row)
        if req["id"] != UPLOAD:
            snapshots.append(snapshot)
    return rows, snapshots


def read(origin, credentials, _commit, _pid, *, ids, handles):
    result = run(requests(handles.get("published", False)), origin, credentials, ids)
    handles["published"] = True
    return result
