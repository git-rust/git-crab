"""Private PyPI publication, HTML/JSON simple indexes and wheel downloads."""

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

GROUP = "t02-pypi"
PATH = GROUP + "/sample"
MODE = "single_engine_pypi"
FIXTURE = "private-pypi-project"
STATE = "wheels-build-tags-and-prereleases"
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
ROLES = npm.ROLES
MEMBERS = npm.MEMBERS
NAME, OTHER = "Quartz._Tools", "Atlas-Client"
# Two builds of one release have different interpreter constraints.
FILES = {
    "low": (NAME, "1.2.0", "", ">=3.9"),
    "stable": (NAME, "1.10.0", "", ">=3.10,<4"),
    "build": (NAME, "1.10.0", "1", ">=3.99"),
    "preview": (NAME, "2.0.0rc1", "", ">=3.11"),
    "other": (OTHER, "1.0.0", "", ""),
    "denied": (NAME, "3.0.0", "", ">=3.9"),
    "invalid": (NAME, "4.0.0", "", ">=3.9"),
}
PUBLISHED = ("low", "stable", "build", "preview", "other")
HTML = "text/html"
JSON = "application/vnd.pypi.simple.v1+json"
LATEST = "application/vnd.pypi.simple.latest+json"
MIXED = "text/html, " + JSON + ";q=0.9, */*"
PROJECT = "/projects/:id/packages/pypi"
GROUP_ROOT = "/groups/:id/-/packages/pypi"
READS = dict(index="/simple", versions="/simple/*package_name", file="/files/:sha256/*file_identifier")
OPERATIONS = {"publish": "POST " + PROJECT, **{key: "GET " + PROJECT + path for key, path in READS.items()}}
ROUTES = {route: "pypi." + name for name, route in OPERATIONS.items()}
BOUNDARY = "T02-Pypi-Distribution"
PINS = ledger.unique((path, sha) for sha, path in (
    ("387785988d0d0d545d4299f3df75efb03dea7f832b885a4299403485c6e3c2ce", "app/finders/concerns/packages/finder_helper.rb"),
    ("1ba8dbafa75c0458493baf81b00b4d24c58fb4f68f09ff2871876d4904a43c89", "app/finders/packages/group_or_project_package_finder.rb"),
    ("02c10b8a82815a017d839036b5fbce29de83cd25176eac9d0e920788eb2ba2fd", "app/finders/packages/package_file_finder.rb"),
    ("a618931d489cf7d443b1c64ff4143d3d89989828b8502f83c42dfaf27489bb0f", "app/finders/packages/pypi/package_finder.rb"),
    ("3d7f602086fee9eeca6c4b7155823f6293e82ef5532425d1733fbe5ac80c51c4", "app/finders/packages/pypi/packages_finder.rb"),
    ("95cc8690749db858c1d7d9d2f5b5e5b3875e90a8b4d27bf2d7ee494b9764ed70", "app/models/namespace/package_setting.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("3607137748f5f428b1a3d0e8b45927b4e9a7d411b8ec44719f96066fa14c7b84", "app/models/packages/package_file.rb"),
    ("68a3c6ff9b1134a2f66b53a9cfaedd7aa0ff5d1db738c138f007c432ea5ab138", "app/models/packages/pypi/file_metadatum.rb"),
    ("451a897c244ed50c910017ca9057f4f29e9b23b9a2c9dce12601d11c8003e39c", "app/models/packages/pypi/metadatum.rb"),
    ("24ef38852001eb613367ffa44030662ef730790fdffbc1dedf94d8b41a00d726", "app/models/packages/pypi/package.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("6a721371499031bd51277dac9f3da740b5b6f8f6800afcdab14798a7740634ef", "app/presenters/packages/pypi/simple_index_json_presenter.rb"),
    ("060b308773d822ef7f8516ff21e760fa14e2a01a56085c0f916abc01088f0e82", "app/presenters/packages/pypi/simple_index_presenter.rb"),
    ("09ebb62f7da51a34fda8fa5e53bb71536be04e04eede170eb6bd5820b4f7289b", "app/presenters/packages/pypi/simple_package_versions_json_presenter.rb"),
    ("45d57be51b7c0e8c0839e810faf2b5bb067e5c528a6beb900208261a842a7c5e", "app/presenters/packages/pypi/simple_package_versions_presenter.rb"),
    ("3cc54c655e1c5b14a4545ed6471d52f1f33498c77e8d6c9faed37cde89af1840", "app/presenters/packages/pypi/simple_presenter_base.rb"),
    ("a28f67929ef69214f2e72ce99c4d6ec77404dde76b176173c5cb4bd44b56745d", "app/services/packages/create_package_file_service.rb"),
    ("204915c8bd479fd3a0b3089243908c4c11feaa99286fdba6eedcdf2c90e21eb8", "app/services/packages/create_package_service.rb"),
    ("01e379cf4e8479074a59a0565d78766fa96f1279f56e291a569e001b9ef638f8", "app/services/packages/pypi/create_package_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("054b8f3329bfe8849c4a766ffb29f0c3db19466eb60cf3180035e37b10e2a4bb", "lib/api/helpers/packages/basic_auth_helpers.rb"),
    ("5cbfca9d1386ffc2574444f9f17a469060a5c96faaac8f917604d7b87238b05e", "lib/api/helpers/packages/dependency_proxy_helpers.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("2d30260176bbd4ac441bedfdf740e4709d89a483a2f04a418737399a16c7067c", "lib/api/helpers/packages_manager_clients_helpers.rb"),
    ("0b09dce853963826d4cfa2a012f088faa323c094a2ac709e3ba7206ddea36059", "lib/api/helpers/related_resources_helpers.rb"),
    ("44a541a5ae721ab4a8866d58532e01559f406449f35f4999a2ba7f64c04d5f25", "lib/api/pypi_packages.rb"),
    ("f5c36260ef81b711e2ef2cffc34fcde9d6a58e179b78d4ae0e102ea698b3ab93", "lib/gitlab/regex/packages.rb"),
    ("53f87b061a0e240fbf81c0ad992aa861f8eb4b719496d4ec1dd9453d406ffdd1", "spec/presenters/packages/pypi/simple_index_json_presenter_spec.rb"),
    ("53738b3e752191590ee8e237c7fa85d247de25ecfcfdb9af9a844186ea1a4c5d", "spec/presenters/packages/pypi/simple_index_presenter_spec.rb"),
    ("9eb5e11d5b9371176211eadeeacb6cbe7f1e3d63c9b282bbcf687bf391cd149a", "spec/presenters/packages/pypi/simple_package_versions_json_presenter_spec.rb"),
    ("e374ecbc40427fffa073315051cfb1dee4d1445a10964db3e8fd0d19d0f1da2e", "spec/presenters/packages/pypi/simple_package_versions_presenter_spec.rb"),
    ("f1f30cafeac617792a831b316c46f3c995e74033baf0d1dddb267af2788bc7f9", "spec/requests/api/pypi_packages_spec.rb"),
    ("ab1d91f6a27681dec525098f9b5658337a7fb29c6357732baceee4009a63c276", "spec/services/packages/pypi/create_package_service_spec.rb"),
    ("33aa9553582a5cdabca6713144a18c845dc095353951d46ac00daf788829f1b3", "spec/support/shared_examples/requests/api/pypi_packages_shared_examples.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed PyPI source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[373].strip() == "mount ::API::PypiPackages",
                           "missing CE PyPI mount")


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def filename(key):
    package, version, tag, _ = FILES[key]
    name = normalize(package).replace("-", "_")
    return f"{name}-{version}" + ("-" + tag if tag else "") + "-py3-none-any.whl"


@lru_cache(maxsize=10)
def wheel(key, variant=""):
    package, version, build, requires = FILES[key]
    name = normalize(package).replace("-", "_")
    directory = f"{name}-{version}.dist-info/"
    meta = f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n"
    if requires:
        meta += f"Requires-Python: {requires}\n"
    tags = "Wheel-Version: 1.0\nGenerator: T02\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    if build:
        tags += f"Build: {build}\n"
    members = {name + "/identity.txt": f"{key}:{variant}\n", directory + "METADATA": meta + "\n",
               directory + "WHEEL": tags + "\n"}
    out, lines = io.BytesIO(), []
    for path, text in members.items():
        data = text.encode()
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        lines.append(f"{path},sha256={digest},{len(data)}\n")
    members[directory + "RECORD"] = "".join(lines) + directory + "RECORD,,\n"
    with zipfile.ZipFile(out, "w") as archive:
        for path, value in members.items():
            entry = zipfile.ZipInfo(path, date_time=(2026, 1, 2, 0, 0, 0))
            entry.create_system = 3
            archive.writestr(entry, value.encode())
    return out.getvalue()


def multipart(req):
    key = req["key"]
    name, version, _, requires = FILES[key]
    data = wheel(key, req.get("variant", ""))
    digest = "a" * 63 + "%" if key == "invalid" else ledger.digest(data)
    fields = {":action": "file_upload", "protocol_version": "1", "name": name, "version": version,
              "metadata_version": "2.1", "filetype": "bdist_wheel", "pyversion": "py3", "sha256_digest": digest}
    if requires:
        fields["requires_python"] = requires
    boundary = f"--{BOUNDARY}\r\nContent-Disposition: form-data; "
    prefix = "".join(f'{boundary}name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    prefix += f'{boundary}name="content"; filename="{filename(key)}"\r\nContent-Type: application/octet-stream\r\n\r\n'
    return prefix.encode() + data + f"\r\n--{BOUNDARY}--\r\n".encode()


def item(name, role, step, expected=200, *, key="stable", count=len(PUBLISHED), accept="*/*", group=False, **opts):
    route = OPERATIONS[name]
    if group:
        ledger.require(name in READS, "unexpected PyPI group write")
        route = route.replace(PROJECT, GROUP_ROOT)
    if expected >= 400 and "error" not in opts:
        opts["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found"}[expected]}
    return dict(id=route, name=name, role=role, step=step, expected=expected, key=key, count=count,
                accept=accept, group=group, **opts)


def writes():
    roles = ("owner", "developer", "maintainer", "developer", "owner")
    for count, (key, role) in enumerate(zip(PUBLISHED, roles, strict=True), 1):
        yield item("publish", role, key, 201, key=key, count=count)
    duplicate = {"message": "400 Bad request - Validation failed: File name has already been taken"}
    yield item("publish", "developer", "repeat", 400, error=duplicate)
    yield item("publish", "maintainer", "replace", 400, error=duplicate, variant="replacement")
    yield item("publish", "owner", "bad-digest", 400, key="invalid", error={"error": "sha256_digest is invalid"})
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        yield item("publish", role, "denied", status, key="denied")


def reads(group=False):
    for role in ROLES:
        for name in ("index", "versions"):
            for step, accept in (("html", HTML), ("json", JSON)):
                if role in MEMBERS:
                    yield item(name, role, step, group=group, accept=accept)
                else:
                    yield item(name, role, step, 404 if role == "outsider" else 401, group=group, accept=accept)
        if role in MEMBERS:
            yield item("file", role, "visible", group=group, conditional=role == "reporter")
        else:
            yield item("file", role, "denied", 404 if role == "outsider" else 401, group=group)
    for name in ("index", "versions"):
        for step, accept in (("latest", LATEST), ("mixed", MIXED), ("default", "*/*")):
            yield item(name, "reporter", step, group=group, accept=accept, slash=True)
    yield item("versions", "reporter", "case", group=group, upper=True, accept=JSON)
    for step, accept in (("other", HTML), ("another", JSON)):
        yield item("versions", "reporter", step, group=group, key="other", accept=accept)
    for key in PUBLISHED:
        yield item("file", "reporter", key, group=group, key=key)
    yield item("file", "reporter", "range", 206, group=group, range="bytes=-23")
    absent = {"message": "404 Not found"}
    for key in ("denied", "invalid"):
        yield item("file", "reporter", "missing-" + key, 404, key=key, group=group, error=absent)
    yield item("file", "reporter", "wrong-hash", 404, group=group, hash_of="low", error=absent)
    yield item("file", "reporter", "wrong-name", 404, group=group, name_of="other", error=absent)


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def readbacks(req):
    key = req["key"]
    checks = [item("versions", "reporter", "check", key=key, accept=JSON, count=req["count"])]
    if key in PUBLISHED:
        checks.append(item("file", "reporter", "check", key=key))
    else:
        checks.append(item("file", "reporter", "check", 404, key=key, error={"message": "404 Not found"}))
    return checks


def target(req, ids):
    method, path = req["id"].split()
    slot = "group" if req["group"] else "project"
    project_path = GROUP if req["group"] else PATH
    identifier = quote(project_path, safe="") if req["role"] == "reporter" else str(ids[slot])
    path = path.replace(":id", identifier)
    key = req["key"]
    if req["name"] == "versions":
        name = normalize(FILES[key][0])
        path = path.replace("*package_name", name.upper() if req.get("upper") else name)
    if req["name"] == "file":
        path = path.replace(":sha256", ledger.digest(wheel(req.get("hash_of", key))))
        path = path.replace("*file_identifier", filename(req.get("name_of", key)))
    return method, "/api/v4" + path + ("/" if req.get("slash") else "")


def digest_plan(routes, plan, restart):
    ids = dict(project=47, group=17)
    wire = [[*target(r, ids), ledger.digest(multipart(r)) if r["name"] == "publish" else None] for r in plan]
    checks = [readbacks(r) for r in plan if r["name"] == "publish"]
    return ledger.digest(ledger.encode([PINS, routes, PATH, USERS, FILES, plan, restart, wire, checks]))


def digest():
    return digest_plan(ROUTES, list(requests(False)), list(reads()))


def exchange(origin, token, req, ids, *, modified=None):
    method, path = target(req, ids)
    headers, data = {"Accept": req["accept"]}, None
    if token:
        local = (USERS[req["role"]] + ":" + token).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    if method == "POST":
        headers["Content-Type"] = "multipart/form-data; boundary=" + BOUNDARY
        data = multipart(req)
    if "range" in req:
        headers["Range"] = req["range"]
    if modified is not None:
        ledger.require(req.get("conditional") and npm.http_date(modified), "invalid PyPI cache validator")
        headers["If-Modified-Since"] = modified
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        try:
            conn.request(method, path, data, headers)
            response = conn.getresponse()
        except BrokenPipeError:
            response = conn.getresponse()
            ledger.require(response.status >= 400, "incomplete PyPI upload")
        raw = response.read(client.BOUND+1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete PyPI response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-range", "last-modified", "accept-ranges",
                                           "www-authenticate", "vary", "x-checksum-sha256"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def advertised(req, base, ids):
    package = FILES[req["key"]][0]
    root = f"/groups/{ids['group']}/-" if req["group"] else f"/projects/{ids['project']}"
    root = base + "/api/v4" + root + "/packages/pypi"
    links, files, releases = [], [], {}
    for key in PUBLISHED[:req["count"]]:
        name, version, _, requires = FILES[key]
        releases[name, version] = requires
        if name != package:
            continue
        sha, path = ledger.digest(wheel(key)), filename(key)
        url = f"{root}/files/{sha}/{path}#sha256={sha}"
        entry = {"filename": path, "url": url, "hashes": {"sha256": sha}}
        if requires:
            entry["requires-python"] = requires
        files.append(entry)
        links.append((url, requires, path))
    meta = {"api-version": "1.0"}
    if req["name"] == "index":
        names = sorted({normalize(name) for name, _ in releases})
        title = GROUP if req["group"] else "sample"
        # HTML uses one link per release and the latest upload's metadata.
        links = [(f"{root}/simple/{normalize(name)}", spec, name) for (name, _), spec in releases.items()]
        return title, links, {"meta": meta, "projects": [{"name": n} for n in names]}
    return package, links, {"meta": meta, "name": normalize(package), "files": files}


def html_body(raw, title, links):
    try:
        declaration = "<!DOCTYPE html>"
        text = raw.decode("utf-8")
        content = text.removeprefix(declaration)
        if content == text or "<!" in content or "<?" in content or "\0" in content:
            return False, False
        page = ElementTree.fromstring(content)
    except (ValueError, ElementTree.ParseError):
        return False, False
    tags = [e.tag for e in page.iter()]
    if (tags[:6] != ["html", "head", "title", "body", "h1", "a"] or any(t != "a" for t in tags[6:])
            or len(page) != 2 or len(page[0]) != 1 or len(page[1]) != len(tags)-4):
        return False, False
    if any(set(e.attrib) != ({"href", "data-requires-python"} if e.tag == "a" else set())
           or (e.tail or "").strip() or (e.tag in ("html", "head", "body") and (e.text or "").strip())
           for e in page.iter()):
        return False, False
    result = [(a.attrib["href"], a.attrib["data-requires-python"], a.text) for a in page[1][1:]]
    return page[0][0].text == page[1][0].text == "Links for " + title and result == links, True


def json_shape(row, index):
    if (not isinstance(row, dict) or not isinstance(row.get("meta"), dict)
            or not isinstance(row["meta"].get("api-version"), str)):
        return False
    if index:
        return (isinstance(row.get("projects"), list)
                and all(isinstance(p, dict) and isinstance(p.get("name"), str) for p in row["projects"]))
    return (isinstance(row.get("name"), str) and isinstance(row.get("files"), list)
            and all(isinstance(f, dict) and isinstance(f.get("filename"), str) and isinstance(f.get("url"), str)
                    and isinstance(f.get("hashes"), dict) and isinstance(f["hashes"].get("sha256"), str)
                    and isinstance(f.get("requires-python", ""), str) for f in row["files"]))


def valid(req, fields, raw, base, ids):
    expected, name = req["expected"], req["name"]
    if expected < 400 and name == "file":
        data = wheel(req["key"])
        span, body = None, data
        if expected == 206:
            span, body = f"bytes {len(data)-23}-{len(data)-1}/{len(data)}", data[-23:]
        shape = (fields.get("content-length") == str(len(body)) and fields.get("content-range") == span
                 and npm.http_date(fields.get("last-modified")) and fields.get("accept-ranges") == "bytes")
        return (raw == body and shape and fields.get("x-checksum-sha256", ledger.digest(data)) == ledger.digest(data),
                shape if expected == 200 else None)
    if expected == 200:
        title, links, wanted = advertised(req, base, ids)
        if req["accept"] in (HTML, "*/*"):
            return html_body(raw, title, links)
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None
    if expected == 201:
        return row == {"message": "201 Created"}, isinstance(row, dict) and isinstance(row.get("message"), str)
    return row == wanted, json_shape(row, name == "index")


def media_ok(req, fields):
    media = fields.get("content-type", "")
    if req["expected"] == 200 and req["name"] in ("index", "versions"):
        expected = HTML if req["accept"] in (HTML, "*/*") else JSON
        return media.lower() == expected + "; charset=utf-8"
    expected = "application/octet-stream" if req["name"] == "file" and req["expected"] < 400 else "application/json"
    return media.split(";")[0] == expected


def protocol(req, fields):
    challenge = 'Basic realm="GitLab Packages Registry"' if req["expected"] == 401 else None
    if fields.get("www-authenticate") != challenge:
        return False
    if req["expected"] == 200 and req["name"] in ("index", "versions"):
        return "accept" in [part.strip().lower() for part in fields.get("vary", "").split(",")]
    return True


def cached(req, origin, token, ids, modified):
    if not npm.http_date(modified):
        return False
    status, fields, raw = exchange(origin, token, req, ids, modified=modified)
    return (status == 304 and not raw and "content-type" not in fields and "content-range" not in fields
            and fields.get("last-modified", modified) == modified and not npm.unexpected(fields)
            and protocol(req, fields))


def project(req, status, media, headers, body, schema_ok, protocol_ok, alternate_ok, conditional_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(protocol_ok) is bool, "missing PyPI protocol comparison")
    ledger.require(type(alternate_ok) is bool if req["name"] == "publish" else alternate_ok is None,
                   "invalid PyPI readback")
    ledger.require(not body or schema_ok is not False, "inconsistent PyPI entity comparison")
    ledger.require(type(conditional_ok) is bool if req.get("conditional") else conditional_ok is None,
                   "invalid PyPI conditional request")
    if conditional_ok:
        ledger.require(status == 200 and body, "missing PyPI cache source")
    for key, value in (("protocol", protocol_ok), ("alternate", alternate_ok), ("conditional", conditional_ok)):
        if value is False:
            row["differences"].append(key)
    return dict(row, protocol_ok=protocol_ok, alternate_ok=alternate_ok, conditional_ok=conditional_ok)


def observe(req, origin, credentials, ids):
    token = credentials[req["role"]]
    status, fields, raw = exchange(origin, token, req, ids)
    body, shape = valid(req, fields, raw, origin.base, ids)
    other, conditional = None, None
    if req["name"] == "publish":
        results = [observe(read, origin, credentials, ids)[0] for read in readbacks(req)]
        other = all(not row["differences"] for row in results)
    if req.get("conditional"):
        conditional = status == 200 and body and cached(req, origin, token, ids, fields.get("last-modified"))
    row = project(req, status, media_ok(req, fields), npm.unexpected(fields), body,
                  shape if status == req["expected"] else None, protocol(req, fields), other, conditional)
    return row, [row, fields, ledger.digest(raw)]


def run(plan, origin, credentials, ids):
    rows, snapshots = [], []
    for req in plan:
        row, snapshot = observe(req, origin, credentials, ids)
        rows.append(row)
        if req["name"] != "publish":
            snapshots.append(snapshot)
    return rows, snapshots


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows = run(requests(handles.get("published", False)), origin, credentials, ids)
    handles["published"] = True
    return rows
