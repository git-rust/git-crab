"""Verify trigger job selection against two parents and independent child readbacks."""

from collections import Counter
import re
from urllib.parse import parse_qsl, quote, urlencode

import ledger
import rest
import rest_branches as pages
import rest_client as client
import rest_snippet_notes as common
import rest_trigger_fixture as fixture

ROUTE = "GET /projects/:id/pipelines/:pipeline_id/trigger_jobs"
ROUTES = {ROUTE: "trigger-jobs"}
MODE = "single_engine_trigger_jobs"
FIXTURE = "private-trigger-jobs"
STATE = "two-parents-three-children-and-unplayed"
READERS = ("owner", "maintainer", "developer", "reporter")
DENIED = dict(guest=403, outsider=404, anonymous=404)
ROLES = (*READERS, *DENIED)
JOB = ("id status stage name ref tag coverage allow_failure created_at started_at finished_at erased_at "
       "duration queued_duration user commit pipeline web_url project downstream_pipeline").split()
EXTENSIONS = dict(archived=False, artifacts=[], artifacts_expire_at=None, runner=None, runner_manager=None, tag_list=[])
ERRORS = {400: ("Invalid job status",), 401: ("Credentials required",), 403: ("403 Forbidden",),
          404: ("404 Project Not Found", "404 Not found", "Not found")}
PINS = ledger.unique((path, sha) for sha, path in (
    ("4056b2f841c1297f65575c9a3274722d4eb3e8dda9309279409351f2ccd4117b", "app/finders/ci/jobs_finder.rb"),
    ("bba3bec51a358f2e4762c539dfd20b4cf235b431f27391cb86e5f0dbd91199b2", "app/models/ci/bridge.rb"),
    ("c17a4d2a6bbbfa92108518c9b5e4a75e880863bd42fa973c91f66a1cb9d3e72a", "app/models/ci/build.rb"),
    ("43313cc9c35f855853b8aa115eceb5158ac291b2ca7dbd367c4cbedab7d33d85", "app/models/ci/pipeline.rb"),
    ("7401ae31e7e34593c9a65cbd808c0dcc66cee619fd2bb856f1be3698aef05964", "app/models/ci/processable.rb"),
    ("8201bec9b954877b76d1b252b6a3c7d138d54668bc7e7251451e0a8c830762a9", "app/models/commit_status.rb"),
    ("f806b63ba994df2c2207933b040e299302d7a76677e25b0426197c5615d34216", "app/models/project.rb"),
    ("0afbd824d01a7d20d9af4ad1f0a078eec0b0924e2b5cd42af0feafa92f2c43cb", "app/policies/ci/bridge_policy.rb"),
    ("f30530579895104b6593145a3e7008bb254856f3e75d3e3d0abd7d44538d293d", "app/policies/ci/pipeline_policy.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("6cd6e975778bdaa777bccd850a269733315d1da3ed702efb3a836a5f67f181aa", "config/authz/permissions/pipeline_bridge/read.yml"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d", "config/authz/roles/guest.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("4ecbdbd4ecc3b28f48979429d5da7d851d0bd261f8eabe12b2d57d6f2814a7e4", "lib/api/ci/helpers/pipelines_helpers.rb"),
    ("7aae18ba534927f90d3aee8e8c6d73ee9884c79959302dcdbbb29126aabdc4db", "lib/api/ci/pipelines.rb"),
    ("ba08c1d6f09a72d8267642e2222eb26bf842f66a63fa3d066a17d1a9f5546a9d", "lib/api/entities/ci/bridge.rb"),
    ("ee88cd749653b305148cfb951ef6d3f0973092d5eec6776d65642ccf68f3b089", "lib/api/entities/ci/job_basic.rb"),
    ("f109bcf28048c0bb604afd6343df6aadf81cfe60cbe5543420df16c1a6a3f7e3", "lib/api/entities/ci/pipeline_basic.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("9d2b7b5c287a1b3a19e55cc20419ce7d649fda47718430f072c33e3d28e56b5d", "lib/api/helpers/pagination.rb"),
    ("39619af8203bb49519e5788a1dcb0091412d6bd88abb8def2278f37e01f0aa51", "lib/gitlab/pagination/offset_header_builder.rb"),
    ("c903d00d92565760b1e03271f53df6d2f7fbfa37497d43851dd0f629b1443a25", "lib/gitlab/pagination/offset_pagination.rb"),
    ("4b4e4bd40dc0447f5eee2df24664f0bfbaca24778a4bb62a7ff4ffec5bea3bb9", "spec/requests/api/ci/pipelines_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed CE trigger job source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[264].strip() == "mount ::API::Ci::Pipelines", "missing CI mount")
        if path == "lib/api/ci/pipelines.rb":
            expected = "get '" + ROUTE.removeprefix("GET /projects/") + "',"
            ledger.require(raw.decode().splitlines()[279].strip().startswith(expected), "missing CE trigger jobs")


def item(role, step, *, root="two", scopes=(), page=1, size=20, path=False):
    expected = 404 if root == "missing" else 400 if "unknown" in scopes else 200
    visible = [name for name in fixture.NAMES.get(root, ())
               if not scopes or ("manual" if name == "unplayed" else "success") in scopes]
    return dict(id=ROUTE, role=role, step=step, root=root, scopes=scopes, page=page, size=size, path=path,
                expected=DENIED.get(role, expected), visible=visible)


def requests(_reloaded):
    for role in ROLES:
        yield item(role, "current")
        yield item(role, "previous", root="one", path=True)
        yield item(role, "path", path=True)
    for role in READERS:
        for page in range(1, 5):
            yield item(role, f"p{page}", size=1, page=page)
        for page in (1, 2):
            yield item(role, f"success{page}", scopes=("success",), size=1, page=page, path=True)
        yield item(role, "manual", scopes=("manual",))
        yield item(role, "mixed", scopes=("manual", "success"))
        yield item(role, "partial", scopes=("failed", "success"))
        yield item(role, "empty", scopes=("failed",))
        yield item(role, "child", root="two.beta")
        yield item(role, "unknown", scopes=("unknown",))
        yield item(role, "invalid-array", scopes=("success", "unknown"))
        yield item(role, "missing", root="missing")


def filters(req, *, ce=False):
    key = "scope[]" if ce or len(req["scopes"]) > 1 else "scope"
    return [(key, value) for value in req["scopes"]]


def target(req, pid, nodes):
    project = fixture.PATH if req["path"] else str(pid)
    number = 2147483647 if req["root"] == "missing" else nodes[req["root"]]["id"]
    path = f"/api/v4/projects/{quote(project, safe='')}/pipelines/{number}/trigger_jobs"
    query = [("page", req["page"]), ("per_page", req["size"]), *filters(req)]
    return path + "?" + urlencode(query)


def digest():
    nodes = {key: dict(id=i) for i, key in enumerate(("one", "one.alpha", "two", "two.alpha", "two.beta"), 101)}
    plan = [(req, target(req, 47, nodes)) for req in requests(False)]
    pushes = [(key, sha, fixture.config(key)) for key, sha in fixture.SHAS.items()]
    return ledger.digest(ledger.encode([PINS, ROUTES, fixture.PATH, fixture.PIPELINE, JOB, EXTENSIONS, ERRORS, pushes, plan]))


def links(raw, base, path):
    # Repeated scope[] is intentional. Keep multiplicity for every argument.
    if not isinstance(raw, str):
        return None
    prefix = base + path.partition("?")[0] + "?"
    result = {}
    for part in raw.split(","):
        match = re.fullmatch(r'\s*<([^>#]+)>;\s*rel="(prev|next|first|last)"\s*', part)
        if not match or match[2] in result or not match[1].startswith(prefix):
            return None
        try:
            pairs = parse_qsl(match[1][len(prefix):], keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        result[match[2]] = Counter(pairs)
    return result


def pagination(req, fields, base, pid, nodes):
    page, size, count = req["page"], req["size"], len(req["visible"])
    expected = pages.page_fields(page, count, per_page=size)
    observed = {k: v for k, v in fields.items() if k not in ("link", "content-type")}
    wanted = {k.removeprefix("/headers/"): v for k, v in expected.items() if k.startswith("/headers/x-")}
    gaps = [k for k in observed.keys() | wanted.keys() if observed.get(k) != wanted.get(k)]
    actual = links(fields.get("link"), base, target(req, pid, nodes))
    project = fixture.PATH if req["path"] else str(pid)
    params = [("id", project), ("pipeline_id", str(nodes[req["root"]]["id"])), *filters(req, ce=True)]
    full = {rel: Counter([*args.items(), *params]) for rel, args in expected["/headers/link"].items()}
    if full != actual:
        gaps.append("link")
    local = {rel: Counter([*args.items(), *filters(req)]) for rel, args in expected["/headers/link"].items()}
    if (page - 1) * size >= count and observed.get("x-prev-page") == "":
        local.pop("prev", None)
        wanted["x-prev-page"] = ""
    return sorted(gaps), observed == wanted and actual in (local, full)


def selection(req, rows, aliases):
    start = (req["page"] - 1) * req["size"]
    names = req["visible"][start:start + req["size"]]

    def known(row):
        if not isinstance(row, dict) or not set(JOB) <= row.keys():
            return False
        extra = {k: v for k, v in row.items() if k not in JOB}
        return not extra or ledger.encode(extra) == ledger.encode(EXTENSIONS)

    if not isinstance(rows, list) or not all(known(row) for row in rows):
        return False, False, False
    expected = [aliases[req["root"]][name] for name in names]
    return True, ledger.encode(rows) == ledger.encode(expected), all(set(r) == set(JOB) for r in rows)


def project(req, status, media, headers, body, schema_ok, selection_ok, fields_ok, navigation_ok, error_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    matched = req["expected"] == status == 200
    for key, value in (("selection", selection_ok), ("fields", fields_ok), ("navigation", navigation_ok)):
        ledger.require(type(value) is bool if matched else value is None, "invalid trigger " + key)
        row[key + "_ok"] = value
        if value is False:
            row["differences"].append(key)
    ledger.require(type(error_ok) is bool if req["expected"] != 200 else error_ok is None, "invalid error verdict")
    row["error_ok"] = error_ok
    if error_ok is False:
        row["differences"].append("error")
    ledger.require(not body or error_ok is not False, "inconsistent error body")
    ledger.require(not matched or body == (schema_ok and selection_ok and fields_ok), "inconsistent trigger body")
    ledger.require(selection_ok is not True or schema_ok, "inconsistent trigger selection")
    ledger.require(fields_ok is not True or schema_ok, "inconsistent trigger fields")
    if matched and selection_ok and (req["page"] - 1) * req["size"] >= len(req["visible"]):
        ledger.require(fields_ok, "unexpected fields in an empty page")
    if navigation_ok:
        outside = (req["page"] - 1) * req["size"] >= len(req["visible"]) and req["page"] > 1
        ledger.require(set(headers) <= ({"link", "x-prev-page"} if outside else {"link"}), "wrong trigger headers")
    ledger.require(not body or status == req["expected"], "wrong trigger status")
    return row


def inspect(req, status, fields, raw, base, pid, nodes, aliases):
    media = fields.get("content-type", "").split(";")[0] == "application/json"
    shape = selected = exact = usable = None
    gaps = sorted(set(fields) - {"content-type"})
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        data = False
    error_ok = None
    if req["expected"] != 200:
        error_ok = (status == 400 and data == {"error": "scope does not have a valid value"}
                    or any(data == {"message": value} for value in ERRORS.get(status, ())))
    if status != req["expected"]:
        body = False
    elif status == 200:
        shape, selected, exact = selection(req, data, aliases)
        body = shape and selected and exact
        gaps, usable = pagination(req, fields, base, pid, nodes)
    elif status == 400:
        body = data == {"error": "scope does not have a valid value"}
    else:
        message = "403 Forbidden" if status == 403 else (
            "404 Project Not Found" if req["role"] in DENIED else "404 Not found")
        body = data == {"message": message}
    return project(req, status, media, gaps, body, shape, selected, exact, usable, error_ok)


def read(origin, credentials, _commit, _pid, *, api, users, handles, repository_refs):
    pid = handles["project"]

    def controls():
        def read_refs(timeout):
            return repository_refs(origin, credentials["owner"], timeout=timeout, path=fixture.PATH)

        return fixture.graph(api, origin, credentials, users, handles, read_refs)

    nodes, aliases, ordinary = controls()
    fingerprint = ledger.digest(ledger.encode((nodes, aliases, ordinary)))
    rows, snapshots = [], [fingerprint]
    for req in requests(False):
        path = target(req, pid, nodes)
        status, fields, raw = client.resource_exchange(origin, credentials[req["role"]], "GET", path, None)
        row = inspect(req, status, fields, raw, origin.base, pid, nodes, aliases)
        rows.append(row)
        snapshots.append([row, fields, ledger.digest(raw)])
    ledger.require(fingerprint == ledger.digest(ledger.encode(controls())), "changed trigger graph")
    return rows, snapshots


def require_jobs(data):
    ledger.require(data["unchanged"], "unstable trigger replay")
    for phase in ("initial", "reloaded"):
        for req, row in zip(requests(phase == "reloaded"), data[phase], strict=True):
            ledger.require(row["media_ok"], "missing trigger media")
            if req["expected"] == 200:
                ledger.require(row["status"] == 200 and row["schema_ok"] and row["selection_ok"]
                               and row["navigation_ok"] and row["body_ok"] == row["fields_ok"], "missing trigger graph")
            else:
                allowed = {"guest": (403, 404), "anonymous": (401, 404)}.get(req["role"], (req["expected"],))
                ledger.require(row["status"] in allowed and row["error_ok"] and not row["headers"],
                               "wrong trigger denial")
