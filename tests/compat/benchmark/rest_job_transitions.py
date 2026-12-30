"""T02 project job actions with independent latest and full attempt histories."""

from urllib.parse import quote

import ledger
import pipelines_contract as ci
import rest
import rest_attempt_fixture as fixture
import rest_client as client
import rest_protections as refs
import rest_snippet_notes as common
import runner_data as runner

GROUP, GUEST, PATH = fixture.GROUP, "attemptguest", fixture.PATH
JOB = "POST /projects/:id/jobs/:job_id/"
PLAY, CANCEL, RETRY = (JOB + action for action in ("play", "cancel", "retry"))
PIPELINE = "POST /projects/:id/pipelines/:pipeline_id/retry"
ROUTES = {PLAY: "job-play", CANCEL: "job-cancel", RETRY: "job-retry", PIPELINE: "pipeline-retry"}
DOMAINS = {route: "W07" if route == PIPELINE else "W07R" for route in ROUTES}
MODE = "single_engine_job_transitions"
FIXTURE = "private-job-attempts"
STATE = "manual-played-and-retried"
WRITERS = ("owner", "maintainer", "developer")
DENIED = dict(reporter=403, guest=403, outsider=404, anonymous=401)
ROLES = (*WRITERS, *DENIED)
MANUAL = ("manual",)
CANCELED = ("canceled",)
RESTORED = (*CANCELED, "manual")
PLAYED = (*CANCELED, "pending")
STOPPED = (*CANCELED, "canceled")
RETRIED = (*STOPPED, "pending")
INDEX = {CANCEL: 0, PLAY: 1, RETRY: 2}
PINS = ledger.unique((path, sha) for sha, path in (
    ("c17a4d2a6bbbfa92108518c9b5e4a75e880863bd42fa973c91f66a1cb9d3e72a", "app/models/ci/build.rb"),
    ("43313cc9c35f855853b8aa115eceb5158ac291b2ca7dbd367c4cbedab7d33d85", "app/models/ci/pipeline.rb"),
    ("7401ae31e7e34593c9a65cbd808c0dcc66cee619fd2bb856f1be3698aef05964", "app/models/ci/processable.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("36e98c282e513b01ea8fa80129b61612b650d642b0fe375ef6d717456552f2c0", "app/policies/ci/build_policy.rb"),
    ("f30530579895104b6593145a3e7008bb254856f3e75d3e3d0abd7d44538d293d", "app/policies/ci/pipeline_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("2951de5f73c0e52511b757a428a3a3ff1f794f4573fe71ab56fd5cefadce2430", "app/services/ci/build_cancel_service.rb"),
    ("4af8fcb05591005120beb332e662064152c857d541634128ad8db33ecc2744b6", "app/services/ci/clone_job_service.rb"),
    ("77f6fbc382fe1e1745a9a22b83dba7dba41a42c108507e81a68c2220bfb8b384", "app/services/ci/play_build_service.rb"),
    ("94c577dbb68a1b664bab7a776949b85c2bfb401c1c3db7fea6350cb9a09522f7", "app/services/ci/retry_job_service.rb"),
    ("292f284eede22db13204da83a316c34363f4d87b518fd49977fa33f600ca1520", "app/services/ci/retry_pipeline_service.rb"),
    ("29112aa55000f161cc2f88e7b1ac2eefdf2c92f610e23a317f74c376f2bc9140", "config/authz/permissions/job/cancel.yml"),
    ("71ee28a3e2a435ef202d9537800616adce450be119bca03da9bfa286c479393c", "config/authz/permissions/job/play.yml"),
    ("16e4e742eca37071c732b66519aace5497c643333729a1167939968a40a539b8", "config/authz/permissions/job/read.yml"),
    ("5172de2b6f1ea0e841e8b89f98c651be2fbacf8e89c517a3e1b78078216e9bf2", "config/authz/permissions/job/retry.yml"),
    ("79dd4945303cff4cc0f43461b86cec7fdb740482ad02ad66354db16599f0b94c", "config/authz/permissions/pipeline/read.yml"),
    ("d222f11e2b3a0797dc9274677a4dec1c092fba46d213085c6e206619c6da9d37", "config/authz/permissions/pipeline/retry.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("6f4bd42909d8ed12ac33e0751badc06483100d13be159d3c52ee05a9630fa6a9", "lib/api/ci/jobs.rb"),
    ("7aae18ba534927f90d3aee8e8c6d73ee9884c79959302dcdbbb29126aabdc4db", "lib/api/ci/pipelines.rb"),
    ("71f29f8f1a55888c1f6bfbe6b8126bba427293eb9be370ae5505d45e2c72860f", "lib/api/entities/ci/job.rb"),
    ("ee88cd749653b305148cfb951ef6d3f0973092d5eec6776d65642ccf68f3b089", "lib/api/entities/ci/job_basic.rb"),
    ("a8b187bde858ba9d5e2dc39ad96022882c771f732dc9a1e81261afd2241370d2", "lib/api/entities/ci/pipeline.rb"),
    ("f109bcf28048c0bb604afd6343df6aadf81cfe60cbe5543420df16c1a6a3f7e3", "lib/api/entities/ci/pipeline_basic.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("812ad34fb60da1718f955268ed932420150a2e4e5fc4b7697da8a645a182756d", "spec/requests/api/ci/jobs_spec.rb"),
    ("4b4e4bd40dc0447f5eee2df24664f0bfbaca24778a4bb62a7ff4ffec5bea3bb9", "spec/requests/api/ci/pipelines_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE job action source")
        if path == "lib/api/api.rb":
            for line, name in ((260, "Jobs"), (265, "Pipelines")):
                ledger.require(raw.decode().splitlines()[line-1].strip() == "mount ::API::Ci::" + name, "missing CI mount")
        for line, route in ((285, PLAY), (167, CANCEL), (207, RETRY), (446, PIPELINE)):
            if path == "lib/api/ci/" + ("pipelines" if route == PIPELINE else "jobs") + ".rb":
                expected = "post '" + route.removeprefix("POST /projects/") + "',"
                ledger.require(raw.decode().splitlines()[line-1].strip().startswith(expected), "missing CE job action")


def action(route, role, step, states, *, change=None, status=None, address="id", attempt=-1):
    return dict(id=route, role=role, step=step, states=states, change=change, address=address, read=False,
                key=role if role in WRITERS else "owner", attempt=attempt,
                expected=DENIED.get(role, status or (200 if route == PLAY else 201)))


def requests(reloaded):
    if not reloaded:
        for role in DENIED:
            for route in (PLAY, CANCEL):
                yield action(route, role, "denied", MANUAL)
        for role in WRITERS:
            for route in ROUTES:
                yield action(route, role, "missing", MANUAL, status=404)
            yield action(CANCEL, role, "manual", CANCELED, change="cancel")
            yield action(CANCEL, role, "again", CANCELED, address="path")
            if role == "owner":
                for denied in DENIED:
                    for route in (RETRY, PIPELINE):
                        yield action(route, denied, "denied", CANCELED)
            yield action(PIPELINE, role, "restore", RESTORED, change="clone", address="path")
            yield action(PLAY, role, "start", PLAYED, change="play", address="path")
            yield action(PLAY, role, "again", PLAYED, status=400)
            yield action(CANCEL, role, "force", PLAYED, status=403 if role == "developer" else 201)
            yield action(CANCEL, role, "pending", STOPPED, change="cancel")
            yield action(RETRY, role, "clone", RETRIED, change="clone", address="path")
            yield action(RETRY, role, "pending", RETRIED, status=403)
            yield action(RETRY, role, "superseded", RETRIED, status=403, attempt=1)
            yield action(CANCEL, role, "original", RETRIED, attempt=0, address="path")
            yield action(PIPELINE, role, "again", RETRIED)
    # Reads keep the selector of the action that produced each stored attempt.
    for key in WRITERS:
        for role in ROLES:
            for route in ROUTES:
                denied = role in ("outsider", "anonymous")
                status = 401 if role == "anonymous" and route != PIPELINE else 404 if denied else 200
                yield dict(id=route, role=role, step="stored." + key, expected=status, states=RETRIED,
                           change=None, address="path" if role == key else "id", read=True, key=key)


def target(req, pid, number, job_ids):
    project = str(pid) if req["address"] == "id" else quote(PATH, safe="")
    root = f"/api/v4/projects/{project}/"
    pipeline = req["id"] == PIPELINE
    if req["read"]:
        return root + (f"pipelines/{number}" if pipeline else f"jobs/{job_ids[INDEX[req['id']]]}")
    selected = number if pipeline else job_ids[req["attempt"]]
    if req["step"] == "missing":
        selected += 100000
    suffix = "pipelines/" if pipeline else "jobs/"
    path = root + suffix + str(selected) + "/" + req["id"].rsplit("/", 1)[1]
    return path + ("?force=true" if req["step"] == "force" else "")


def digest():
    plan = []
    for restart in (False, True):
        for req in requests(restart):
            count = len(req["states"]) - int(req["change"] == "clone")
            plan.append((req, target(req, 41, 73, [101, 102, 103][:count])))
    return ledger.digest(ledger.encode([PINS, ROUTES, DOMAINS, PATH, fixture.BRANCH, fixture.CONFIG, fixture.SHAS,
                                        fixture.JOB_FIELDS, plan]))


def project(req, status, media, headers, body, shape, selected, history, actor):
    row = common.project(req, status, media, headers, body, shape)
    positive = status == req["expected"] and status in (200, 201)
    for key, value, applies in (("selection", selected, positive), ("history", history, True), ("actor", actor, True)):
        ledger.require(type(value) is bool if applies else value is None, "invalid job " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not body or status == req["expected"], "inconsistent job status")
    ledger.require(not positive or (body == selected and (not selected or shape)), "inconsistent job selection")
    return row


def error(req):
    if req["role"] == "outsider" or (req["read"] and req["id"] == PIPELINE):
        return "404 Project Not Found"
    if req["step"] == "missing":
        return "404 Not found"
    if req["id"] == RETRY and req["step"] in ("pending", "superseded"):
        return "403 Forbidden - Job is not retryable"
    return {400: "Unplayable Job", 401: "401 Unauthorized", 403: "403 Forbidden"}[req["expected"]]


def inspect(req, status, fields, raw, history, history_ok, ids):
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = None
    shape = selected = None
    jobs = history["jobs"]
    if status != req["expected"]:
        body = False
    elif status >= 400:
        body = data == {"message": error(req)}
    elif req["id"] == PIPELINE:
        shape = fixture.pipeline_shape(data)
        body = selected = shape and ledger.encode(data) == ledger.encode(history["pipeline"])
    else:
        index = INDEX[req["id"]] if req["read"] else req["attempt"]
        shape = fixture.job_shape(data)
        job = jobs[index]
        body = selected = shape and (fixture.agrees(job, data) if req["read"] else fixture.agrees(data, job))
        if selected and req["read"]:
            jobs[index] = data
            raw = ledger.encode(fixture.stable(data))
    actor = all(ci.matches(job["user"], dict(id=ids[req["key"] if index else "owner"]))
                for index, job in enumerate(jobs))
    media = fields.get("content-type", "").split(";")[0] == "application/json"
    row = project(req, status, media, sorted(set(fields) - {"content-type"}), body, shape, selected, history_ok, actor)
    return row, ledger.digest(raw)


def control(origin, owner, ids, handles, key, states):
    result = fixture.history(origin, owner, ids["project"], handles["pipelines"][key])
    ledger.require(fixture.valid(result, key, ids, handles, origin.base, states), "wrong retry history")
    return result


def audit(origin, owner, ids, handles, read_refs):
    ledger.require(refs.observe(read_refs, handles["refs"])[0], "changed retry refs")
    all_jobs = {}
    for key in WRITERS:
        current = control(origin, owner, ids, handles, key, RETRIED)
        ledger.require(fixture.transition(handles["snapshots"][key], current, None), "changed persisted history")
        handles["snapshots"][key] = current
        for job in current["jobs"]:
            ledger.require(job["id"] not in all_jobs, "job reused across pipelines")
            all_jobs[job["id"]] = job
    listing = fixture.get(origin, owner, runner.target("jobs", ids["project"]))
    ledger.require(isinstance(listing, list) and [j["id"] for j in listing] == sorted(all_jobs, reverse=True)
                   and all(fixture.agrees(all_jobs[j["id"]], j) for j in listing), "changed project job history")


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    owner, pid = credentials["owner"], ids["project"]
    histories = handles["snapshots"]
    reloaded = bool(histories)
    if not reloaded:
        ledger.require(refs.observe(read_refs, handles["refs"])[0], "wrong retry refs")
        for key in WRITERS:
            histories[key] = control(origin, owner, ids, handles, key, MANUAL)
    rows, snapshots = [], []
    for req in requests(reloaded):
        if req["read"] and not snapshots:
            audit(origin, owner, ids, handles, read_refs)
        key = req["key"]
        before = histories[key]
        path = target(req, pid, handles["pipelines"][key], [job["id"] for job in before["jobs"]])
        method = "GET" if req["read"] else "POST"
        status, fields, raw = client.resource_exchange(origin, credentials[req["role"]], method, path,
                                                      None if req["read"] else {})
        history_ok = True
        if not req["read"]:
            histories[key] = control(origin, owner, ids, handles, key, req["states"])
            history_ok = fixture.transition(before, histories[key], req["change"])
        row, digest = inspect(req, status, fields, raw, histories[key], history_ok, ids)
        rows.append(row)
        if req["read"]:
            snapshots.append([row, fields, digest])
    audit(origin, owner, ids, handles, read_refs)
    return rows, snapshots


def require_attempts(data):
    ledger.require(data["unchanged"], "unstable retry evidence")
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(phase == "reloaded"), data[phase], strict=True):
            ledger.require(row["history_ok"] and row["media_ok"] and not row["headers"], "unverified job state")
            if req["states"] != RESTORED:
                ledger.require(row["actor_ok"], "changed attempt actor")
            if req["expected"] in (200, 201) and row["status"] == req["expected"]:
                ledger.require(row["schema_ok"] and row["body_ok"] and row["selection_ok"], "wrong job response")
            elif req["role"] in ("guest", "outsider", "anonymous") or (not req["read"] and req["role"] == "reporter"):
                ledger.require(row["status"] in (401, 403, 404), "unexpected job access")
            else:
                ledger.require(row["status"] == req["expected"], "missing positive job action")
