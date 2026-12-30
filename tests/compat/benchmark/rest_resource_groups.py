"""T02 project resource group permissions, queue selection and runner handoff."""

from urllib.parse import quote, urlencode

import ledger
import pipelines_contract as ci
import rest
import rest_branches as pages
import rest_client as client
import rest_protections as refs
import rest_queue_fixture as fixture
import rest_snippet_notes as common

GROUP, GUEST, PATH = fixture.GROUP, "queueguest", fixture.PATH
KEY, IDLE = fixture.KEY, fixture.IDLE
LIST = "GET /projects/:id/resource_groups"
DETAIL = LIST + "/:key"
CURRENT = DETAIL + "/current_job"
UPCOMING = DETAIL + "/upcoming_jobs"
UPDATE = "PUT /projects/:id/resource_groups/:key"
ROUTES = {LIST: "queue-list", DETAIL: "queue-detail", CURRENT: "queue-current",
          UPCOMING: "queue-upcoming", UPDATE: "queue-mode"}
DOMAINS = {route: "W07R" if route in (CURRENT, UPCOMING) else "W07" for route in ROUTES}
MODE = "single_engine_resource_groups"
FIXTURE = "private-resource-queues"
STATE = "idle-held-and-stage-blocked"
WRITERS = ("owner", "maintainer", "developer")
DENIED = dict(reporter=403, guest=403, outsider=404, anonymous=401)
ROLES = (*WRITERS, *DENIED)
ORDER = {
    "unordered": ("older", "newer"),
    "oldest_first": ("older", "newer", "future"),
    "newest_first": ("future", "newer", "older"),
    "newest_ready_first": ("newer", "older"),
}
LAST = "newest_ready_first"
JOB_FIELDS = ("id status stage name ref tag coverage allow_failure created_at started_at finished_at erased_at "
              "duration queued_duration user commit pipeline web_url project").split()
PINS = ledger.unique((path, sha) for sha, path in (
    ("c17a4d2a6bbbfa92108518c9b5e4a75e880863bd42fa973c91f66a1cb9d3e72a", "app/models/ci/build.rb"),
    ("7401ae31e7e34593c9a65cbd808c0dcc66cee619fd2bb856f1be3698aef05964", "app/models/ci/processable.rb"),
    ("aea37eff4fbb1692b2752d364aad847db746095ceb34e3ea945cd0dbca416b61", "app/models/ci/resource_group.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("e1375233e96ad4883248fd64daee5ae2372578188a71fad3909dad75425221a4", "app/policies/ci/resource_group_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("5d6e062c9f9f0055db4951913d7c8eb0a0edcda17fd34d213e04f891fd2debbf", "app/services/ci/resource_groups/assign_resource_from_resource_group_service.rb"),
    ("29d6149e929c70a2c2e9c8a88821eb7318afe0b11d6e5ea4f01daf916e18edee", "config/authz/permissions/resource_group/read.yml"),
    ("433c744f482be71d45ab79bf3c8700a8a058fb631a4186670493a5131c81ca9f", "config/authz/permissions/resource_group/update.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("ce7c438fa3c06938eadc0338525209ef18d45e069db27b9946b067fd2805914f", "lib/api/ci/resource_groups.rb"),
    ("ee88cd749653b305148cfb951ef6d3f0973092d5eec6776d65642ccf68f3b089", "lib/api/entities/ci/job_basic.rb"),
    ("f109bcf28048c0bb604afd6343df6aadf81cfe60cbe5543420df16c1a6a3f7e3", "lib/api/entities/ci/pipeline_basic.rb"),
    ("4dac8ab96f8b0b7f8b6cb1278da75a17571f8dd3eeb064bee57fb60597cde7f9", "lib/api/entities/ci/resource_group.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("9d2b7b5c287a1b3a19e55cc20419ce7d649fda47718430f072c33e3d28e56b5d", "lib/api/helpers/pagination.rb"),
    ("39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51", "lib/gitlab/pagination/offset_header_builder.rb"),
    ("c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25", "lib/gitlab/pagination/offset_pagination.rb"),
    ("ab8fc4eb445efab78b0e1e36a613794e630b0898d41ac6537a96d18bb897bd70", "spec/models/ci/resource_group_spec.rb"),
    ("abcfdc0416c49d4152ced6b9c1da0d3489d065f969fa49841f0e65bac6645ee8", "spec/requests/api/ci/resource_groups_spec.rb"),
    ("7d55bb2f2e750e7d1dd834e5fe109a1430128538c8781201b60d74dc4a5d0d64", "spec/requests/api/ci/runner/jobs_put_spec.rb"),
    ("9b4cfe12bf22b14c07fd8205569213dd752abfa45e34587aeb565211eb2b7bd3", "spec/requests/api/ci/runner/jobs_request_post_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE resource group source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[260].strip() == "mount ::API::Ci::ResourceGroups", "missing CI mount")
        if path == "lib/api/ci/resource_groups.rb":
            for line, route in zip((38, 68, 89, 116, 149), ROUTES, strict=True):
                verb, suffix = route.split(" /projects/")
                expected = verb.lower() + " '" + suffix + "'"
                ledger.require(raw.decode().splitlines()[line-1].strip().startswith(expected), "missing CE resource route")


def item(route, step, role, mode, *, key=KEY, rotated=False, change=None, page=1, size=20, address="id"):
    status = 404 if key == "missing" else 400 if change == "unknown" else 200
    req = dict(id=route, step=step, role=role, mode=mode, key=key, rotated=rotated, expected=DENIED.get(role, status),
               change=change, address=address)
    if route == LIST:
        req.update(visible=(IDLE, KEY), query={})
    if route == UPCOMING:
        waiting = ("older",) if rotated else ORDER[mode]
        req.update(visible=waiting if key == KEY else (), query=dict(key=key))
    if "visible" in req:
        req.update(kind="project", page=page, per_page=size)
    return req


def requests(reloaded):
    if not reloaded:
        for role in DENIED:
            yield item(UPDATE, "denied", role, "unordered", change="oldest_first")
        for role in WRITERS:
            yield item(UPDATE, "invalid", role, "unordered", change="unknown")
            yield item(UPDATE, "missing", role, "unordered", key="missing", change=LAST)
        for mode, role in (("oldest_first", "developer"), ("newest_first", "maintainer"),
                           ("unordered", "owner"), (LAST, "developer")):
            yield item(UPDATE, mode, role, mode, change=mode)
            yield item(DETAIL, mode, role, mode)
            yield item(CURRENT, mode, role, mode)
            yield item(UPCOMING, mode, role, mode)
            for page in range(1, len(ORDER[mode])+2):
                yield item(UPCOMING, mode + f"-p{page}", role, mode, page=page, size=1)
        yield item(UPDATE, "retry", "developer", LAST, change=LAST, address="path")
        yield item(UPDATE, "omitted", "owner", LAST)
    for role in ROLES:
        for route in (LIST, DETAIL, CURRENT, UPCOMING):
            yield item(route, "handoff", role, LAST, rotated=True)
    for role in WRITERS:
        for page in (1, 2, 3):
            yield item(LIST, f"p{page}", role, LAST, rotated=True, page=page, size=1)
        for route in (DETAIL, CURRENT, UPCOMING):
            yield item(route, "idle", role, LAST, rotated=True, key=IDLE)
            yield item(route, "missing", role, LAST, rotated=True, key="missing")
    for role in reversed(ROLES):
        for route in (LIST, DETAIL, CURRENT, UPCOMING):
            yield item(route, "path", role, LAST, rotated=True, address="path")


def target(req, pid):
    project = str(pid) if req["address"] == "id" else quote(PATH, safe="")
    path = req["id"].split(" ", 1)[1].replace(":id", project).replace(":key", quote(req["key"], safe=""))
    if "page" in req:
        path += "?" + urlencode(dict(page=req["page"], per_page=req["per_page"]))
    return "/api/v4" + path


def digest():
    pushes = [(name, sha, fixture.config(name)) for name, sha in fixture.SHAS.items()]
    plan = [(req, target(req, 47)) for restart in (False, True) for req in requests(restart)]
    return ledger.digest(ledger.encode([PINS, ROUTES, DOMAINS, PATH, JOB_FIELDS, pushes, plan]))


def valid_group(row):
    if not isinstance(row, dict) or row.keys() != {"id", "key", "process_mode", "created_at", "updated_at"}:
        return False
    created, updated = ci.stamp(row["created_at"]), ci.stamp(row["updated_at"])
    return (ci.positive(row["id"]) and isinstance(row["key"], str) and isinstance(row["process_mode"], str)
            and row["process_mode"] in ORDER and created is not None and updated is not None and created <= updated)


def groups(origin, owner, pid):
    result = {}
    for key in (IDLE, KEY):
        path = target(item(DETAIL, "control", "owner", "unordered", key=key), pid)
        status, fields, raw = client.resource_exchange(origin, owner, "GET", path, None)
        group = ledger.decode(raw)
        ledger.require(status == 200 and "location" not in fields and valid_group(group)
                       and group["key"] == key, "wrong group control")
        result[key] = group
    ledger.require(result[IDLE]["id"] < result[KEY]["id"], "wrong group identity")
    return result


def persisted(req, before, after):
    prior = before[KEY]
    if req["expected"] != 200 or req["mode"] == prior["process_mode"]:
        return before == after
    updated = after[KEY]
    return (before[IDLE] == after[IDLE] and ci.stamp(updated["updated_at"]) > ci.stamp(prior["updated_at"])
            and updated == dict(prior, process_mode=req["mode"], updated_at=updated["updated_at"]))


def window(req):
    start = (req["page"] - 1) * req["per_page"]
    return req["visible"][start:start+req["per_page"]]


def group_result(req, data, controls):
    many = req["id"] == LIST
    keys = window(req) if many else (req["key"],)
    rows = data if many else [data]
    shape = isinstance(rows, list) and all(valid_group(row) for row in rows)
    selected = shape and len(rows) == len(keys) and all(
        row == controls[key] and row["process_mode"] == ("unordered" if key == IDLE else req["mode"])
        for row, key in zip(rows, keys, strict=True))
    return shape, selected


def job_shape(job):
    if not isinstance(job, dict) or set(job) != set(JOB_FIELDS):
        return False
    queue_time = job["queued_duration"]
    return (ci.positive(job["id"]) and isinstance(job["status"], str)
            and ci.stamp(job["created_at"]) is not None
            and (ci.stamp(job["started_at"]) is not None if job["status"] == "running" else job["started_at"] is None)
            and (type(queue_time) in (int, float) and queue_time >= 0 if job["status"] in ("pending", "running")
                 else queue_time is None)
            and all(isinstance(job[k], dict) for k in ("user", "commit", "pipeline"))
            and ci.matches(job, dict(tag=False, coverage=None, allow_failure=False, duration=None, erased_at=None,
                                     finished_at=None, project=dict(ci_job_token_scope_enabled=False))))


def queue_result(req, data, controls):
    if req["id"] == CURRENT:
        if req["key"] == IDLE:
            return data is None, data is None, data is None
        rows = [data]
        revisions = ("newer" if req["rotated"] else "holder",)
    else:
        rows, revisions = data, window(req)
    shape = isinstance(rows, list) and all(job_shape(row) for row in rows)
    if not shape or len(rows) != len(revisions):
        return shape, False, False
    state_ok = True
    for job, revision in zip(rows, revisions, strict=True):
        expected = "running" if req["id"] == CURRENT else "created" if revision == "future" else "waiting_for_resource"
        state_ok &= job["status"] == expected
        control = controls[revision]
        if job["status"] == "pending" and control["status"] == "pending":
            if job["queued_duration"] < control["queued_duration"]:
                return shape, False, False
            # Only a waiting clock advances. Use the last observation as the next lower bound.
            control["queued_duration"] = job["queued_duration"]
        if not ci.matches(control, job):
            return shape, False, False
    return shape, True, state_ok


def navigation(req, fields, base, path, ids):
    # Separately verify that the links can be used. Preserve the full CE header differences.
    link = pages.links(fields.get("link"), base, path.partition("?")[0])
    if not link:
        return False
    page, size, total = req["page"], req["per_page"], len(req["visible"])
    expected = pages.page_fields(page, total, per_page=size)
    targets = expected["/headers/link"]
    if (page - 1) * size >= total and fields.get("x-prev-page") == "":
        targets.pop("prev", None)
        expected["/headers/x-prev-page"] = ""
    if {k: v for k, v in fields.items() if k not in ("link", "content-type")} != {
            k.removeprefix("/headers/"): v for k, v in expected.items() if k.startswith("/headers/x-")}:
        return False
    filters = dict(req["query"], id=str(ids["project"]))
    return link == targets or link == {rel: dict(params, **filters) for rel, params in targets.items()}


def project(req, status, media_ok, headers, body, schema_ok, selection_ok, state_ok, persisted_ok, navigation_ok):
    row = common.project(req, status, media_ok, headers, body, schema_ok)
    matched = req["expected"] == status == 200
    for key, value, applies in (("selection", selection_ok, matched),
                                ("state", state_ok, matched and req["id"] in (CURRENT, UPCOMING)),
                                ("persisted", persisted_ok, req["id"] == UPDATE),
                                ("navigation", navigation_ok, matched and "page" in req)):
        ledger.require(type(value) is bool if applies else value is None, "invalid group " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(not matched or (body == selection_ok and (not selection_ok or schema_ok)),
                   "inconsistent queue selection")
    ledger.require(state_ok is not True or selection_ok, "inconsistent queue state")
    ledger.require(navigation_ok is not True or set(headers) <= {"link", "x-prev-page"}, "wrong queue headers")
    ledger.require(not body or status == req["expected"], "inconsistent queue status")
    return row


def inspect(req, status, fields, raw, ids, base, controls, jobs, effect):
    shape = selected = state = None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = False
    if status != req["expected"]:
        body = False
    elif status != 200:
        message = {400: "process_mode does not have a valid value", 401: "401 Unauthorized", 403: "403 Forbidden",
                   404: "404 Project Not Found" if req["role"] == "outsider" else "404 Not found"}
        body = data == {"message": message.get(status)}
    else:
        if req["id"] in (CURRENT, UPCOMING):
            shape, selected, state = queue_result(req, data, jobs)
        else:
            shape, selected = group_result(req, data, controls)
        body = shape and selected
    media = fields.get("content-type", "").split(";")[0] == "application/json"
    pagination = req if status == req["expected"] == 200 else {}
    if "page" in pagination and req["address"] == "path":
        ids = dict(ids, project=PATH)
    path = target(req, ids["project"])
    headers = pages.resource_pagination(pagination, fields, base, path, ids)
    usable = navigation(req, fields, base, path, ids) if "page" in pagination else None
    row = project(req, status, media, headers, body, shape, selected, state, effect, usable)
    if body and req["id"] == UPCOMING and status == 200:
        data = [dict(job, queued_duration=None) if job["status"] == "pending" else job for job in data]
        raw = ledger.encode(data)
    return row, ledger.digest(raw)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    reloaded = "groups" in handles
    owner, pid = credentials["owner"], ids["project"]
    expected = {"refs/heads/main": fixture.SHAS["future"]}
    ledger.require(refs.observe(read_refs, expected)[0], "wrong queue ref")
    controls = groups(origin, owner, pid)
    if reloaded:
        ledger.require(controls == handles["groups"], "changed mode after restart")
    else:
        ledger.require(all(r["process_mode"] == "unordered" for r in controls.values()), "wrong initial mode")
    fixture.exclusive(origin, handles)
    jobs = fixture.verify(origin, owner, ids, handles)
    ledger.require(jobs["older"]["queued_duration"] >= handles.get("waiting", 0), "queue clock reset")
    rows, snapshots = [], []
    for req in requests(reloaded):
        if req["rotated"] and handles["active"][0] == "holder":
            fixture.audit_jobs(origin, owner, ids, handles, jobs)
            fixture.rotate(origin, handles)
            jobs = fixture.verify(origin, owner, ids, handles)
        write = req["id"] == UPDATE
        payload = dict(process_mode=req["change"]) if req["change"] else {}
        status, fields, raw = client.resource_exchange(origin, credentials[req["role"]], "PUT" if write else "GET",
                                                      target(req, pid), payload if write else None)
        effect = None
        if write:
            after = groups(origin, owner, pid)
            effect = persisted(req, controls, after)
            controls = after
        row, digest = inspect(req, status, fields, raw, ids, origin.base, controls, jobs, effect)
        rows.append(row)
        if req["rotated"]:
            snapshots.append([row, fields, digest])
    # Polling the competing runner changes its own manager contact time.
    fixture.audit_jobs(origin, owner, ids, handles, jobs)
    fixture.exclusive(origin, handles)
    ledger.require(controls == groups(origin, owner, pid) and refs.observe(read_refs, expected)[0], "changed controls")
    handles.update(groups=controls, waiting=jobs["older"]["queued_duration"])
    return rows, snapshots


def require_queues(data):
    ledger.require(data["unchanged"], "unstable queue replay")
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(phase == "reloaded"), data[phase], strict=True):
            if req["id"] == UPDATE:
                ledger.require(row["persisted_ok"] is True, "wrong resource mode readback")
            if req["expected"] == 200:
                ledger.require(row["status"] == 200 and row["media_ok"] and row["schema_ok"]
                               and row["selection_ok"] and row["body_ok"]
                               and (row["navigation_ok"] if "page" in req else not row["headers"]),
                               "missing positive queue observations")
            else:
                denied = req["role"] in DENIED
                ledger.require((row["status"] in (401, 403, 404) if denied else row["status"] == req["expected"])
                               and row["media_ok"] and not row["headers"], "unexpected resource access")
