"""T02 job artifact retention, project expiry, archive deletion and erasure."""

from datetime import datetime, timezone
from urllib.parse import quote

import ledger
import rest
import rest_cleanup_fixture as fixture
import rest_client as client
import rest_protections as refs
import rest_snippet_notes as common

GROUP, GUEST, PATH = fixture.GROUP, "cleanupguest", fixture.PATH
KEEP = "POST /projects/:id/jobs/:job_id/artifacts/keep"
REMOVE = "DELETE /projects/:id/jobs/:job_id/artifacts"
ERASE = "POST /projects/:id/jobs/:job_id/erase"
BULK = "DELETE /projects/:id/artifacts"
ROUTES = {KEEP: "job-keep", REMOVE: "job-remove", ERASE: "job-erase", BULK: "project-expire"}
MODE = "single_engine_artifact_cleanup"
FIXTURE = "private-artifact-cleanup"
STATE = "kept-expired-deleted-and-erased"
WRITERS = ("owner", "maintainer")
DENIED = dict(reporter=403, guest=403, outsider=404, anonymous=401)
ROLES = (*WRITERS, "developer", *DENIED)
READBACK = {KEEP: (fixture.LATEST, fixture.TOPIC), REMOVE: (fixture.SIDECAR,),
            ERASE: (fixture.FAILED, fixture.RETIRED), BULK: (fixture.OLD,)}
ERRORS = {401: ("401 Unauthorized", "Credentials required"),
          403: ("403 Forbidden", "403 Forbidden - Job is not erasable!", "Insufficient permissions", "Write access required"),
          404: ("404 Project Not Found", "404 Not found", "Not found")}
PINS = ledger.unique((path, sha) for sha, path in (
    ("c17a4d2a6bbbfa92108518c9b5e4a75e880863bd42fa973c91f66a1cb9d3e72a", "app/models/ci/build.rb"),
    ("38a0fbdfde4a0170f7ede0c8bc300f94e50e55c09f396b81b2e758b9e1eab1ed", "app/models/ci/job_artifact.rb"),
    ("43313cc9c35f855853b8aa115eceb5158ac291b2ca7dbd367c4cbedab7d33d85", "app/models/ci/pipeline.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("36e98c282e513b01ea8fa80129b61612b650d642b0fe375ef6d717456552f2c0", "app/policies/ci/build_policy.rb"),
    ("55902d35ff2da033542b752310f480115397453bbf912a1632d79d16c2a25ff6", "app/policies/ci/job_artifact_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("dad6be363e93f1a4695a1f4de731d21bcd94270b85c3c39711f97b079499cfd5", "app/services/ci/build_erase_service.rb"),
    ("0136042cdb8148815ec45f733bfc041d3c8b026c211a4e8cba42d6273d1ea6a9", "app/services/ci/job_artifacts/delete_project_artifacts_service.rb"),
    ("8a2e2e840e9943d775bf5e3c139b82280236fe2f8752ed853939a906d53b8a25", "app/services/ci/job_artifacts/delete_service.rb"),
    ("7bd141bd7e8677dc8d3108b9b13d04574f279e0937621f37ba80d91644ae1af2", "app/services/ci/job_artifacts/expire_project_build_artifacts_service.rb"),
    ("2762f36144380e8923a9ccfb0841d1d177c2612bc8ea53ee23e7db05b7745201", "app/workers/ci/job_artifacts/expire_project_build_artifacts_worker.rb"),
    ("a80a0869f3b9e76579702cdb673197b636a2b0f29097bd685be4af2e39d49fba", "config/authz/permissions/artifact/delete.yml"),
    ("1489834eff33b51810fede9839b084151b79b07bd1d1ae8f1e33643ccda49099", "config/authz/permissions/job/erase.yml"),
    ("16e4e742eca37071c732b66519aace5497c643333729a1167939968a40a539b8", "config/authz/permissions/job/read.yml"),
    ("0b8456e012b8f64105a106465d9a58ebb70982b5599d3a3b6b72eae4f0fabd53", "config/authz/permissions/job_artifact/delete.yml"),
    ("31fd726defc3364938fb8719dfff6b8cc0642e3403ff5452551327004be59c8e", "config/authz/permissions/job_artifact/preserve.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("60607627d3a9601c855ed74cc587e65e5109030d5a82300a2cda67b850f39cba", "lib/api/ci/job_artifacts.rb"),
    ("6f4bd42909d8ed12ac33e0751badc06483100d13be159d3c52ee05a9630fa6a9", "lib/api/ci/jobs.rb"),
    ("71f29f8f1a55888c1f6bfbe6b8126bba427293eb9be370ae5505d45e2c72860f", "lib/api/entities/ci/job.rb"),
    ("ee88cd749653b305148cfb951ef6d3f0973092d5eec6776d65642ccf68f3b089", "lib/api/entities/ci/job_basic.rb"),
    ("f109bcf28048c0bb604afd6343df6aadf81cfe60cbe5543420df16c1a6a3f7e3", "lib/api/entities/ci/pipeline_basic.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("cdad0e902e28ad8316da8d898116665472057c1d997ad8fb4cb8db7c62960216", "spec/requests/api/ci/job_artifacts_spec.rb"),
    ("812ad34fb60da1718f955268ed932420150a2e4e5fc4b7697da8a645a182756d", "spec/requests/api/ci/jobs_spec.rb"),
    ("b0619f3beab4c6a46453c73347678cc03feb420066a2e06441f39a250145e86b", "spec/requests/api/ci/runner/jobs_artifacts_spec.rb"),
    ("7d55bb2f2e750e7d1dd834e5fe109a1430128538c8781201b60d74dc4a5d0d64", "spec/requests/api/ci/runner/jobs_put_spec.rb"),
    ("9b4cfe12bf22b14c07fd8205569213dd752abfa45e34587aeb565211eb2b7bd3", "spec/requests/api/ci/runner/jobs_request_post_spec.rb"),
    ("014e9eb48a4bbc387633649288ace1e74020943a5a0a4a396a94182ce33469d1", "spec/requests/api/ci/runner/jobs_trace_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE cleanup source")
        if path == "lib/api/api.rb":
            for line, name in ((258, "JobArtifacts"), (260, "Jobs")):
                ledger.require(raw.decode().splitlines()[line-1].strip() == "mount ::API::Ci::" + name, "missing CI mount")
        for line, route in ((330, KEEP), (357, REMOVE), (243, ERASE), (386, BULK)):
            if path == "lib/api/ci/" + ("jobs" if route == ERASE else "job_artifacts") + ".rb":
                method, suffix = route.split(" /projects/")
                expected = method.lower() + " '" + suffix + "'"
                ledger.require(raw.decode().splitlines()[line-1].strip().startswith(expected), "missing CE cleanup route")


def item(route, role, step, key, expected, *, effect=None, path=False, read=False):
    return dict(id=route, role=role, step=step, key=key, expected=expected, effect=effect, path=path, read=read)


def requests(reloaded):
    if not reloaded:
        for route in ROUTES:
            for role, status in DENIED.items():
                yield item(route, role, "denied", fixture.OLD, status)
            if route != KEEP:
                yield item(route, "developer", "denied", fixture.OLD, 403, path=True)
            if route != BULK:
                yield item(route, "owner", "missing", fixture.OLD, 404)
        yield item(ERASE, "developer", "other-actor", fixture.TOPIC, 403)
        yield item(KEEP, "developer", "old", fixture.OLD, 200, effect="keep", path=True)
        yield item(KEEP, "maintainer", "latest", fixture.LATEST, 200, effect="keep")
        yield item(KEEP, "owner", "topic", fixture.TOPIC, 200, effect="keep", path=True)
        yield item(KEEP, "owner", "repeat", fixture.TOPIC, 200)
        yield item(BULK, "maintainer", "release", fixture.OLD, 202, effect="bulk", path=True)
        yield item(BULK, "owner", "repeat", fixture.OLD, 202)
        yield item(KEEP, "owner", "collected", fixture.OLD, 404)
        yield item(REMOVE, "maintainer", "delete", fixture.SIDECAR, 204, effect="remove", path=True)
        yield item(REMOVE, "owner", "repeat", fixture.SIDECAR, 204)
        yield item(KEEP, "developer", "deleted", fixture.SIDECAR, 404)
        yield item(ERASE, "owner", "archive", fixture.FAILED, 201, effect="erase")
        yield item(ERASE, "maintainer", "log", fixture.RETIRED, 201, effect="erase", path=True)
        yield item(ERASE, "owner", "repeat", fixture.FAILED, 403)
        yield item(KEEP, "maintainer", "erased", fixture.FAILED, 404)
    for route, keys in READBACK.items():
        for role in ROLES:
            status = {"anonymous": 401, "outsider": 404}.get(role, 200)
            for key in keys:
                yield item(route, role, "stored." + key[0], key, status, path=role != "owner", read=True)


def target(req, pid, jobs):
    project = quote(PATH, safe="") if req["path"] else str(pid)
    number = jobs[req["key"]]
    if req["step"] == "missing":
        number = max(jobs.values()) + 100000
    route = "/projects/:id/jobs/:job_id" if req["read"] else req["id"].split(" ", 1)[1]
    return "/api/v4" + route.replace(":id", project).replace(":job_id", str(number))


def digest():
    jobs = {key: n for n, key in enumerate(fixture.KEYS, 101)}
    plan = [(req, target(req, 47, jobs)) for restart in (False, True) for req in requests(restart)]
    logs = [ledger.digest(fixture.trace(key)) for key in fixture.KEYS]
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, fixture.source.manifest(), fixture.EXPIRY,
                                        fixture.JOB_FIELDS, logs, ERRORS, plan]))


def project(req, status, media, headers, body, shape, selected, persisted, envelope):
    row = common.project(req, status, media, headers, body, shape)
    matched = status == req["expected"] and status in (200, 201)
    for key, value, applies in (("selection", selected, matched), ("persisted", persisted, True),
                                ("envelope", envelope, True)):
        ledger.require(type(value) is bool if applies else value is None, "invalid artifact " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not body or status == req["expected"], "inconsistent artifact status")
    ledger.require(not matched or body == selected and (not selected or shape), "inconsistent artifact selection")
    ledger.require(not envelope or not headers, "unexpected cleanup headers")
    if envelope:
        ledger.require(status in (200, 201, 202, 204, 401, 403, 404), "unknown cleanup envelope")
        ledger.require(media == body if status == req["expected"] == 202 else media, "wrong cleanup media")
        ledger.require(not matched or shape, "invalid cleanup job envelope")
    return row


def inspect(req, status, fields, raw, record, persisted):
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = None
    shape = selected = None
    headers = sorted(set(fields) - {"content-type"})
    media = fields.get("content-type", "").split(";")[0] == "application/json"
    if status == 204:
        media = "content-type" not in fields
        envelope = media and not raw
    elif status == 202:
        envelope = (media and data == {"message": "202 Accepted"}) or ("content-type" not in fields and not raw)
    elif status in ERRORS:
        envelope = media and any(data == {"message": m} for m in ERRORS[status])
    else:
        envelope = status in (200, 201) and media and fixture.shape(data)
    if status != req["expected"]:
        body = False
    elif status in (200, 201):
        shape = fixture.shape(data)
        body = selected = shape and ledger.encode(data) == ledger.encode(record)
    elif status == 202:
        body = data == {"message": "202 Accepted"}
    elif status == 204:
        body = not raw
    else:
        message = {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not found"}[status]
        if req["role"] == "outsider":
            message = "404 Project Not Found"
        if req["id"] == ERASE and req["step"] == "repeat":
            message = "403 Forbidden - Job is not erasable!"
        body = data == {"message": message}
    return project(req, status, media, headers, body, shape, selected, persisted, envelope and not headers)


def audit(origin, owner, pid, handles, read_refs, records):
    ledger.require(refs.observe(read_refs, handles["refs"])[0], "changed cleanup refs")
    current = fixture.jobs(origin, owner, pid, handles)
    ledger.require(fixture.transition(records, current), "changed cleanup inventory")
    fixture.verify(origin, owner, pid, current, fixture.KEYS)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    pid, owner = ids["project"], credentials["owner"]
    reloaded = "records" in handles
    records = fixture.jobs(origin, owner, pid, handles)
    if reloaded:
        ledger.require(fixture.transition(handles["records"], records),
                       "cleanup not persisted across restart")
    else:
        ledger.require(all(fixture.fresh(row, key, ids, handles, origin.base) for key, row in records.items()),
                       "wrong initial artifact inventory")
    audit(origin, owner, pid, handles, read_refs, records)
    rows, snapshots = [], []
    for req in requests(reloaded):
        if req["read"] and not snapshots and not reloaded:
            audit(origin, owner, pid, handles, read_refs, records)
        method = "GET" if req["read"] else req["id"].split(" ", 1)[0]
        path = target(req, pid, handles["jobs"])
        start = datetime.now(timezone.utc)
        status, fields, raw = client.resource_exchange(origin, credentials[req["role"]], method, path,
                                                      {} if method == "POST" else None)
        end = datetime.now(timezone.utc)
        persisted = True
        key = req["key"]
        if not req["read"]:
            fetch = fixture.collect if req["effect"] == "bulk" else fixture.jobs
            current = fetch(origin, owner, pid, handles)
            persisted = fixture.transition(records, current, req["effect"], key, start, end)
            fixture.verify(origin, owner, pid, current, fixture.KEYS if req["id"] == BULK else (key,))
            records = current
        row = inspect(req, status, fields, raw, records[key], persisted)
        rows.append(row)
        if req["read"]:
            snapshots.append([row, fields, ledger.digest(raw)])
    audit(origin, owner, pid, handles, read_refs, records)
    handles["records"] = records
    return rows, snapshots


def require_cleanup(data):
    ledger.require(data["unchanged"], "unstable cleanup evidence")
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(phase == "reloaded"), data[phase], strict=True):
            ledger.require(row["persisted_ok"] and row["envelope_ok"] and not row["headers"],
                           "missing cleanup readback or invalid response")
            if req["role"] == "guest" and row["status"] in (403, 404):
                continue
            ledger.require(row["status"] == req["expected"], "missing cleanup status")
            if row["status"] in (200, 201):
                ledger.require(row["media_ok"] and row["body_ok"] and row["selection_ok"] and row["schema_ok"],
                               "missing cleanup result")
            if row["status"] == 204:
                ledger.require(row["media_ok"] and row["body_ok"], "unexpected cleanup content")
