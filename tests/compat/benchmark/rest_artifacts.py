"""T02 project job artifacts by ref, using the latest successful pipeline."""

from urllib.parse import quote, urlencode

import ledger
import rest
import rest_artifact_fixture as fixture
import rest_npm as npm
import rest_protections as refs
import rest_snippet_notes as common

GROUP, GUEST, PATH = fixture.GROUP, "jobartguest", fixture.PATH
BASE = "GET /projects/:id/jobs/artifacts/:ref_name/"
DOWNLOAD, RAW = BASE + "download", BASE + "raw/*artifact_path"
ROUTES = {DOWNLOAD: "job-archive", RAW: "job-raw"}
MODE = "single_engine_job_artifacts"
FIXTURE = "private-job-artifacts"
STATE = "two-successes-topic-and-failed-tip"
READERS = ("owner", "maintainer", "developer", "reporter")
ROLES = (*READERS, "guest", "outsider", "anonymous")
DEFAULT = ("latest", "producer")
PINS = ledger.unique((path, sha) for sha, path in (
    ("c17a4d2a6bbbfa92108518c9b5e4a75e880863bd42fa973c91f66a1cb9d3e72a", "app/models/ci/build.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("89c3c86ae1051f05457bd7596690c12e7ecb52f65388135f10987f7045b86f00", "config/authz/permissions/job_artifact/download.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("60607627d3a9601c855ed74cc587e65e5109030d5a82300a2cda67b850f39cba", "lib/api/ci/job_artifacts.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("71af9827ab1065f99b283ea825140af2b193d99d0cb455b44956ad8ad05b5155", "lib/gitlab/ci/build/artifacts/path.rb"),
    ("100b99dbebb8bf7427aef031bfe97b213048af11469114d4939a6bafd24bfa16", "lib/gitlab/workhorse.rb"),
    ("cdad0e902e28ad8316da8d898116665472057c1d997ad8fb4cb8db7c62960216", "spec/requests/api/ci/job_artifacts_spec.rb"),
    ("b0619f3beab4c6a46453c73347678cc03feb420066a2e06441f39a250145e86b", "spec/requests/api/ci/runner/jobs_artifacts_spec.rb"),
    ("7d55bb2f2e750e7d1dd834e5fe109a1430128538c8781201b60d74dc4a5d0d64", "spec/requests/api/ci/runner/jobs_put_spec.rb"),
    ("9b4cfe12bf22b14c07fd8205569213dd752abfa45e34587aeb565211eb2b7bd3", "spec/requests/api/ci/runner/jobs_request_post_spec.rb"),
    ("4253d2b0eaae48257d7637b8ee8337bde6fa780359d7aa42f1ffd17b6c6ec9c6", "workhorse/internal/artifacts/entry.go"),
    ("b9db32970c4d64e45b17644e66462505d34012ef6db4c6ca932ee91981e76435", "workhorse/internal/artifacts/entry_test.go"),
    ("e92861bdf3d35daefca895d17748b2a38a6f2600d6e2e2aeb5e8d7d002183783", "workhorse/internal/headers/content_headers.go"),
    ("59559ffe96ebc849b3f02ea68486677e25afbdf4553941b6d0a4980998620519", "workhorse/internal/senddata/contentprocessor/contentprocessor.go"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
    ("67e4007547c92fe52fd1ee1de50f8ebd521187876790ed58de258a42fd30d7ad", "workhorse/internal/zipartifacts/entry.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE job artifact source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[257].strip() == "mount ::API::Ci::JobArtifacts",
                           "missing job artifacts mount")
        if path == "lib/api/ci/job_artifacts.rb":
            for number, route in zip((78, 138), ROUTES, strict=True):
                expected = "get '" + route.removeprefix("GET /projects/") + "',"
                ledger.require(raw.decode().splitlines()[number - 1].strip() == expected, "missing CE artifact GET")


def item(route, step, *, role="reporter", key=DEFAULT, ref="main", path=fixture.MEMBER, status=200,
         condition=None, address="id", **options):
    if role not in READERS:
        status = 403 if role == "guest" else 404
        options["error"] = {"message": "403 Forbidden" if role == "guest" else "404 Project Not Found"}
    if status == 404 and "error" not in options and not options.get("absent"):
        options["error"] = {"message": "404 Job Not Found" if options.get("recent") else "404 Not found"}
    return dict(id=route, role=role, step=step, key=key, ref=ref, path=path if route == RAW else None,
                expected=status, condition=condition, address=address, **options)


def requests(_restart):
    for route in ROUTES:
        for role in ROLES:
            yield item(route, "main", role=role)
            yield item(route, "again", role=role, address="path", recent=False)
            yield item(route, "cached", role=role, status=304, condition="same")
            yield item(route, "stale", role=role, condition="old")
        yield item(route, "sidecar", key=("latest", "sidecar"))
        yield item(route, "feature", key=("topic", "producer"), ref=fixture.FEATURE, address="path")
        yield item(route, "recent", recent=True)
        yield item(route, "no-fallback", key=("old", "retired"), status=404)
        yield item(route, "retired", key=("old", "retired"), recent=True)
        yield item(route, "retired-cached", key=("old", "retired"), recent=True, condition="same", status=304)
        yield item(route, "missing-job", job="absent", status=404)
        yield item(route, "no-recent", job="absent", recent=True, status=404)
        yield item(route, "missing-ref", ref="absent", status=404)
        yield item(route, "sha", ref=fixture.SHAS["latest"], status=404)
        yield item(route, "no-job", job=None, status=400, error={"error": "job is missing"})
        yield item(route, "bad-recent", recent="invalid", status=400,
                   error={"error": "search_recent_successful_pipelines is invalid"})
    yield item(DOWNLOAD, "proxy", mode="proxy")
    yield item(DOWNLOAD, "direct", mode="direct")
    yield item(DOWNLOAD, "bad-mode", mode="invalid", status=400,
               error={"error": "download_mode does not have a valid value"})
    yield item(RAW, "nested", path=fixture.NESTED)
    yield item(RAW, "nested-cached", path=fixture.NESTED, condition="same", status=304)
    yield item(RAW, "wrong-path-tag", path=fixture.NESTED, condition="root")
    yield item(RAW, "empty", path=fixture.EMPTY)
    yield item(RAW, "missing-entry", path="build/absent.bin", status=404, absent=True)


def target(req, pid):
    project = str(pid) if req["address"] == "id" else quote(PATH, safe="")
    ref = quote(req["ref"], safe="")
    suffix = "download" if req["id"] == DOWNLOAD else "raw/" + quote(req["path"])
    params = {"job": req.get("job", req["key"][1])}
    if params["job"] is None:
        params.clear()
    if "recent" in req:
        params["search_recent_successful_pipelines"] = str(req["recent"]).lower()
    if "mode" in req:
        params["download_mode"] = req["mode"]
    query = "?" + urlencode(params) if params else ""
    return f"/api/v4/projects/{project}/jobs/artifacts/{ref}/{suffix}" + query


def digest():
    plan = list(requests(False))
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, fixture.manifest(), plan,
                                        [target(req, 47) for req in plan]]))


def etag(key, path):
    value = ledger.digest(fixture.archive(key))
    if path:
        value = ledger.digest((value + ":" + path).encode())
    return '"' + value + '"'


def supplied(req):
    if req["condition"] == "old":
        return etag(("old", "producer"), req["path"])
    if req["condition"] == "root":
        return etag(req["key"], fixture.MEMBER)
    if req["condition"] == "same":
        return etag(req["key"], req["path"])
    return None


def compare(req, raw):
    if req["expected"] == 304:
        return not raw
    if req.get("absent"):
        return raw == b"404 page not found\n"
    if "error" in req:
        try:
            return ledger.decode(raw) == req["error"]
        except (ValueError, RecursionError):
            return False
    key = req["key"]
    expected = fixture.archive(key) if req["id"] == DOWNLOAD else fixture.files(key)[req["path"]]
    return raw == expected


def project(req, status, media_ok, headers, body, schema_ok, etag_ok, filename_ok, transfer_ok):
    row = common.project(req, status, media_ok, headers, body, schema_ok)
    for key, value in (("etag", etag_ok), ("filename", filename_ok), ("transfer", transfer_ok)):
        ledger.require(type(value) is bool, "invalid artifact " + key)
        row[key + "_ok"] = value
        if not value:
            row["differences"].append(key)
    ledger.require(not body or status == req["expected"], "wrong artifact status")
    ledger.require(schema_ok is None or not body or schema_ok, "wrong artifact bytes")
    return row


def inspect(req, status, fields, raw):
    expected = req["expected"]
    media, name, transfer = "application/octet-stream", None, None
    tag = etag(req["key"], req["path"]) if expected < 400 else None
    if expected == 304:
        media = ""
    elif expected >= 400:
        media = "text/plain" if req.get("absent") else "application/json"
    elif req["id"] == DOWNLOAD:
        name = 'attachment; filename="artifacts.zip"; filename*=UTF-8\'\'artifacts.zip'
        transfer = "binary"
    else:
        name = 'attachment; filename="' + req["path"].split("/")[-1] + '"'
    body = status == expected and compare(req, raw)
    schema = None
    if expected == status == 200:
        if req["id"] == DOWNLOAD:
            schema = fixture.layout(raw, req["key"])
        else:
            schema = len(raw) == len(fixture.files(req["key"])[req["path"]])
    framed = fields.get("content-length", str(len(raw))) == str(len(raw))
    return project(req, status, fields.get("content-type", "").split(";")[0] == media,
                   npm.unexpected(fields), body, schema, fields.get("etag") == tag,
                   fields.get("content-disposition") == name,
                   fields.get("content-transfer-encoding") == transfer and framed)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    ledger.require(refs.observe(read_refs, handles["refs"])[0], "wrong artifact refs")
    pid = ids["project"]
    fixture.verify(origin, credentials["owner"], pid, handles)
    rows, snapshots = [], []
    for req in requests(False):
        headers = {"Accept": "*/*"}
        if req["role"] != "anonymous":
            headers["PRIVATE-TOKEN"] = credentials[req["role"]]
        if req["condition"]:
            headers["If-None-Match"] = supplied(req)
        status, fields, raw = fixture.exchange(origin, "GET", target(req, pid), headers)
        row = inspect(req, status, fields, raw)
        rows.append(row)
        snapshots.append([row, fields, ledger.digest(raw)])
    ledger.require(refs.observe(read_refs, handles["refs"])[0], "changed artifact refs")
    fixture.verify(origin, credentials["owner"], pid, handles)
    return rows, snapshots


def require_downloads(data):
    # The CE header contract has separate verdicts from the exact ZIP and entry bytes.
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(False), data[phase], strict=True):
            if req["expected"] == 200:
                ledger.require(row["status"] == 200 and row["body_ok"] and row["schema_ok"] and row["etag_ok"]
                               and not row["headers"], "missing positive job artifact observations")
