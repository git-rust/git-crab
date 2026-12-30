"""T02 latest pipeline, JUnit detail and summary on private push pipelines."""

from urllib.parse import quote, urlencode

import ledger
import pipelines_contract as ci
import rest
import rest_client as client
import rest_junit_fixture as fixture
import rest_npm as npm
import rest_protections as refs
import rest_snippet_notes as common

GROUP, GUEST, PATH = fixture.GROUP, "reportguest", fixture.PATH
BASE = "GET /projects/:id/pipelines/"
LATEST = BASE + "latest"
REPORT = BASE + ":pipeline_id/test_report"
SUMMARY = REPORT + "_summary"
ROUTES = {LATEST: "pipeline-latest", REPORT: "pipeline-tests", SUMMARY: "pipeline-summary"}
MODE = "single_engine_pipeline_reports"
FIXTURE = "private-pipeline-reports"
STATE = "empty-failed-filtered-and-multifile"
READERS = ("owner", "maintainer", "developer", "reporter")
ROLES = (*READERS, "guest", "outsider", "anonymous")
DENIED = ("outsider", "anonymous")
BROKEN = "JUnit XML parsing failed: 1:1: FATAL: Document is empty"
PINS = ledger.unique((path, sha) for sha, path in (
    ("c17a4d2a6bbbfa92108518c9b5e4a75e880863bd42fa973c91f66a1cb9d3e72a", "app/models/ci/build.rb"),
    ("43313cc9c35f855853b8aa115eceb5158ac291b2ca7dbd367c4cbedab7d33d85", "app/models/ci/pipeline.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("c898927d34ffc832a50d4eb9504baaf35e5e331e4b8e01e04b0e9ce59aa1420f", "app/policies/authz/job_artifact_access.rb"),
    ("c1cf17ca923d810c49afa98ff27800f35279b358bfa1a171b58ca55cc8ddabbb", "app/policies/authz/job_artifact_access_policy.rb"),
    ("55902d35ff2da033542b752310f480115397453bbf912a1632d79d16c2a25ff6", "app/policies/ci/job_artifact_policy.rb"),
    ("f30530579895104b6593145a3e7008bb254856f3e75d3e3d0abd7d44538d293d", "app/policies/ci/pipeline_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("cc7c0aa6fb2623e1b2b94dafa83a904b67d5806c359f4f9a32fd968d44a98a00", "app/serializers/test_case_entity.rb"),
    ("2a3812738a689cdd2e43f979a2949b992144d6cbdfe4cf96b155494e0676883a", "app/serializers/test_report_entity.rb"),
    ("b2f2685d07c83608a3ea4e4efe92870529fb50f6c9db9b0eb7d332fcaff46b29", "app/serializers/test_report_summary_entity.rb"),
    ("59266852c5882dcd0600797bce741cb8aaaa9f1173868d0272a758a10ece1ab9", "app/serializers/test_suite_entity.rb"),
    ("df7e62f22bc250ff84b4e5f56638fea6c995e167254333c5efcee2e53f522f1e", "app/serializers/test_suite_summary_entity.rb"),
    ("79dd4945303cff4cc0f43461b86cec7fdb740482ad02ad66354db16599f0b94c", "config/authz/permissions/pipeline/read.yml"),
    ("81973aac9527c031f520b2b80592ea1ef631fffd0d7d104d222a8e104188cc8a", "config/authz/permissions/pipeline_test_report/read.yml"),
    ("500ffa56e547d5b382360a7db3f3b6068651d3c507627c76972ba2bac9fce41f", "config/authz/permissions/pipeline_test_report_summary/read.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("7aae18ba534927f90d3aee8e8c6d73ee9884c79959302dcdbbb29126aabdc4db", "lib/api/ci/pipelines.rb"),
    ("a8b187bde858ba9d5e2dc39ad96022882c771f732dc9a1e81261afd2241370d2", "lib/api/entities/ci/pipeline.rb"),
    ("f109bcf28048c0bb604afd6343df6aadf81cfe60cbe5543420df16c1a6a3f7e3", "lib/api/entities/ci/pipeline_basic.rb"),
    ("972dbcd367aa858c493a66ff47811d21ed3020012c9a300f3e7ff31196b0ca9a", "lib/api/entities/ci/pipeline_with_metadata.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("9fefa8618b11a4e3bcd485363b79be61960a68db633e112b4264851fda6a1810", "lib/gitlab/ci/parsers/test/junit.rb"),
    ("525391574cd9c729670be54e9fdf300c681eaa9cd0d34b1af2f625741320cd97", "lib/gitlab/ci/reports/test_case.rb"),
    ("381b2635aae400894d270a2545d3c0c50c3d487cac1c34c5582dbd8c4fd88bcd", "lib/gitlab/ci/reports/test_report.rb"),
    ("65f581cc5c4209aec1baaf6d576b5c5368f4a57b2958b9d10bf04991eb3aabba", "lib/gitlab/ci/reports/test_report_summary.rb"),
    ("820be61ab0ea6140a02a5bd4aa4c345f62d51672078c739af31afb65d9a22c26", "lib/gitlab/ci/reports/test_suite.rb"),
    ("521359e364335eb30a9d7b05df80659664fb8809fdc8b921507ff545e369a87b", "lib/gitlab/ci/reports/test_suite_summary.rb"),
    ("56346b7e53e7f4038b856392752a0c604e7af9ccaaa15cc7a82d3681df36af53", "spec/fixtures/api/schemas/public_api/v4/pipeline/basic.json"),
    ("81020f22bc498e7d20d71c641108c393c9dd91958b78b85d37381613165bc7ce", "spec/fixtures/api/schemas/public_api/v4/pipeline/detail.json"),
    ("1b71390a17e5e23c4da4c7fcd8a3e382843f5b5eae707316a090c52c0ff2dfbe", "spec/fixtures/api/schemas/status/ci_detailed_status.json"),
    ("21b47b4342647413009b70304f167b15e05d27945a37c033b3e5b8c417d45b54", "spec/lib/gitlab/ci/parsers/test/junit_spec.rb"),
    ("4b4e4bd40dc0447f5eee2df24664f0bfbaca24778a4bb62a7ff4ffec5bea3bb9", "spec/requests/api/ci/pipelines_spec.rb"),
    ("b0619f3beab4c6a46453c73347678cc03feb420066a2e06441f39a250145e86b", "spec/requests/api/ci/runner/jobs_artifacts_spec.rb"),
    ("7d55bb2f2e750e7d1dd834e5fe109a1430128538c8781201b60d74dc4a5d0d64", "spec/requests/api/ci/runner/jobs_put_spec.rb"),
    ("9b4cfe12bf22b14c07fd8205569213dd752abfa45e34587aeb565211eb2b7bd3", "spec/requests/api/ci/runner/jobs_request_post_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE pipeline report source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[264].strip() == "mount ::API::Ci::Pipelines", "missing CI mount")
        if path == "lib/api/ci/pipelines.rb":
            for line, route in zip((157, 324, 347), ROUTES, strict=True):
                expected = "get '" + route.removeprefix("GET /projects/") + "',"
                ledger.require(raw.decode().splitlines()[line-1].strip().startswith(expected), "missing CE pipeline GET")


def item(route, step, role, revision, *, address="id", ref=None, status=200):
    if role in DENIED:
        status = 404
    return dict(id=route, step=step, role=role, revision=revision, address=address, ref=ref, expected=status)


def pair(step, role, revision, **options):
    for route in (REPORT, SUMMARY):
        yield item(route, step, role, revision, **options)


def requests(_restart):
    for role in ROLES:
        yield item(LATEST, "default", role, "mixed")
        yield item(LATEST, "branch", role, "topic", ref="topic/qa", address="path")
        yield from pair("main", role, "mixed")
        yield from pair("topic", role, "topic", address="path")
    # Repeat the same requests after the privileged and restricted views have both been cached.
    for role in reversed(ROLES):
        yield item(LATEST, "explicit", role, "mixed", ref="main", address="path")
        yield from pair("again", role, "mixed")
    for role in READERS:
        yield from pair("empty", role, "baseline", address="path")
        yield from pair("broken", role, "broken")
        yield from pair("missing", role, "missing", status=404)
        yield item(LATEST, "other", role, "broken", ref="topic/broken")
        yield item(LATEST, "missing", role, "missing", ref="absent", status=403)


def target(req, pid, pipelines):
    project = str(pid) if req["address"] == "id" else quote(PATH, safe="")
    path = f"/api/v4/projects/{project}/pipelines/"
    if req["id"] == LATEST:
        return path + "latest" + ("?" + urlencode({"ref": req["ref"]}) if req["ref"] else "")
    revision = req["revision"]
    number = max(pair[0] for pair in pipelines.values()) + 100 if revision == "missing" else pipelines[revision][0]
    return path + str(number) + "/" + req["id"].rsplit("/", 1)[1]


def case(name, status, duration, *, classname=None, file=None, output=None):
    return dict(status=status, name=name, classname=classname, file=file, execution_time=duration,
                system_output=output, stack_trace=None, recent_failures=None)


# Independent expectations in the CE status order, then descending execution time.
SUITES = {
    ("mixed", "unit"): (7.5, (
        case("read", "error", 0.25, output="offline"),
        case("bad", "failed", 1.0, classname="API", output="a & b\n\nSystem Out:\n\nout\n\nSystem Err:\n\nerr"),
        case("ok", "success", 0.5, classname="API", file="api.py"),
        case("ignored", "skipped", 0.0, output="later"),
    )),
    ("mixed", "audit"): (5.25, (
        case("policy", "success", 2.0, classname="Audit", output="System Out:\n\naudit log"),
    )),
    ("mixed", "lint"): (1.0, (
        case("check", "success", 0.875, file="check.py"),
        case("style", "success", 0.125, file="check.py"),
    )),
    ("topic", "unit"): (3.0, (
        case("ok", "success", 0.5, classname="API"),
        case("ok", "success", 0.25, classname="API"),
    )),
    ("broken", "invalid"): (0.0, ()),
}
ACCESS = {"audit": ("owner", "maintainer", "developer"), "lint": ("owner", "maintainer")}
COUNTS = ("success", "failed", "error", "skipped")


def counts(time, cases):
    return dict(total_time=time, total_count=len(cases), **{
        name + "_count": sum(c["status"] == name for c in cases) for name in COUNTS})


def report(req, jobs):
    suites, all_cases, duration = [], [], 0.0
    revision = req["revision"]
    summary = req["id"] == SUMMARY
    error = BROKEN if revision == "broken" else None
    for (key, name), (time, cases) in SUITES.items():
        if key != revision or req["role"] not in ACCESS.get(name, ROLES):
            continue
        suite = dict(name=name, suite_error=error, **counts(time, cases))
        if summary:
            suite["build_ids"] = [jobs[(key, name)]]
        else:
            suite["test_cases"] = list(cases)
        suites.append(suite)
        all_cases.extend(cases)
        duration += time
    total = counts(duration, all_cases)
    if summary:
        total = dict(total=dict(count=len(all_cases), time=duration, suite_error=error,
                                **{key: total[key + "_count"] for key in COUNTS}))
    return dict(total, test_suites=sorted(suites, key=lambda s: s["name"]))


def digest():
    plan = list(requests(False))
    pipelines = {key: (number, sha) for number, (key, sha) in enumerate(fixture.SHAS.items(), 101)}
    jobs = {key: index for index, key in enumerate(fixture.XML, 201)}
    expected = [report(req, jobs) for req in plan if req["id"] != LATEST and req["expected"] == 200]
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, fixture.manifest(), plan, expected,
                                        [target(req, 47, pipelines) for req in plan]]))


def number(value):
    return type(value) in (int, float) and value >= 0


def same_shape(actual, expected):
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(same_shape(actual[k], v) for k, v in expected.items()))
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            same_shape(a, e) for a, e in zip(actual, expected, strict=True))
    return number(actual) if type(expected) is float else type(actual) is type(expected)


def normalized(data):
    if not (isinstance(data, dict) and isinstance(data.get("test_suites"), list)
            and all(isinstance(s, dict) and isinstance(s.get("name"), str) for s in data["test_suites"])):
        return None
    return dict(data, test_suites=sorted(data["test_suites"], key=lambda s: s["name"]))


def crosscheck(detail, summary):
    # Compare independently returned aggregates including suite errors. Never infer counts from a failed GET.
    if detail is None or summary is None:
        return False
    total = summary["total"]
    if not isinstance(total, dict) or any(detail[k + "_count"] != total[k] for k in COUNTS):
        return False
    if detail["total_count"] != total["count"] or detail["total_time"] != total["time"]:
        return False
    if total["suite_error"] != next((s["suite_error"] for s in detail["test_suites"] if s["suite_error"]), None):
        return False

    def strip(rows, key):
        return [{k: v for k, v in suite.items() if k != key} for suite in rows["test_suites"]]

    return strip(detail, "test_cases") == strip(summary, "build_ids")


def broken_report(actual, expected):
    # Keep parser wording differences visible while requiring the real failed suite and zero counts.
    suite, = actual["test_suites"]
    message = suite["suite_error"]
    if not message.startswith("JUnit XML parsing failed: ") or not message.split(": ", 1)[1].strip():
        return False
    canonical = dict(actual, test_suites=[dict(suite, suite_error=BROKEN)])
    if "total" in actual:
        if actual["total"]["suite_error"] != message:
            return False
        canonical["total"] = dict(actual["total"], suite_error=BROKEN)
    return canonical == expected


def latest(row, revision, ids, handles, base, control):
    if not isinstance(row, dict):
        return False, False, False
    stamps = [ci.stamp(row.get(k)) for k in ("created_at", "started_at", "finished_at", "updated_at")]
    status = row.get("detailed_status")
    shape = (all(ci.positive(row.get(k)) for k in ("id", "iid", "project_id"))
             and all(isinstance(row.get(k), str) for k in ("ref", "sha", "status", "web_url", "before_sha"))
             and all(stamps) and isinstance(row.get("user"), dict) and isinstance(status, dict)
             and all(isinstance(status.get(k), str) for k in ("icon", "text", "label", "group", "tooltip", "favicon"))
             and type(status.get("has_details")) is bool and number(row.get("duration"))
             and "queued_duration" in row and (row["queued_duration"] is None or number(row["queued_duration"])))
    ref, _, state = fixture.PUSHES[revision]
    pipeline, sha = handles["pipelines"][revision]
    path = f"/{PATH}/-/pipelines/{pipeline}"
    before = fixture.SHAS["baseline"] if revision == "mixed" else "0" * 40
    identity = dict(id=pipeline, project_id=ids["project"], ref=ref, status=state, sha=sha, source="push")
    selected = ci.matches(row, identity)
    correct = (selected and shape and stamps[0] <= stamps[1] <= stamps[2]
               and stamps[0] <= stamps[3] and row["web_url"] == base + path
               and ci.matches(row, dict(before_sha=before, name=None, tag=False, archived=False, yaml_errors=None,
                                        committed_at=None, coverage=None))
               and ci.matches(status, dict(group=state, details_path=path))
               and ci.matches(row["user"], dict(id=ids["owner"], username="swap-lab"))
               and ledger.encode(row) == ledger.encode(control))
    return correct, shape, selected


def project(req, status, media_ok, headers, body, schema_ok, selection_ok, consistency_ok):
    row = common.project(req, status, media_ok, headers, body, schema_ok)
    matched = req["expected"] == status == 200
    for key, value, applies in (("selection", selection_ok, matched),
                                ("consistency", consistency_ok, matched and req["id"] == SUMMARY)):
        ledger.require(type(value) is bool if applies else value is None, "invalid pipeline " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not body or status == req["expected"], "wrong pipeline status")
    ledger.require(not matched or not body or (schema_ok and selection_ok), "inconsistent report")
    return row


def inspect(req, status, fields, raw, ids, handles, base, controls, details):
    shape = selected = consistent = None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = None
    revision, route = req["revision"], req["id"]
    detail_key = req["role"], req["step"], revision
    if status != req["expected"]:
        body = False
    elif status != 200:
        message = "404 Project Not Found" if req["role"] in DENIED else "403 Forbidden" if status == 403 else "404 Not found"
        body = data == {"message": message}
    elif route == LATEST:
        body, shape, selected = latest(data, revision, ids, handles, base, controls[revision])
    else:
        expected = report(req, handles["jobs"])
        actual = normalized(data)
        shape = same_shape(actual, expected)
        body = shape and actual == expected
        selected = actual is not None and [s["name"] for s in actual["test_suites"]] == [s["name"] for s in expected["test_suites"]]
        if route == REPORT:
            details[detail_key] = actual if shape else None
        else:
            consistent = shape and crosscheck(details.get(detail_key), actual)
            selected = selected and all(ci.matches(s, {"build_ids": e["build_ids"]})
                                        for s, e in zip(actual["test_suites"], expected["test_suites"], strict=True))
        if revision == "broken":
            selected = shape and broken_report(actual, expected)
    media = fields.get("content-type", "").split(";")[0] == "application/json"
    return project(req, status, media, npm.unexpected(fields), body, shape, selected, consistent)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    ledger.require(refs.observe(read_refs, handles["refs"])[0], "wrong pipeline refs")
    controls = fixture.verify(origin, credentials["owner"], ids["project"], handles)
    rows, snapshots, details = [], [], {}
    for req in requests(False):
        path = target(req, ids["project"], handles["pipelines"])
        status, fields, raw = client.resource_exchange(origin, credentials[req["role"]], "GET", path, None)
        row = inspect(req, status, fields, raw, ids, handles, origin.base, controls, details)
        rows.append(row)
        snapshots.append([row, fields, ledger.digest(raw)])
    ledger.require(refs.observe(read_refs, handles["refs"])[0] and controls ==
                   fixture.verify(origin, credentials["owner"], ids["project"], handles), "changed pipeline controls")
    return rows, snapshots


def require_reports(data):
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(False), data[phase], strict=True):
            if req["role"] in READERS and req["expected"] == 200:
                parser = req["revision"] == "broken" and req["id"] in (REPORT, SUMMARY)
                ledger.require(row["status"] == 200 and (parser or row["body_ok"]) and row["schema_ok"] and row["selection_ok"]
                               and row["consistency_ok"] is not False and not row["headers"] and row["media_ok"],
                               "missing positive pipeline observations")
