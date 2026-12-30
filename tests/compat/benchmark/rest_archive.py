"""T02 private repository archives, Git and LFS content and conditional requests."""

import base64
import http.client
import re
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_archive_git as git
import rest_client as client
import rest_npm as npm
import rest_protections as refs
import rest_snippet_notes as common

GROUP, GUEST = "t02-archives", "archiveguest"
PATH = GROUP + "/sample"
ROUTE = "GET /projects/:id/repository/archive"
ROUTES = {ROUTE: "archive"}
MODE = "single_engine_archive"
FIXTURE = "private-archive-project"
STATE = "two-commits-shared-name-lfs"
READERS = ("owner", "maintainer", "developer", "reporter")
ROLES = (*READERS, "guest", "outsider", "anonymous")
SHAS = {"base": "7e0ed366edd853eb5b478269b31c9a6cd1cccae3", "tip": "7daaf84379234f65d54a7b58d6ca8428f17da42b"}
REFS = {"refs/heads/main": SHAS["tip"], "refs/heads/topic/shared": SHAS["tip"],
        "refs/tags/topic/shared": SHAS["base"], "refs/tags/v1": SHAS["base"]}
CODECS = {"": "tar.gz", "tar": "tar", "zip": "zip", **dict.fromkeys(("gz", "tgz", "tar.gz"), "tar.gz"),
          **dict.fromkeys(("bz2", "tb2", "tbz", "tbz2", "tar.bz2"), "tar.bz2")}
PINS = ledger.unique((path, sha) for sha, path in (
    ("6179774767c024bc063f92bca7fb34a8974685d8d150f6363650ae25914f5ce4", "app/models/repository.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("b8f7205e49eb89147cd5e28988d908a1a9cc0b4caf0d961dce4dd81069384be0", "config/authz/permissions/repository_archive/read.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("169c994223b6112f94630e4f8b680a8b289b0296618b9f2c652e87accd01a9e5", "lib/api/repositories.rb"),
    ("071fed6cf1b261d0705e53d33cd0cc3654cdeb4121890e9874b0dd284cfbe521", "lib/api/validations/types/comma_separated_to_array.rb"),
    ("5c656715cdb0b74a37ef7e5cf4ee51074f55e494ab74ecd1e19ce01449c5881f", "lib/gitlab/git/repository.rb"),
    ("f7cf1526bf10c2efbe9d7d7e0ba580a671a910facd63ef1f25ef8c5df9aca0dd", "lib/gitlab/path_regex.rb"),
    ("7c6e287367738587670ce2b813bc32870e4a880e94e8de563aa5c0379edf6bdd", "lib/gitlab/repositories/archive_cache_control.rb"),
    ("bcf86cad9b74a6f9999957d1a2912c1c9778564a2dc160050321cededade7abb", "lib/gitlab/repositories/archive_header_builder.rb"),
    ("100b99dbebb8bf7427aef031bfe97b213048af11469114d4939a6bafd24bfa16", "lib/gitlab/workhorse.rb"),
    ("6820da7741f51b49f5e6c0269d21a8ae5d7b06e87f3aa2610d4f0170287bc2e7", "spec/lib/gitlab/repositories/archive_cache_control_spec.rb"),
    ("b05b44ffe2d1bcbda1e3359ee05a09b4b03108f8133a544f8151fa01e5f2fc45", "spec/lib/gitlab/repositories/archive_header_builder_spec.rb"),
    ("111aa395a31d16c8b58ac32bbff1f7d93e232816f667f392ccdff8659e0280e3", "spec/requests/api/repositories_spec.rb"),
    ("ee3e48d68b6cdd50f5bcab0a6678c22cd5accb8f54566118759e7fa1efe37065", "workhorse/internal/git/archive.go"),
    ("28507e06551ea429302ddd8c9a6007a212ee1ac43ae39f9e415d5c8f113e23f0", "workhorse/internal/git/archive_test.go"),
    ("7419957dfd943b3d24019669abdeb2b761c7843f52f49e88b0d4213cd17a9847", "workhorse/internal/helper/fail/fail.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE repository archive source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[377].strip() == "mount ::API::Repositories",
                           "missing CE repositories mount")
        if path == "lib/api/repositories.rb":
            ledger.require(raw.decode().splitlines()[310].strip().startswith("get ':id/repository/archive',"),
                           "missing CE archive GET route")


def item(step, ext="", *, role="reporter", key="tip", ref=None, path=None, excluded=(), status=200,
         condition=None, head=False, address="path", **options):
    if role not in READERS:
        status = 403 if role == "guest" else 404
        options["error"] = {"message": "403 Forbidden" if role == "guest" else "404 Project Not Found"}
    return dict(id=ROUTE, role=role, step=step, ext=ext, key=key, ref=ref, path=path, excluded=excluded,
                expected=status, condition=condition, head=head, address=address, **options)


def requests(_restart):
    for role in ROLES:
        yield item("default", role=role, address="id")
        yield item("head", role=role, head=True)
        yield item("zip", "zip", role=role)
        yield item("wildcard", role=role, condition="wildcard", status=304)
        yield item("revalidate", role=role, condition="same", status=304)
        yield item("head-list", role=role, head=True, condition="list", status=304, address="id")
    for ext in CODECS:
        if not ext:
            continue
        label = ext.replace(".", "-")
        yield item("get-" + label, ext, address="id")
        yield item("head-" + label, ext, head=True)
    yield item("main", ref="main")
    yield item("default-kind", ref_type="heads")
    yield item("shared", "zip", key="base", ref="topic/shared")
    yield item("old-tag", "tar", key="base", ref="v1")
    yield item("old-sha", "tar.gz", key="base", ref=SHAS["base"])
    yield item("old-sha-conditional", "tar.gz", key="base", ref=SHAS["base"], status=304, condition="strong")
    yield item("short-sha", "zip", key="base", ref=SHAS["base"][:12])
    yield item("new-sha", "tar.bz2", ref=SHAS["tip"])
    yield item("branch", "zip", ref="topic/shared", ref_type="heads")
    yield item("tag", "zip", key="base", ref="topic/shared", ref_type="tags")
    yield item("qualified-branch", "tar", ref="refs/heads/topic/shared")
    yield item("qualified-tag", "tar", key="base", ref="refs/tags/topic/shared")
    yield item("empty-path", path="")
    yield item("directory", path="docs")
    yield item("directory-conditional", path="docs", status=304, condition="same")
    yield item("nested", "tar.bz2", path="docs/chapter")
    yield item("file", "zip", path=git.GUIDE)
    yield item("symlink", "tar", path=git.LINK)
    yield item("old-directory", "zip", ref="v1", key="base", path="docs")
    pair = ("docs", "README.md")
    yield item("comma", excluded=pair)
    yield item("array", excluded=pair, array=True)
    yield item("permutation", excluded=pair[::-1], array=True)
    yield item("duplicate", excluded=(*pair, "docs"), array=True)
    yield item("spaces", excluded=pair, spaces=True)
    yield item("mixed", excluded=pair, mixed=True)
    yield item("nested-filter", "zip", path="docs", excluded=("docs/chapter/nested", "docs/index.txt"))
    yield item("previous-validator", excluded=pair, condition="default")
    yield item("objects", include_lfs=True)
    yield item("pointers", include_lfs=False, condition="default")
    yield item("zip-pointers", "zip", include_lfs=False)
    yield item("lfs-only", "tar", path=git.LFS)
    yield item("pointer-only", "tar", path=git.LFS, include_lfs=False)
    yield item("no-lfs", "zip", excluded=("assets",))
    yield item("unknown", ref="absent", status=404, error={"message": "404 File Not Found"})
    yield item("bad-type", ref="main", ref_type="branch", status=400, error={"error": "ref_type does not have a valid value"})
    yield item("bad-flag", bad_flag=True, status=400, error={"error": "include_lfs_blobs is invalid"})
    yield item("missing-path", path="docs/absent", status=404, plain=True)
    yield item("missing-exclusion", excluded=("absent",), status=404, plain=True)


def target(req, pid):
    root = str(pid) if req["address"] == "id" else quote(PATH, safe="")
    path = f"/api/v4/projects/{root}/repository/archive"
    if req["ext"]:
        path += "." + req["ext"]
    params = [(name, value) for name, value in (("sha", req["ref"]), ("ref_type", req.get("ref_type")),
                                               ("path", req["path"])) if value is not None]
    if req.get("bad_flag") or "include_lfs" in req:
        params.append(("include_lfs_blobs", "unknown" if req.get("bad_flag") else str(req["include_lfs"]).lower()))
    excluded = req["excluded"]
    if excluded:
        if req.get("array"):
            params.extend(("exclude_paths[]", name) for name in excluded)
        else:
            separator = ", " if req.get("spaces") else ","
            params.append(("exclude_paths[]" if req.get("mixed") else "exclude_paths", separator.join(excluded)))
    return "HEAD" if req["head"] else "GET", path + ("?" + urlencode(params, quote_via=quote) if params else "")


def prefix(req):
    ref = (req["ref"] or "main").removeprefix("refs/heads/").removeprefix("refs/tags/")
    parts = ["sample", ref.replace("/", "-"), SHAS[req["key"]]]
    if req["path"] is not None:
        parts.append(req["path"].replace("/", "-"))
    return "-".join(parts)


def selection(req):
    return (req["key"], prefix(req), req["path"] or "", tuple(sorted(set(req["excluded"]))))


def variant(req):
    return selection(req), CODECS[req["ext"]], req.get("include_lfs", True)


def digest():
    plan = list(requests(False))
    manifest = {key: {path: ledger.digest(data) for path, data in git.files(key).items()} for key in SHAS}
    return ledger.digest(ledger.encode([PINS, ROUTE, CODECS, REFS, PATH, manifest, git.OID, plan,
                                        [target(req, 47) for req in plan]]))


def exchange(origin, method, path, headers, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=15)
    try:
        conn.request(method, path, payload, headers)
        response = conn.getresponse()
        raw = response.read(client.BOUND + 1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete archive response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-disposition", "content-transfer-encoding",
                                           "x-commit-id", "etag", "cache-control"}
        fields = {key: response.getheader(key) for key in names if response.getheader(key) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def lfs(origin, owner, method):
    # The fixture uses GitCrab's basic LFS transfer path, never a server-supplied URL.
    path = f"/{PATH}.git/info/lfs/objects/{git.OID}"
    auth = base64.b64encode(("swap-lab:" + owner).encode()).decode()
    headers, data = {"Authorization": "Basic " + auth}, None
    if method == "PUT":
        data = git.OBJECT
        path += "/" + str(len(data))
        headers["Content-Type"] = "application/octet-stream"
    elif method == "POST":
        data = ledger.encode(dict(oid=git.OID, size=len(git.OBJECT)))
        path += "/verify"
        headers["Content-Type"] = "application/vnd.git-lfs+json"
    status, _, raw = exchange(origin, method, path, headers, data)
    expected = {"GET": git.OBJECT, "PUT": b"", "POST": b"{}"}
    ledger.require(status == 200 and raw == expected[method], "unconfirmed archive LFS fixture")


def seed(origin, owner, handles, source, git_ops, remote):
    root = source.parent / "archive-git"
    ledger.require(git.fixture(root, git_ops) == SHAS, "changed archive fixture revisions")
    for method in ("PUT", "POST"):
        lfs(origin, owner, method)
    remote(origin, owner, root, "push", "--atomic", git_ops._remote(origin.base, PATH),
           *(sha + ":" + ref for ref, sha in REFS.items()))
    trees = {}
    for req in requests(False):
        if req["expected"] == 200 and not req["head"]:
            spec = selection(req)
            if spec not in trees:
                key, name, path, excluded = spec
                trees[spec] = git.reference(root, git_ops, key, SHAS[key], name, path, excluded)
    handles["trees"] = trees


def validator(req, etags):
    condition = req["condition"]
    if not condition:
        return None
    if condition == "wildcard":
        return "*"
    key = variant(item("default")) if condition == "default" else variant(req)
    tag = etags.get(key)
    if tag and condition == "strong":
        return tag.removeprefix("W/")
    if tag and condition == "list":
        return '"other", W/' + tag.removeprefix("W/")
    return tag


def policy(req):
    age = 3600 if req["ref"] == SHAS[req["key"]] else 60
    return (f"max-age={age}, private, must-revalidate, "
            "stale-while-revalidate=60, stale-if-error=300, s-maxage=60")


def transport(req, fields, raw, etags):
    status = req["expected"]
    tag = fields.get("etag")
    if status >= 400:
        return (not ({"content-disposition", "x-commit-id", "content-transfer-encoding"} & fields.keys()),
                fields.get("cache-control") == "no-store", tag is None, None, None)
    variant_key = variant(req)
    token = tag and re.fullmatch(r'(?:W/)?"(?:[0-9a-f]{32}|[0-9a-f]{64})"', tag)
    strong = bool(token and not tag.startswith("W/"))
    stable = bool(token and etags.get(variant_key, tag) == tag and all(
        other != tag or key == variant_key for key, other in etags.items()))
    if stable and status == 200:
        etags.setdefault(variant_key, tag)
    cache = fields.get("cache-control") == policy(req)
    if status == 304:
        return "content-disposition" not in fields, cache, strong, stable, None
    name = prefix(req) + "." + ((req["ext"] or "tar.gz") if req["head"] else CODECS[req["ext"]])
    disposition = f'attachment; filename="{name}"'
    if req["head"]:
        disposition += "; filename*=UTF-8''" + quote(name, safe="")
    correct = (fields.get("content-disposition") == disposition
               and fields.get("x-commit-id", SHAS[req["key"]]) == SHAS[req["key"]])
    transfer = None if req["head"] else (fields.get("content-transfer-encoding") == "binary"
                                         and fields.get("content-length", str(len(raw))) == str(len(raw)))
    return correct, cache, strong, stable, transfer


def compare(req, raw, trees):
    if req["head"] or req["expected"] == 304:
        return not raw, None, None
    if req.get("plain"):
        return raw == b"Not Found\n", None, None
    if "error" in req:
        try:
            return ledger.decode(raw) == req["error"], None, None
        except (ValueError, RecursionError):
            return False, None, None
    parsed = git.decode(raw, CODECS[req["ext"]])
    if parsed is None:
        return False, False, False
    commit, observed = parsed
    expected = trees[selection(req)].copy()
    path = prefix(req) + "/" + git.LFS
    if path in expected and req.get("include_lfs", True):
        expected[path] = "file", False, git.OBJECT
    return observed == expected, True, commit == SHAS[req["key"]]


def media(req):
    if req["expected"] == 304:
        return ""
    if req["expected"] >= 400:
        return "text/plain" if req.get("plain") else "application/json"
    return "application/zip" if req["ext"] == "zip" else "application/octet-stream"


def project(req, status, media_ok, headers, body, schema_ok, commit_ok, name_ok, cache_ok, etag_ok, variant_ok,
            transfer_ok, condition_ok):
    row = common.project(req, status, media_ok, headers, body, schema_ok)
    download = req["expected"] == 200 and not req["head"]
    for key, value, needed in (("commit", commit_ok, download), ("filename", name_ok, True),
                                ("cache", cache_ok, True), ("etag", etag_ok, True),
                                ("variant", variant_ok, req["expected"] < 400), ("transfer", transfer_ok, download),
                                ("condition", condition_ok, bool(req["condition"]))):
        ledger.require(type(value) is bool if needed else value is None, "invalid archive " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not body or status == req["expected"], "inconsistent archive response")
    ledger.require(not download or not (body or commit_ok) or schema_ok, "missing archive contents")
    ledger.require(not condition_ok or status == req["expected"], "inconsistent conditional archive")
    return row


def observe(origin, credentials, pid, req, trees, etags):
    method, path = target(req, pid)
    headers = {"Accept": "*/*"}
    if req["role"] != "anonymous":
        headers["PRIVATE-TOKEN"] = credentials[req["role"]]
    supplied = validator(req, etags)
    if supplied:
        headers["If-None-Match"] = supplied
    status, fields, raw = exchange(origin, method, path, headers)
    exact, structure, commit = compare(req, raw, trees)
    body = exact and status == req["expected"]
    schema = (structure if not req["head"] else not raw) if req["expected"] == status == 200 else None
    if status != req["expected"] and commit is not None:
        commit = False
    media_ok = fields.get("content-type", "").split(";")[0] == media(req)
    # A wrong revision cannot seed the validator for a later selection.
    accepted = body and commit is True and media_ok and not npm.unexpected(fields)
    checks = transport(req, fields, raw, etags if accepted else etags.copy())
    conditional = (bool(supplied) and status == req["expected"]) if req["condition"] else None
    row = project(req, status, media_ok, npm.unexpected(fields), body, schema, commit, *checks, conditional)
    return row, [row, fields, ledger.digest(raw)]


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    rows, snapshots, etags = [], [], {}
    ledger.require(refs.observe(read_refs, REFS)[0], "wrong archive refs")
    lfs(origin, credentials["owner"], "GET")
    for req in requests(False):
        row, snapshot = observe(origin, credentials, ids["project"], req, handles["trees"], etags)
        rows.append(row)
        snapshots.append(snapshot)
    ledger.require(refs.observe(read_refs, REFS)[0], "changed archive refs")
    return rows, snapshots


def require_downloads(data):
    # A HEAD, a 304 and an error envelope must never stand in for an archive.
    for phase in ("initial", "reloaded"):
        verified = [req for req, row in zip(requests(False), data[phase], strict=True)
                    if not req["head"] and req["expected"] == row["status"] == 200 and row["media_ok"]
                    and row["schema_ok"] and row["body_ok"] and row["commit_ok"] and row["filename_ok"]
                    and not row["headers"]]
        required = {"branch", "tag", "directory", "file", "symlink", "array", "lfs-only", "pointer-only"}
        ledger.require({req["ext"] for req in verified} == CODECS.keys()
                       and {req["role"] for req in verified} == set(READERS)
                       and required <= {req["step"] for req in verified},
                       "missing positive archive observations")
