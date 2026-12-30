"""Private Composer publication, v1 provider digests, v2 metadata and source ZIPs."""

import base64
import http.client
import io
import re
import stat
import zipfile
import zlib
from functools import partial
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_client as client
import rest_npm as npm
import rest_protections as refs
import rest_snippet_notes as common

GROUP = "t02-composer"
PATH = GROUP + "/sample"
MODE = "single_engine_composer"
FIXTURE = "private-composer-project"
STATE = "branch-tags-and-provider-digests"
PUBLIC_SSH = "2222"
SSH = f"ssh://git@127.0.0.1:{PUBLIC_SSH}/{PATH}.git"
ROLES, MEMBERS = npm.ROLES, npm.MEMBERS
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
NAME, OTHER = "fixture/quartz", "fixture/ember"
TAGS = dict(low="v1.2.0", high="1.10.0", other="v2.0.0", denied="v9.9.9", invalid="v3.0.0")
PUBLISHED = ("low", "high", "other", "current")
VERSIONS = dict(low="1.2.0", high="1.10.0", other="2.0.0", current="dev-main")
PROJECT = "/projects/:id/packages/composer"
ROOT = "/group/:id/-/packages/composer"
OPERATIONS = dict(publish="POST " + PROJECT, index="GET " + ROOT + "/packages",
                  provider="GET " + ROOT + "/p/:sha", legacy="GET " + ROOT + "/*package_name",
                  metadata="GET " + ROOT + "/p2/*package_name", archive="GET " + PROJECT + "/archives/*package_name")
ROUTES = {route: "composer." + name for name, route in OPERATIONS.items()}
SCHEMAS = "spec/fixtures/api/schemas/public_api/v4/packages/composer/"
PINS = ledger.unique((path, sha) for sha, path in (
    ("387785988d0d0d545d4299f3df75efb03dea7f832b885a4299403485c6e3c2ce", "app/finders/concerns/packages/finder_helper.rb"),
    ("b7433280a68304506141617059bc8bcdeac4317e8cbe1bb288b29a0170dfb876", "app/finders/packages/composer/package_finder.rb"),
    ("1ba8dbafa75c0458493baf81b00b4d24c58fb4f68f09ff2871876d4904a43c89", "app/finders/packages/group_or_project_package_finder.rb"),
    ("b04f940d2389146d9364e9250fd95681c31d8324aa6f5cf5acecf9c90c523596", "app/models/packages/composer/metadatum.rb"),
    ("b7a31dda4355eaac02fab45d1b6375e8f9463dd57e5cf1b7bcef0c6ad6f834eb", "app/models/packages/composer/package.rb"),
    ("5b76499059d6da0a7afa1bd50b2eeaab0c8366408665019655338653ad3de796", "app/models/packages/composer/sti/package.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("6179774767c024bc063f92bca7fb34a8974685d8d150f6363650ae25914f5ce4", "app/models/repository.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("118d1d8d9b4eb37855f617eb600a87f096627b94455d4c56e1fde5a6d5a3bdd2", "app/presenters/packages/composer/packages_presenter.rb"),
    ("bcf50b3479413ea12fcaf8be3604558f23cc26bfb28cdff94138e8b5479f92b2", "app/services/packages/composer/composer_json_service.rb"),
    ("55f894f8cc67bb34ee4640b46a6c503e417d0def789198b096d1742ee8fa8e39", "app/services/packages/composer/create_package_service.rb"),
    ("6be4c9c07241a23326b93ab2faaab8c63a440b3ae7acc87c7f51badbccb9759e", "app/services/packages/composer/version_parser_service.rb"),
    ("204915c8bd479fd3a0b3089243908c4c11feaa99286fdba6eedcdf2c90e21eb8", "app/services/packages/create_package_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("05936ce1405863f683d78d6e9016882a4dd936ad5a0a33544d8dd138eb05eca0", "lib/api/composer_packages.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("054b8f3329bfe8849c4a766ffb29f0c3db19466eb60cf3180035e37b10e2a4bb", "lib/api/helpers/packages/basic_auth_helpers.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("2d30260176bbd4ac441bedfdf740e4709d89a483a2f04a418737399a16c7067c", "lib/api/helpers/packages_manager_clients_helpers.rb"),
    ("0b09dce853963826d4cfa2a012f088faa323c094a2ac709e3ba7206ddea36059", "lib/api/helpers/related_resources_helpers.rb"),
    ("b7585643aa26cc21713dbffc8edd97132a730c9f1df50aed0dacfdaa8a7cd02f", "lib/gitlab/composer/version_index.rb"),
    ("5c656715cdb0b74a37ef7e5cf4ee51074f55e494ab74ecd1e19ce01449c5881f", "lib/gitlab/git/repository.rb"),
    ("f5c36260ef81b711e2ef2cffc34fcde9d6a58e179b78d4ae0e102ea698b3ab93", "lib/gitlab/regex/packages.rb"),
    ("bcf86cad9b74a6f9999957d1a2912c1c9778564a2dc160050321cededade7abb", "lib/gitlab/repositories/archive_header_builder.rb"),
    ("b3b3f421b69ba846a5e215fa7ea4521c26d841adb9ce7d7cceff2a011123a0c1", "spec/fixtures/api/schemas/public_api/v4/packages/composer/index.json"),
    ("9b70cf889686f9508c77d682981c1095dcb222d9a981a23948afb65c14034de5", "spec/fixtures/api/schemas/public_api/v4/packages/composer/index_v2.json"),
    ("e5a21f5c4f3f28c0610fc9fac0addf0806d6cef1b4e395fdabb421b9a0b9bea0", "spec/fixtures/api/schemas/public_api/v4/packages/composer/package.json"),
    ("4ff9aa5c8d05d35972bc4cb63a17bca1a107c2148dab13bcafc21615d0380532", "spec/fixtures/api/schemas/public_api/v4/packages/composer/provider.json"),
    ("f15d12cb145265e0058c1fcd2589a317cd6e280a28970514eefc8f75430ce002", "spec/lib/gitlab/composer/version_index_spec.rb"),
    ("99dea8ff282112bd9f3246c8a50c58497619fde5abb0938ed0ffae186e2cbe53", "spec/presenters/packages/composer/packages_presenter_spec.rb"),
    ("b38dbae79122471646857ea3f710fc2d53ed9ffd8c9bd2509c2b4dd5f027f010", "spec/requests/api/composer_packages_spec.rb"),
    ("c46f9a2e089e29396943b2d47553c8ccf7566eb5a07730692aa17040bd44166d", "spec/services/packages/composer/composer_json_service_spec.rb"),
    ("c23efd9fb1d54ac36c87e63a800d770965128e7cb52af8b9383a321bc64e4f67", "spec/services/packages/composer/create_package_service_spec.rb"),
    ("2048f4a3d85439ddd24cda061c040834d0c3fb9d57b1ef8b9586b4566ea6784a", "spec/services/packages/composer/version_parser_service_spec.rb"),
    ("15a3c66af5123c2e0034cf59c3a8579ea0416b04967dbd4d059aa43318cf69e2", "spec/support/shared_examples/requests/api/composer_packages_shared_examples.rb"),
    ("ee3e48d68b6cdd50f5bcab0a6678c22cd5accb8f54566118759e7fa1efe37065", "workhorse/internal/git/archive.go"),
))


def check_ce(repo):
    schemas = {}
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed Composer source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[275].strip() == "mount ::API::ComposerPackages",
                           "missing CE Composer mount")
        if path.startswith(SCHEMAS):
            schemas[path.removeprefix(SCHEMAS).removesuffix(".json")] = ledger.decode(raw)
    ledger.require(schemas.keys() == {"index", "index_v2", "package", "provider"}, "missing Composer schema")
    return schemas


def conforms(value, rule):
    """Only the vocabulary in the four pinned CE schemas is accepted."""
    kind = rule["type"]
    if kind == "array":
        return isinstance(value, list) and all(conforms(v, rule["items"]) for v in value)
    if kind != "object":
        return type(value) is {"integer": int, "string": str}[kind]
    if not isinstance(value, dict) or not set(rule.get("required", ())) <= value.keys():
        return False
    props = rule.get("properties", {})
    for key, item in value.items():
        if "propertyNames" in rule and re.search(rule["propertyNames"]["pattern"], key) is None:
            return False
        checks = [props[key]] if key in props else []
        checks.extend(r for pattern, r in rule.get("patternProperties", {}).items() if re.search(pattern, key))
        if not checks and rule.get("additionalProperties") is False:
            return False
        if not all(conforms(item, r) for r in checks):
            return False
    return True


def package(key):
    return OTHER if key == "other" else NAME


def manifest(key):
    return dict(name=package(key), description="Local release " + key, type="library", license="MIT",
                require={"php": ">=8.2"})


def files(key):
    return {"composer.json": b"{\n" if key == "invalid" else ledger.encode(manifest(key)),
            "src/identity.txt": (key + "\n").encode(), "resource.bin": b"\0\xff" + key.encode()}


def fixture(root, git_ops):
    root.mkdir(mode=0o700)
    git = partial(git_ops._local, root, git_ops._environment(root))
    git("init", "--template=", "--object-format=sha1", "-b", "main")
    (root / "src").mkdir()
    shas = {}
    for key in (*TAGS, "current"):
        for name, data in files(key).items():
            (root / name).write_bytes(data)
        git("add", "--", *files(key))
        git("commit", "-m", f"Composer {key} [skip ci]")
        shas[key] = git("rev-parse", "HEAD").decode().strip()
    return shas


SHAS = {
    "low": "24a850321767c1aa12e178686997076a8e4944c1",
    "high": "5ccbb58683329a0c4f3eaa4b0dca44f4831ecd72",
    "other": "d505169ede8b72d07e08bbca65d7a934556dd949",
    "denied": "be31f2ec3707556f8298431b886a77cebe117855",
    "invalid": "d33bc59c1c53d3081bad7771e8556ca9f225d857",
    "current": "848445a7f4934db558e550e90648d0b33ef4d927",
}


def commit_refs():
    return {"refs/heads/main": SHAS["current"], **{"refs/tags/" + tag: SHAS[k] for k, tag in TAGS.items()}}


def seed(origin, owner, _handles, source, git_ops, remote):
    root = source.parent / "composer-git"
    ledger.require(fixture(root, git_ops) == SHAS, "changed Composer fixture")
    remote(origin, owner, root, "push", "--atomic", git_ops._remote(origin.base, PATH),
           *(sha + ":" + ref for ref, sha in commit_refs().items()))


def item(name, role, step, expected=200, *, key="high", count=len(PUBLISHED), v2=False, **opts):
    if expected >= 400 and "error" not in opts:
        opts["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found"}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, key=key, count=count,
                agent="Composer/2.8.0" if v2 or name == "metadata" else "Composer/1.10.27", **opts)


def writes():
    roles = ("owner", "developer", "maintainer", "owner")
    for count, (key, role) in enumerate(zip(PUBLISHED, roles, strict=True), 1):
        yield item("publish", role, key, 201, key=key, count=count)
    yield item("publish", "developer", "repeat", 201, key="current")
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        yield item("publish", role, "denied", status, key="denied")
    yield item("publish", "owner", "invalid", 422, key="invalid",
               error={"message": "Could not parse composer.json file. Invalid JSON."})
    for field in ("branch", "tag"):
        yield item("publish", "maintainer", "missing-" + field, 404, missing=field,
                   error={"message": f"404 {field.title()} Not Found"})


def reads():
    for role in ROLES:
        status = 200 if role in MEMBERS else 404 if role == "outsider" else 401
        yield item("index", role, "v1", status)
        yield item("index", role, "v2", status, v2=True)
        for name in ("provider", "legacy", "metadata", "archive"):
            yield item(name, role, "published", status)
    for name in ("legacy", "metadata", "archive"):
        yield item(name, "reporter", "other", key="other")
    for key in ("low", "current"):
        yield item("archive", "reporter", key, key=key)
    for key in ("denied", "invalid"):
        yield item("archive", "reporter", key, 404, key=key)
    yield item("archive", "reporter", "wrong-name", 404, key="other", selector=NAME)
    yield item("legacy", "developer", "missing-digest", 404, bare=True)
    yield item("metadata", "reporter", "absent", 404, selector="fixture/absent")


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def readbacks(req):
    # Check both private packages after creating the second one. A denied write
    # must leave even the corresponding Git commit inaccessible via the archive API.
    key, count = req["key"], req["count"]
    checks = [item("metadata", "reporter", "check", key="low", count=count)]
    if count >= 3:
        checks.append(item("metadata", "reporter", "second", key="other", count=count))
    checks.append(item("archive", "reporter", "check", 404 if key in ("invalid", "denied") else 200, key=key))
    return checks


def group_path(ids):
    return "/api/v4" + ROOT.replace(":id", str(ids["group"]))


def archive_path(project, name, key):
    return f"/api/v4/projects/{project}/packages/composer/archives/{name}.zip?sha={SHAS[key]}"


def target(req, ids, hashes):
    role, key, name = req["role"], req["key"], req["name"]
    project = quote(PATH, safe="") if role == "reporter" else str(ids["project"])
    selected = req.get("selector", package(key))
    if name == "archive":
        return "GET", archive_path(project, selected, key), None
    if name == "publish":
        fields = {"branch": "main"} if key == "current" else {"tag": TAGS[key]}
        if "missing" in req:
            fields = {req["missing"]: "missing"}
        return "POST", "/api/v4" + PROJECT.replace(":id", project), urlencode(fields)
    root = "/api/v4" + ROOT.replace(":id", GROUP) if role == "reporter" else group_path(ids)
    if name == "index":
        suffix = "packages"
    elif name == "legacy" and req.get("bare"):
        suffix = selected
    elif name == "metadata":
        suffix = "p2/" + selected
    else:
        # Only the validated digest crosses requests. Never follow server-provided URLs.
        sha = hashes.get((role, "provider" if name == "provider" else selected), "0" * 64)
        ledger.require(re.fullmatch("[0-9a-f]{64}", sha), "invalid advertised digest")
        suffix = "p/" + sha if name == "provider" else selected + "%24" + sha
    return "GET", root + "/" + suffix + ".json", None


def digest():
    plan = list(requests(False))
    checks = [readbacks(req) for req in writes()]
    wire = [target(req, dict(project=47, group=17), {}) for req in plan + [r for block in checks for r in block]]
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, SSH, USERS, commit_refs(), VERSIONS,
                                        plan, list(reads()), checks, wire]))


def exchange(origin, token, req, ids, hashes):
    method, path, data = target(req, ids, hashes)
    headers = {"User-Agent": req["agent"], "Accept": "*/*"}
    if token:
        local = (USERS[req["role"]] + ":" + token).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    if method == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        conn.request(method, path, data, headers)
        response = conn.getresponse()
        raw = response.read(client.BOUND + 1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete Composer response")
        names = client.CONTRACT_HEADERS | {"www-authenticate", "content-length", "x-checksum-sha256",
                                           "content-disposition"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def advertised(entry):
    if (isinstance(entry, dict) and entry.keys() == {"sha256"} and isinstance(entry["sha256"], str)
            and re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
        return entry["sha256"]
    return None


def index_body(req, row, ids, hashes):
    prefix = group_path(ids)
    expected = {"packages": [], "metadata-url": prefix + "/p2/%package%.json"}
    if req["step"] == "v2":
        return row == expected
    template = "p/%hash%.json"
    includes = row.get("provider-includes") if isinstance(row, dict) else None
    if (not isinstance(includes, dict) or len(includes) != 1
            or next(iter(includes)) not in (template, prefix + "/" + template)):
        return False
    sha = advertised(next(iter(includes.values())))
    if sha is None:
        return False
    hashes[req["role"], "provider"] = sha
    expected["provider-includes"] = {template: {"sha256": sha}}
    expected["providers-url"] = prefix + "/%package%$%hash%.json"
    return row == expected


def provider_body(req, row, hashes):
    if not isinstance(row, dict) or row.keys() != {"providers"}:
        return False
    providers = row["providers"]
    if not isinstance(providers, dict) or providers.keys() != {NAME, OTHER}:
        return False
    values = {(req["role"], key): advertised(entry) for key, entry in providers.items()}
    if None in values.values() or len(set(values.values())) != 2:
        return False
    hashes.update(values)
    return True


def version(key, uid, base, ids, source):
    sha = SHAS[key]
    url = base + archive_path(ids["project"], package(key), key)
    return dict(manifest(key), uid=uid, version=VERSIONS[key],
                dist=dict(type="zip", url=url, reference=sha, shasum=""),
                source=dict(type="git", url=source, reference=sha))


def versions_body(req, row, base, ids, uids):
    selected = package(req["key"])
    keys = [k for k in PUBLISHED[:req["count"]] if package(k) == selected]
    if (not isinstance(row, dict) or row.keys() != {"packages"} or not isinstance(row["packages"], dict)
            or row["packages"].keys() != {selected}):
        return False, False
    entries = row["packages"][selected]
    if not isinstance(entries, dict) or entries.keys() != {VERSIONS[k] for k in keys}:
        return False, False
    observed = uids.copy()
    private = True
    for key in keys:
        entry = entries[VERSIONS[key]]
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), dict):
            return False, False
        uid, source = entry.get("uid"), entry["source"].get("url")
        if (type(uid) is not int or uid < 1 or observed.setdefault(key, uid) != uid
                or len(set(observed.values())) != len(observed) or source not in (SSH, base + "/" + PATH + ".git")
                or ledger.encode(entry) != ledger.encode(version(key, uid, base, ids, source))):
            return False, False
        private &= source == SSH
    uids.update(observed)
    return True, private


def prefix(key):
    return f"sample-{SHAS[key]}-{SHAS[key]}"


def zip_body(key, raw):
    # Distinguish the Git tree from the CE archive layout. Never extract to disk.
    if len(raw) > client.BOUND or not raw.startswith(b"PK\x03\x04") or not raw.endswith(SHAS[key].encode()):
        return False, False
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            items = archive.infolist()
            if len(items) != 5 or archive.comment != SHAS[key].encode():
                return False, False
            parent = items[0].filename.split("/", 1)[0]
            if parent not in (prefix(key), "package-" + SHAS[key]):
                return False, False
            wanted = {parent + "/" + k: v for k, v in {"": b"", "src/": b"", **files(key)}.items()}
            for info in items:
                kind = stat.S_IFMT(info.external_attr >> 16)
                if (info.orig_filename != info.filename or info.filename not in wanted
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or kind not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG) or info.flag_bits & 1):
                    return False, False
                content = wanted.pop(info.filename)
                if info.file_size != len(content) or archive.read(info) != content:
                    return False, False
            return True, parent == prefix(key)
    except (zipfile.BadZipFile, RuntimeError, ValueError, EOFError, zlib.error):
        return False, False


def valid(req, fields, raw, ids, base, handles, hashes):
    name, key, role = req["name"], req["key"], req["role"]
    if req["expected"] == 200 and name == "archive":
        body, layout = zip_body(key, raw)
        checksum = ledger.digest(raw)
        integrity = (body and fields.get("content-length", str(len(raw))) == str(len(raw))
                     and fields.get("x-checksum-sha256", checksum) == checksum)
        return body, body, integrity, None, layout
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None, None, None, None
    if name == "publish":
        schema = isinstance(row, dict) and isinstance(row.get("message"), str)
        return row == {"message": "201 Created"}, schema, None, None, None
    schema = {"legacy": "package", "metadata": "package", "index": "index_v2" if req["step"] == "v2" else "index",
              "provider": "provider"}[name]
    shape = conforms(row, handles["schemas"][schema])
    integrity = source = None
    if name == "index":
        body = index_body(req, row, ids, hashes)
    elif name == "provider":
        body = provider_body(req, row, hashes)
        integrity = hashes.get((role, "provider")) == ledger.digest(raw)
    else:
        body, source = versions_body(req, row, base, ids, handles.setdefault("uids", {}))
        if name == "legacy":
            integrity = hashes.get((role, package(key))) == ledger.digest(raw)
    return body, shape, integrity, source, None


def project(req, status, media, headers, body, schema_ok, protocol_ok, alternate_ok, state_ok, integrity_ok,
            source_ok, layout_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    name = req["name"]
    write, read = name == "publish", req["expected"] == 200
    for key, value, active in (("protocol", protocol_ok, True), ("alternate", alternate_ok, write),
                               ("state", state_ok, write),
                               ("integrity", integrity_ok, read and name in ("provider", "legacy", "archive")),
                               ("source", source_ok, read and name in ("legacy", "metadata")),
                               ("layout", layout_ok, read and name == "archive")):
        ledger.require(type(value) is bool if active else value is None, "invalid Composer " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not alternate_ok or state_ok, "inconsistent Composer readback")
    ledger.require(body or not (source_ok or layout_ok or (name == "archive" and integrity_ok)),
                   "inconsistent Composer metadata")
    ledger.require(schema_ok is not False or not body, "inconsistent Composer entity comparison")
    return row


def observe(req, origin, credentials, ids, handles, hashes):
    name = req["name"]
    status, fields, raw = exchange(origin, credentials[req["role"]], req, ids, hashes)
    body, schema, integrity, source, layout = valid(req, fields, raw, ids, origin.base, handles, hashes)
    other = state = None
    if name == "publish":
        results = [observe(r, origin, credentials, ids, handles, hashes)[0] for r in readbacks(req)]
        other = all(not row["differences"] for row in results)
        # Keep a distinct state signal even if metadata transport or ZIP framing differs.
        state = all(not (set(row["differences"]) - {"source", "protocol", "layout", "content-type"})
                    for row in results)
    archive = name == "archive" and req["expected"] == 200
    disposition = f'attachment; filename="{prefix(req["key"])}.zip"' if archive else None
    media = fields.get("content-type", "").split(";")[0] == ("application/zip" if archive else "application/json")
    challenge = 'Basic realm="GitLab Packages Registry"' if req["expected"] == 401 else None
    protocol = fields.get("www-authenticate") == challenge and fields.get("content-disposition") == disposition
    row = project(req, status, media, npm.unexpected(fields), body,
                  schema if status == req["expected"] else None, protocol, other, state, integrity, source, layout)
    return row, [row, fields, ledger.digest(raw)]


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    rows, snapshots, hashes = [], [], {}
    ledger.require(refs.observe(read_refs, commit_refs())[0], "wrong Composer refs")
    for req in requests(handles.get("published", False)):
        row, snapshot = observe(req, origin, credentials, ids, handles, hashes)
        rows.append(row)
        if req["name"] != "publish":
            snapshots.append(snapshot)
    ledger.require(refs.observe(read_refs, commit_refs())[0], "changed Composer refs")
    handles["published"] = True
    return rows, snapshots
