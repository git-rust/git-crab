"""T02 private Conan files, manifests, package metadata and revision transitions."""

import base64
import gzip
import hashlib
import http.client
import io
import re
import tarfile
from datetime import datetime
from functools import lru_cache
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_client as client
import rest_npm as npm
import rest_snippet_notes as common

GROUP = "t02-conan"
PATH = GROUP + "/sample"
MODE = "single_engine_conan"
FIXTURE = "private-conan-project"
STATE = "legacy-files-and-package-revisions"
ROLES, MEMBERS = npm.ROLES, npm.MEMBERS
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
PROJECT = "/projects/:id/packages/conan/"
RECIPE = ":package_name/:package_version/:package_username/:package_channel"
V1 = PROJECT + "v1/conans/" + RECIPE
V2 = PROJECT + "v2/conans/" + RECIPE
REV = V2 + "/revisions/:recipe_revision"
PACKAGE = "/packages/:conan_package_reference"
EXPORT = PROJECT + "v1/files/" + RECIPE + "/:recipe_revision"
OPERATIONS = {
    "v1.ping": "GET " + PROJECT + "v1/ping",
    "v1.delete": "DELETE " + V1,
    "v1.search": "GET " + PROJECT + "v1/conans/search",
    "v2.search": "GET " + PROJECT + "v2/conans/search",
    "v1.info": "GET " + V1 + "/search",
    "v2.info": "GET " + V2 + "/search",
    "v2.details": "GET " + REV + "/search",
}
for kind, scope, export, history, revision_path in (
        ("recipe", V1, EXPORT + "/export", V2, REV),
        ("binary", V1 + PACKAGE, EXPORT + "/package/:conan_package_reference/:package_revision",
         REV + PACKAGE, REV + PACKAGE + "/revisions/:package_revision")):
    OPERATIONS.update({
        f"v1.{kind}.snapshot": "GET " + scope,
        f"v1.{kind}.digest": "GET " + scope + "/digest",
        f"v1.{kind}.urls": "GET " + scope + "/download_urls",
        f"v1.{kind}.prepare": "POST " + scope + "/upload_urls",
        f"v1.{kind}.upload": "PUT " + export + "/:file_name",
        f"v1.{kind}.file": "GET " + export + "/:file_name",
        f"v2.{kind}.latest": "GET " + history + "/latest",
        f"v2.{kind}.revisions": "GET " + history + "/revisions",
        f"v2.{kind}.delete": "DELETE " + revision_path,
        f"v2.{kind}.list": "GET " + revision_path + "/files",
        f"v2.{kind}.upload": "PUT " + revision_path + "/files/:file_name",
        f"v2.{kind}.file": "GET " + revision_path + "/files/:file_name",
    })
ROUTES = ledger.unique((route, "conan." + name) for name, route in OPERATIONS.items())
PINS = ledger.unique((path, sha) for sha, path in (
    ("34efdb47cd7ecbd5e199f4803f9cac3be6f29837ad4b6fb13ab465ff33f3c389", "app/finders/packages/conan/package_file_finder.rb"),
    ("ec32a662bb2c1a0c4f783fef35eec6d49517f9d1592654008f1b78b406f4b274", "app/finders/packages/conan/package_files_finder.rb"),
    ("2e953476304c8373e6ae4014e9f814e2264d47182650700a6ab84d638153d34d", "app/finders/packages/conan/package_finder.rb"),
    ("cee127abe09eacc15591fe7975172ee23b7539d4a91f95d4f95c73052e441368", "app/finders/packages/package_files_finder.rb"),
    ("022365b8ffa9c7c34fcaca751e172d9fa411e0e96383876d9239ae19dbafabe2", "app/models/packages/conan/file_metadatum.rb"),
    ("0c8a51862153040e7e99232474d7a959db3fc0ed1d6b3bd166a31bca3c406ec7", "app/models/packages/conan/metadatum.rb"),
    ("64583eec3c6c92162b54bbb0b5820eab93588568e56c9775b180dce1f547e3ae", "app/models/packages/conan/package.rb"),
    ("561376fdff65eea064dc4bf5b3f7211062aa830aa00e33cc976de8db01a7ce40", "app/models/packages/conan/package_reference.rb"),
    ("4b7b3b1108ad08e20037fded7ae728771855ba1285ca506d2430d42f4f520eb8", "app/models/packages/conan/package_revision.rb"),
    ("9b09c3dd4b9657ad9078f203fbf2ca2c96b0f078302c1d040f835b7e9bcec063", "app/models/packages/conan/recipe_revision.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("3607137748f5f428b1a3d0e8b45927b4e9a7d411b8ec44719f96066fa14c7b84", "app/models/packages/package_file.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("d10f34f3431278dba93751e5bbfc7c21a2493f6687b779e0b0fe498cfaaa29ef", "app/presenters/packages/conan/package_presenter.rb"),
    ("876267e1789c03e62126e823f81a398ee0fa804d2fd79c11414ecdf8dd88082f", "app/services/packages/conan/create_package_file_service.rb"),
    ("af9bbc2487ad7c26f5f58b88d1216ddd3a7a1218cc7cfc032fc09f187144c5c3", "app/services/packages/conan/create_package_service.rb"),
    ("84299b847247ce1fb1b7c88ac023789a7deb2c1883a9f2e4083ddfe89efdbf71", "app/services/packages/conan/metadata_extraction_service.rb"),
    ("b50ad0157ce8d9b27232ad5687f528bbe40d071a81997ff7316839648322c331", "app/services/packages/conan/search_service.rb"),
    ("c7e0e7a0c2d0895be8d44f46eda40b5d94abfbb2fd5fa184cc33bdf9a0e555a4", "app/services/packages/conan/upsert_package_reference_service.rb"),
    ("b88639c73e7b35320a744ba72b0fc83fd9bdefbf02d36a1750a12fa9b511e9fb", "app/services/packages/conan/upsert_package_revision_service.rb"),
    ("d4c666e184320d21572b3929dffe6ceffd9f96c0629a305c3ca05dfaa9d0a0f6", "app/services/packages/conan/upsert_recipe_revision_service.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("8aaaaee9bf8d2ddc0dcb6f6cb3569068341503b7f269ffeefa8fc8f87ab88cf6", "config/feature_flags/gitlab_com_derisk/conan_structured_error_responses.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("f7b825b40e069c4c3b45ad660f0d559fe68f400f682f31e61c0c310db9d215c4", "lib/api/conan/v1/project_packages.rb"),
    ("96fed8bed0ae7441bc477bc345164d68efeb5f0a3999af56e8294c8f79358297", "lib/api/conan/v2/project_packages.rb"),
    ("78179aea28001446541ecd08c507de7905ba875005aff50dd3868a8ede1ae327", "lib/api/concerns/packages/conan/shared_endpoints.rb"),
    ("018eb9165a9f060815a8fd59056550ae87e4ee2398cbee66abfea0d8013c6420", "lib/api/concerns/packages/conan/v1_endpoints.rb"),
    ("603eef3a192c0b5bc561dcb32186ce8ebc1db96ba7b3d08f267090e6be282a22", "lib/api/entities/packages/conan/files_list.rb"),
    ("c92c304278e409fb3c09ca602109903ba8f04872d46306f399cff8dcef5be68a", "lib/api/entities/packages/conan/package_manifest.rb"),
    ("f1f96473096eb574db81aa2cada48200c5360f24f79622532552c9494e98912c", "lib/api/entities/packages/conan/package_revisions.rb"),
    ("3ae87212b85feb0156e0cabb53dac0439f243661c60394ec8df0d93f1ef1666c", "lib/api/entities/packages/conan/package_snapshot.rb"),
    ("d149deb0202aa76b68cd3e6da6f3adf5ca06df39de4bcdd43ac99f3d5bac5f4a", "lib/api/entities/packages/conan/recipe_manifest.rb"),
    ("f3cb753d58033e7e60f65f0f25b90d9dd93d364c543adb2de144da2a8ce5970d", "lib/api/entities/packages/conan/recipe_revisions.rb"),
    ("466cb661fb3d8ffc7199ce673540f8da504ecb97b1fe7cf172f2b6cd883df396", "lib/api/entities/packages/conan/recipe_snapshot.rb"),
    ("56efed4894687be436eb70af47b122846cff659c11fa76b0bea68454ed00e141", "lib/api/entities/packages/conan/revision.rb"),
    ("d89d6a9cc9e98506db108a1118ec76a71beca6f78cea606787c18534dfeec1f2", "lib/api/entities/packages/conan/upload_urls.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("8327af014f46e3c490754095482ae671f75d98c4bb8c287eba8d56ca7b886110", "lib/api/helpers/packages/conan/api_error_formatter.rb"),
    ("928b0f93a429cb40c042e49701e3f2bce855987473fd8676cafa09a67477514f", "lib/api/helpers/packages/conan/api_helpers.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("0b09dce853963826d4cfa2a012f088faa323c094a2ac709e3ba7206ddea36059", "lib/api/helpers/related_resources_helpers.rb"),
    ("f5c36260ef81b711e2ef2cffc34fcde9d6a58e179b78d4ae0e102ea698b3ab93", "lib/gitlab/regex/packages.rb"),
    ("2bb4553a571dc878caba3880432e6a71c3dc414ac72478e0e155dd939ca6b9d5", "spec/presenters/packages/conan/package_presenter_spec.rb"),
    ("6deb49a08592bd9641775c3c6e5ec8a381febf04fc2d2a79739d2a930a490015", "spec/requests/api/conan/v1/project_packages_spec.rb"),
    ("42a3dc78d6f4329820422cc65252962f9b64e75f8ed77f8d21d40e290d1ab4a9", "spec/requests/api/conan/v2/project_packages_spec.rb"),
    ("24b933c1b7e6d93083af5a91ebac17a21d81823fe02096d5a5cb03cb8240ff43", "spec/services/packages/conan/create_package_file_service_spec.rb"),
    ("c8ad1b289b09957a787a608a408feb3184323b3d0ba5aa4569bb696d777df4ce", "spec/services/packages/conan/metadata_extraction_service_spec.rb"),
    ("a6a5d57b15e6deb1364ffead39a8cadac7282a9e163518d1031b4879c10bbb78", "spec/services/packages/conan/search_service_spec.rb"),
    ("42c615658c1619a75472114fe9c450725287fb61a5e0926d1cd774882deaa09e", "spec/support/shared_examples/requests/api/conan_packages_shared_examples.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE Conan source")
        if path == "lib/api/api.rb":
            ledger.require([line.strip() for line in raw.decode().splitlines()[277:279]]
                           == [f"mount ::API::Conan::V{n}::ProjectPackages" for n in (1, 2)],
                           "missing CE Conan mount")


# A single binary reference retains two different revisions under the newest recipe.
VERSIONS = {"classic": "1.2.0", "scrap-a": "1.2.1", "scrap-b": "1.2.2"}
PARENTS = {"legacy": "classic", "base-bin": "base", "fresh-bin": "fresh", "patch": "fresh",
           "drop-a": "fresh", "drop-b": "fresh"}
PUBLISHED = ("classic", "legacy", "base", "base-bin", "fresh", "fresh-bin", "patch")
HISTORY = {"fresh": ("fresh", "base"), "base-bin": ("base-bin",), "patch": ("patch", "fresh-bin"),
           "classic": (), "legacy": ()}
REMOVE = (("scrap-a", "scrap-b"), ("drop-a", "drop-b"), ("trial-a", "trial-b"))
FINAL = ("classic", "legacy", "fresh", "patch")
MANIFEST = "conanmanifest.txt"


def recipe(key):
    return PARENTS.get(key, key)


def version(key):
    return VERSIONS.get(recipe(key), "1.10.0")


def reference(key):
    return f"quartz/{version(key)}@fixture/stable"


def route(key, operation):
    protocol = "v1" if recipe(key) in VERSIONS else "v2"
    part = "binary" if key in PARENTS else "recipe"
    if operation == "delete" and protocol == "v1":
        return "v1.delete"
    return f"{protocol}.{part}.{operation}"


def md5(raw):
    return hashlib.md5(raw, usedforsecurity=False).hexdigest()


def sha1(raw):
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()


def binary_id(key):
    return sha1(("quartz linux-x86_64 " + recipe(key)).encode())


def metadata(key):
    return {"settings": {"os": "Linux", "arch": "x86_64"}, "options": {"shared": "False"},
            "requires": ["private-core/1.0", "private-tools/2.0"], "recipe_hash": revision(recipe(key))}


def info(key):
    body = metadata(key)
    return ("[settings]\nos=Linux\narch=x86_64\n[options]\nshared=False\n[requires]\n"
            "private-core/1.0\nprivate-tools/2.0\n[recipe_hash]\n" + body["recipe_hash"] +
            "\n[unused]\nignored=1\n").encode()


def archive(key):
    stream = io.BytesIO()
    with gzip.GzipFile(fileobj=stream, mode="wb", mtime=0, compresslevel=9) as zipped:
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            member = tarfile.TarInfo("lib/quartz.bin" if key in PARENTS else "src/quartz.txt")
            data = (b"\0\xff" if key in PARENTS else b"source ") + key.encode() + b"\n"
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return stream.getvalue()


@lru_cache(maxsize=20)
def files(key):
    if key in PARENTS:
        items = {"conaninfo.txt": info(key), "conan_package.tgz": archive(key)}
    else:
        source = f'name = "quartz"\nversion = "{version(key)}"\ndescription = "{key}"\n'
        items = {"conanfile.py": source.encode(), "conan_sources.tgz": archive(key)}
    checksums = "".join(f"{name}: {md5(raw)}\n" for name, raw in sorted(items.items()))
    items[MANIFEST] = ("1704067200\n" + checksums).encode()
    return items


def revision(key):
    if recipe(key) in VERSIONS:
        return "0"
    return md5(files(key)[MANIFEST].split(b"\n", 1)[1])


def item(name, key, role, step, expected=200, *, file=None, **options):
    if expected >= 400 and "error" not in options:
        message = {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Project Not Found"}[expected]
        options["error"] = {"message": message}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, key=key, file=file, **options)


def upload(key, file, role, step, expected=200, **options):
    return item(route(key, "upload"), key, role, step, expected, file=file, **options)


def publish(key):
    for file, role in zip(files(key), ("developer", "maintainer", "owner"), strict=True):
        yield upload(key, file, role, key + "-" + file.split(".")[0])


def writes():
    for key in ("classic", "legacy"):
        for role in ROLES:
            status = 200 if role in MEMBERS else 404 if role == "outsider" else 401
            yield item(route(key, "prepare"), key, role, "urls", status, read=True)
    for key in PUBLISHED:
        yield from publish(key)
    for key in FINAL:
        file = next(iter(files(key)))
        yield upload(key, file, "developer", "repeat")
        if recipe(key) in VERSIONS:
            yield upload(key, file, "developer", "probe", 404, probe=True,
                         error={"message": "404 Non checksum storage Not Found"})
        else:
            reason = ("400 Bad request - Validation failed: File name already exists for the given recipe "
                      "revision, package reference, and package revision")
            yield upload(key, file, "developer", "conflict", 400, changed=True, error={"message": reason})
        for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
            yield upload(key, file, role, "denied", status, changed=True)
    for kept, extras in zip(("classic", "patch", "fresh"), REMOVE, strict=True):
        for role, status in (("developer", 403), ("reporter", 403), ("outsider", 404), ("anonymous", 401)):
            yield item(route(kept, "delete"), kept, role, "denied", status)
        for key, role in zip(extras, ("owner", "maintainer"), strict=True):
            yield from publish(key)
            yield item(route(key, "delete"), key, role, "remove", kept=kept)


def download(key, file, role="reporter", step="check", status=200, **options):
    return item(route(key, "file"), key, role, step, status, file=file, **options)


def reads():
    for role in ROLES:
        status = 200 if role in MEMBERS else 404
        yield item("v1.ping", "classic", role, "capabilities")
        for protocol, key in (("v1", "classic"), ("v2", "fresh")):
            yield item(protocol + ".search", key, role, "exact", status)
            yield item(protocol + ".info", key, role, "settings", status)
        yield item("v2.details", "fresh", role, "settings", status)
        for key in FINAL:
            actions = ("snapshot", "digest", "urls") if recipe(key) in VERSIONS else ("latest", "revisions", "list")
            for action in actions:
                yield item(route(key, action), key, role, "published", status)
            yield download(key, MANIFEST, role, "published", status)
    for key in PUBLISHED:
        for file in files(key):
            if key not in FINAL or file != MANIFEST:
                yield download(key, file, step=key + "-" + file.split(".")[0])
    for key in ("base", "base-bin", "fresh-bin"):
        yield item(route(key, "list"), key, "reporter", key)
    yield item("v2.details", "base", "reporter", "older")
    yield item("v2.binary.revisions", "base-bin", "reporter", "older")
    for protocol, key in (("v1", "classic"), ("v2", "fresh")):
        yield item(protocol + ".search", key, "reporter", "wildcard", query={"q": "quartz/" + version(key) + "*"})
        yield item(protocol + ".search", key, "reporter", "case", query={"q": "QUARTZ", "ignorecase": "false"},
                   empty=True)
    for key, kind in (("classic", "recipe"), ("legacy", "binary")):
        for action in ("latest", "revisions", "list", "file"):
            yield item(f"v2.{kind}.{action}", key, "reporter", "fallback",
                       file=MANIFEST if action == "file" else None)
    for action in ("info", "details"):
        yield item(f"v2.{action}", "classic", "reporter", "fallback")
    for extras in REMOVE:
        for key in extras:
            yield absent(key, key)


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def absent(key, step):
    if key in VERSIONS:
        return item("v1.search", key, "reporter", step, empty=True)
    resource = "Package files" if key in PARENTS else "Recipe files"
    return item(route(key, "list"), key, "reporter", step, 404, error={"message": f"404 {resource} Not Found"})


def readbacks(req):
    key = req["key"]
    if req["name"].endswith(".delete"):
        if "kept" not in req:
            return [download(key, MANIFEST)]
        kept = req["kept"]
        result = [absent(key, "missing"), download(kept, MANIFEST)]
        if kept not in VERSIONS:
            result.append(item(route(kept, "latest"), kept, "reporter", "rollback"))
        return result
    result = [download(key, req["file"])]
    if req["name"].startswith("v2."):
        latest = key
        if req["file"] != MANIFEST and req["step"].startswith(key + "-"):
            # CE revisions stay in processing until the manifest is accepted.
            latest = {"base": None, "base-bin": None, "fresh": "base", "fresh-bin": None,
                      "patch": "fresh-bin", "drop-a": "patch", "drop-b": "patch",
                      "trial-a": "fresh", "trial-b": "fresh"}[key]
        if latest:
            result.append(item(route(latest, "latest"), latest, "reporter", "ready"))
        else:
            result.append(item(route(key, "latest"), key, "reporter", "ready", 404,
                               error={"message": "404 Revision Not Found"}))
    return result


def target(req, ids):
    method, path = req["id"].split()
    key = req["key"]
    project = quote(PATH, safe="") if req["role"] == "reporter" else str(ids["project"])
    path = path.replace(":id", project).replace(RECIPE, reference(key).replace("@", "/"))
    path = path.replace(":recipe_revision", revision(recipe(key))).replace(":package_revision", revision(key))
    path = path.replace(":conan_package_reference", binary_id(key)).replace(":file_name", req["file"] or "")
    if req["name"].endswith(".search"):
        path += "?" + urlencode(req.get("query", {"q": reference(key)}))
    return method, "/api/v4" + path


def payload(req):
    key = req["key"]
    if req["name"].endswith(".prepare"):
        data = ledger.encode({file: len(raw) for file, raw in files(key).items()})
        return {"Content-Type": "application/json"}, data
    if not req["name"].endswith(".upload"):
        return {}, None
    raw = files(key)[req["file"]]
    if req.get("changed"):
        raw += b"# changed\n"
    headers = {"Content-Type": "application/octet-stream", "X-Checksum-Sha1": sha1(raw)}
    if req.get("probe"):
        headers["X-Checksum-Deploy"] = "true"
        raw = b""
    return headers, raw


def digest():
    plan = list(requests(False))
    checks = [readbacks(req) for req in writes() if not req.get("read")]
    wire = []
    for req in plan + [r for batch in checks for r in batch]:
        fields, raw = payload(req)
        wire.append([*target(req, dict(project=47)), fields, None if raw is None else ledger.digest(raw)])
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, USERS, HISTORY, plan, list(reads()), checks, wire]))


def exchange(origin, token, req, ids):
    method, path = target(req, ids)
    headers, data = payload(req)
    if token:
        local = (USERS[req["role"]] + ":" + token).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        conn.request(method, path, data, headers)
        response = conn.getresponse()
        raw = response.read(client.BOUND + 1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete Conan response")
        names = client.CONTRACT_HEADERS | {"content-length", "x-conan-server-capabilities", "x-checksum-sha256",
                                           "x-checksum-sha1", "x-checksum-md5", "content-range", "last-modified"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def timestamp(value, *, milliseconds=False):
    fraction = r"\.\d{3}" if milliseconds else r"(?:\.\d{1,6})?"
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d" + fraction + "Z", value):
        return False
    try:
        datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


def positive(value):
    return type(value) is int and value > 0


def upload_body(req, row, ids, handles):
    key, file = req["key"], req["file"]
    if (not isinstance(row, dict) or not all(positive(row.get(k)) for k in ("id", "package_id", "project_id", "size"))
            or not all(timestamp(row.get(k)) for k in ("created_at", "updated_at"))
            or not all(isinstance(row.get(k), str) for k in ("file_name", "status", "file_sha1", "file_md5"))):
        return False, False
    raw = files(key)[file]
    expected = dict(file_name=file, size=len(raw), status="default", project_id=ids["project"],
                    file_sha1=sha1(raw), file_md5=md5(raw), file_sha256=None)
    if not expected.items() <= row.items():
        return False, True
    packages = handles.setdefault("packages", {})
    receipts = handles.setdefault("receipts", {})
    slot = (key, file)
    fingerprint = (row["id"], row["created_at"])
    if req["step"] == "repeat":
        return packages.get(reference(key)) == row["package_id"] and receipts.get(slot) == fingerprint, True
    if (any(value[0] == row["id"] for value in receipts.values()) or slot in receipts
            or any((ref == reference(key)) != (uid == row["package_id"]) for ref, uid in packages.items())):
        return False, True
    packages[reference(key)] = row["package_id"]
    receipts[slot] = fingerprint
    return True, True


def history_body(req, row, handles):
    key = req["key"]
    if req["name"].endswith(".latest"):
        # CE builds both v1 defaults from the same package creation time.
        keys, entries = (recipe(key) if recipe(key) in VERSIONS else key,), [row]
    else:
        keys = HISTORY[key]
        label, ref = "reference", reference(key)
        if key in PARENTS:
            label = "packageReference"
            ref += "#" + revision(recipe(key)) + ":" + binary_id(key)
        if (not isinstance(row, dict) or row.keys() != {label, "revisions"}
                or not isinstance(row[label], str) or not isinstance(row["revisions"], list)):
            return False, False
        if row[label] != ref:
            return False, True
        entries = row["revisions"]
    if not all(isinstance(value, dict) and value.keys() == {"revision", "time"}
               and isinstance(value["revision"], str) and timestamp(value["time"], milliseconds=True)
               for value in entries):
        return False, False
    dates = handles.setdefault("dates", {})
    if ([value["revision"] for value in entries] != [revision(k) for k in keys]
            or any(a["time"] < b["time"] for a, b in zip(entries, entries[1:]))
            or any(dates.get(k, value["time"]) != value["time"] for k, value in zip(keys, entries))):
        return False, True
    dates.update((k, value["time"]) for k, value in zip(keys, entries, strict=True))
    return True, True


def expected(req, ids, base):
    key, name = req["key"], req["name"]
    action = name.split(".")[-1]
    if action == "ping":
        return "revisions"
    if action == "search":
        return {"results": [] if req.get("empty") else [reference(key)]}
    if action in ("info", "details"):
        # The shared search spans every reference, the revision search filters first.
        selected = {"classic": "legacy", "base": "base-bin", "fresh": "patch"}[key]
        keys = ("base-bin", "patch") if name == "v2.info" and key == "fresh" else (selected,)
        return {binary_id(k): metadata(k) for k in keys}
    if action == "list":
        return {"files": {f: {} for f in files(key)}}
    if action == "snapshot":
        return {f: md5(data) for f, data in files(key).items()}
    ledger.require(action in ("digest", "urls", "prepare"), "unknown Conan response")
    return {f: base + target(download(key, f, "owner"), ids)[1] for f in files(key)}


def file_body(req, fields, raw):
    wanted = files(req["key"])[req["file"]]
    checks = {"x-checksum-md5": md5(wanted), "x-checksum-sha1": sha1(wanted),
              "x-checksum-sha256": ledger.digest(wanted)}
    shape = (fields.get("content-length") == str(len(wanted)) and "content-range" not in fields
             and npm.http_date(fields.get("last-modified")))
    return (shape and raw == wanted and all(fields.get(k, v) == v for k, v in checks.items())), shape


def shape(row, wanted):
    if type(row) is not type(wanted):
        return False
    if isinstance(row, dict):
        return row.keys() == wanted.keys() and all(shape(row[k], v) for k, v in wanted.items())
    if isinstance(row, list):
        return all(isinstance(v, str) for v in row)
    return True


def valid(req, fields, raw, ids, base, handles):
    name = req["name"]
    if req["expected"] == 200:
        if name.endswith(".file"):
            return file_body(req, fields, raw)
        if name.startswith("v2.") and name.endswith(".delete"):
            return raw == b"", raw == b""
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None
    if name.endswith(".upload"):
        return upload_body(req, row, ids, handles)
    if name == "v1.delete":
        # V1 returns the destroyed package. V2 explicitly suppresses its response body.
        entity = isinstance(row, dict) and positive(row.get("id")) and positive(row.get("project_id"))
        uid = handles.get("packages", {}).get(reference(req["key"]))
        return (entity and row["id"] == uid and row["project_id"] == ids["project"]
                and row.get("name") == "quartz" and row.get("version") == version(req["key"])), entity
    if name.endswith((".latest", ".revisions")):
        return history_body(req, row, handles)
    wanted = expected(req, ids, base)
    return ledger.encode(row) == ledger.encode(wanted), shape(row, wanted)


def project(req, status, media, headers, body, schema_ok, protocol_ok, alternate_ok, file_ok, ready_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    write = req["name"].endswith((".upload", ".delete"))
    ready = write and any(r["step"] in ("ready", "rollback") for r in readbacks(req))
    ledger.require(type(protocol_ok) is bool, "missing Conan protocol comparison")
    ledger.require(type(alternate_ok) is bool if write else alternate_ok is None, "invalid Conan readback")
    ledger.require(type(file_ok) is bool if write else file_ok is None, "invalid Conan file readback")
    ledger.require(type(ready_ok) is bool if ready else ready_ok is None, "invalid Conan latest revision")
    ledger.require(not alternate_ok or (file_ok and ready_ok is not False), "inconsistent Conan readback")
    if write and "kept" not in req:
        ledger.require(alternate_ok == (file_ok and ready_ok is not False), "changed Conan readback")
    ledger.require(not body or schema_ok is not False, "inconsistent Conan body")
    for key, value in (("protocol", protocol_ok), ("alternate", alternate_ok),
                       ("file", file_ok), ("ready", ready_ok)):
        if value is False:
            row["differences"].append(key)
    return dict(row, protocol_ok=protocol_ok, alternate_ok=alternate_ok, file_ok=file_ok, ready_ok=ready_ok)


def observe(req, origin, credentials, ids, handles):
    name = req["name"]
    status, fields, raw = exchange(origin, credentials[req["role"]], req, ids)
    body, schema = valid(req, fields, raw, ids, origin.base, handles)
    alternate = file_ok = ready = None
    if name.endswith((".upload", ".delete")):
        checks = [observe(r, origin, credentials, ids, handles)[0] for r in readbacks(req)]
        alternate = all(not row["differences"] for row in checks)
        check = checks[1] if "kept" in req else checks[0]
        file_ok = not check["differences"]
        if checks[-1]["step"] in ("ready", "rollback"):
            ready = not checks[-1]["differences"]
    protocol = fields.get("x-conan-server-capabilities") == ("revisions" if name == "v1.ping" else None)
    media = "application/json"
    if req["expected"] == 200 and name.endswith(".file"):
        media = "application/octet-stream"
    if req["expected"] == 200 and name.startswith("v2.") and name.endswith(".delete"):
        media = ""
    row = project(req, status, fields.get("content-type", "").split(";")[0] == media, npm.unexpected(fields),
                  body, schema if status == req["expected"] else None, protocol, alternate, file_ok, ready)
    return row, [row, fields, ledger.digest(raw)]


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for req in requests(handles.get("published", False)):
        row, snapshot = observe(req, origin, credentials, ids, handles)
        rows.append(row)
        if req["id"].startswith("GET "):
            snapshots.append(snapshot)
    handles["published"] = True
    return rows, snapshots
