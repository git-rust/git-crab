"""T02. Exercise the shared issue and merge request time tracking contract."""

from urllib.parse import quote

import ledger
import rest
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-times"
PATH = GROUP + "/sample"
MODE = "single_engine_issuable_time"
FIXTURE = "private-issue-and-review"
STATE = "independent-time-entries"
GUEST = "timeguest"
PINS = {
    "config/authz/roles/guest.yml": "f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d",
    "config/authz/roles/reporter.yml": "87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211",
    "config/authz/roles/developer.yml": "762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228",
    "lib/api/issues.rb": "83b34068ffca42aa32cafb5ca8bd4e7129e7bf99b210f283f0fd268a80801d55",
    "lib/api/merge_requests.rb": "f60cef2a5ff49a6cc3b7f4b2ff05f3dac1c25720c6e6ab441c387a54742b0db0",
    "lib/api/helpers.rb": "90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e",
    "lib/api/entities/issuable_time_stats.rb": "48e01fbfb5fb9f1d8e74fe91f28d64bd575b24ddc50285f9a4cdaeae19a97b92",
    "lib/api/time_tracking_endpoints.rb": "5b8db208d603903484a01a29f45b5f7e1f86f6227bc6822b6c73696a80a86f45",
    "lib/gitlab/time_tracking_formatter.rb": "9c026df8ddef07a3a9fc25cd94997b682dff26cba9f6fa4589fda7038b8d0754",
    "app/models/timelog.rb": "c76cc6a50cfc2225adb144c83bdc4ac3556cdf27faa1f856bb0785e271e4a5fb",
    "spec/fixtures/api/schemas/public_api/v4/issue.json": "4fad2f3163fdc6b4cf55259a98a30554b3806c782a340503596d67c0336875ec",
    "spec/fixtures/api/schemas/public_api/v4/merge_request.json": "133c9c7e6a66d37657155838a87930465ff553173e898a1d6122c4d917503366",
    "spec/lib/gitlab/time_tracking_formatter_spec.rb": "c4da99c381c4d851fcdb780d5f6c9385d59e8e63d54fbc375f826f8111ff577d",
    "spec/support/shared_examples/requests/api/time_tracking_shared_examples.rb": "6c18317ba670b785dbb1bf61c9f02c884eac9d072d364fb63099ff02cd0a3d84",
}
KINDS = {"issues": "issue_iid", "merge_requests": "merge_request_iid"}
STATS = "time_stats"
SPEND = "add_spent_time"
RESET = "reset_spent_time"
ESTIMATE = "time_estimate"
CLEAR = "reset_time_estimate"
ACTIONS = (STATS, SPEND, RESET, ESTIMATE, CLEAR)
FINAL = {"issues": (178800, 7200), "merge_requests": (12000, 5400)}
HUMAN = {0: None, 3600: "1h", 5400: "1h 30m", 7200: "2h", 12000: "3h 20m", 178800: "1w 1d 1h 40m"}
INVALID = '400 Bad request - {:reason=>"Time estimate must have a valid format and be greater than or equal to zero."}'
UNDERFLOW = {
    "base": ["Time to subtract exceeds the total time spent"],
    "timelogs.base": ["Total time spent cannot be negative."],
}


def route(kind, action):
    verb = "GET" if action == STATS else "POST"
    return f"{verb} /projects/:id/{kind}/:{KINDS[kind]}/{action}"


ROUTES = {route(k, a): f"time.{k}.{a}" for k in KINDS for a in ACTIONS}
DOMAINS = {route(k, a): "W04" if k == "issues" else "W05" for k in KINDS for a in ACTIONS}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed CE time contract"
        )


def seed(api, origin, owner, pid):
    root = f"/projects/{pid}"
    issue = api(origin, owner, root + "/issues", dict(title="Estimate the issue"))
    changes = [dict(action="create", file_path="work.txt", content="trial\n")]
    commit = api(
        origin,
        owner,
        root + "/repository/commits",
        dict(start_branch="main", branch="duration", commit_message="Track time [skip ci]", actions=changes),
    )
    ledger.hexadecimal(commit["id"], 40)
    review = api(
        origin,
        owner,
        root + "/merge_requests",
        dict(source_branch="duration", target_branch="main", title="Estimate the review"),
    )
    for item in (issue, review):
        ledger.require(
            item["project_id"] == pid
            and item["state"] == "opened"
            and all(type(item[key]) is int and item[key] > 0 for key in ("id", "iid")),
            "wrong time fixture",
        )
    ledger.require(
        review["source_branch"] == "duration"
        and review["target_branch"] == "main"
        and review["sha"] == commit["id"]
        and review["iid"] == issue["iid"],
        "different review source or IID",
    )
    return dict(
        issues=issue["iid"], merge_requests=review["iid"], issue_id=issue["id"], merge_request_id=review["id"]
    )


def req(
    kind,
    action,
    step,
    totals=None,
    *,
    role="owner",
    code=None,
    error=None,
    duration=None,
    encoded=False,
    missing=False,
    summary=None,
):
    if code is None:
        code = 201 if action == SPEND else 200
    payload = None if action == STATS else {}
    if duration is not None:
        payload["duration"] = duration
    if summary is not None:
        payload["summary"] = summary
    return dict(
        id=route(kind, action),
        kind=kind,
        action=action,
        step=step,
        role=role,
        expected=code,
        payload=payload,
        totals=totals,
        encoded=encoded,
        missing=missing,
        error=error,
    )


def denied(kind, action):
    write = action != STATS
    for role, code, message in (
        ("guest" if kind == "issues" else "reporter", 403, "403 Forbidden"),
        ("outsider", 404, "404 Project Not Found"),
        ("anonymous", 401 if write else 404, "401 Unauthorized" if write else "404 Project Not Found"),
    ):
        if write or code != 403:
            yield req(
                kind,
                action,
                "deny",
                role=role,
                code=code,
                error=dict(message=message),
                duration="1h" if action in (SPEND, ESTIMATE) else None,
            )


def changes(kind):
    # CE grants admin_issue to Reporter. The same role may only read a merge request.
    actor = "reporter" if kind == "issues" else "owner"
    yield req(kind, STATS, "empty", (0, 0))
    yield req(kind, ESTIMATE, "set", (7200, 0), duration="2h", role=actor)
    yield req(kind, SPEND, "start", (7200, 7200), duration="2h", summary="First block", role=actor)
    for action in ACTIONS[1:]:
        yield from denied(kind, action)
        yield req(
            kind,
            action,
            "absent",
            code=404,
            missing=True,
            error=dict(message="404 Not found"),
            duration="1h" if action in (SPEND, ESTIMATE) else None,
        )
    for action in (ESTIMATE, SPEND):
        yield req(kind, action, "missing-field", code=400, error=dict(error="duration is missing"))
    for duration, step in (("foo", "format"), ("-1", "negative")):
        yield req(kind, ESTIMATE, step, code=400, duration=duration, error=dict(message=INVALID))
    yield req(kind, SPEND, "overdraw", code=400, duration="-1w", error=dict(message=UNDERFLOW))
    yield req(kind, STATS, "unmodified", (7200, 7200), role="reporter", encoded=True)
    yield req(kind, SPEND, "adjust", (7200, 3600), duration="-1h", encoded=True)
    yield req(kind, CLEAR, "clear", (0, 3600), role=actor)
    yield req(kind, CLEAR, "retry", (0, 3600), encoded=True)
    yield req(kind, ESTIMATE, "replace", (3600, 3600), duration="1h")
    yield req(kind, ESTIMATE, "zero", (0, 3600), duration="0")
    yield req(kind, RESET, "clear", (0, 0), role=actor)
    yield req(kind, RESET, "retry", (0, 0), encoded=True)
    estimate, spent = FINAL[kind]
    yield req(kind, ESTIMATE, "persist", (estimate, 0), duration=HUMAN[estimate], encoded=True)
    yield req(kind, SPEND, "persist", (estimate, spent), duration=HUMAN[spent], summary="Final block")


def requests(reloaded):
    if not reloaded:
        for kind in KINDS:
            yield from changes(kind)
    yield req("issues", STATS, "guest", FINAL["issues"], role="guest")
    for kind in KINDS:
        yield req(kind, STATS, "persisted", FINAL[kind])
        yield req(kind, STATS, "encoded", FINAL[kind], role="reporter", encoded=True)
        yield req(kind, STATS, "absent", code=404, missing=True, error=dict(message="404 Not found"))
        yield from denied(kind, STATS)


def digest():
    return ledger.digest(
        ledger.encode([PINS, sorted(HUMAN.items()), list(requests(False)), list(requests(True))])
    )


def target(r, ids):
    kind = r["kind"]
    parent = quote(PATH, safe="") if r["encoded"] else str(ids["project"])
    iid = ids[kind] + int(r["missing"])
    method, path = r["id"].split()
    return method, "/api/v4" + path.replace(":id", parent).replace(":" + KINDS[kind], str(iid))


def stats(estimate, spent):
    return dict(
        time_estimate=estimate,
        total_time_spent=spent,
        human_time_estimate=HUMAN[estimate],
        human_total_time_spent=HUMAN[spent],
    )


def valid(r, raw):
    success = r["expected"] < 400
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if success else None
    if not success:
        return ledger.encode(row) == ledger.encode(r["error"]), None
    expected = stats(*r["totals"])
    shape = (
        isinstance(row, dict)
        and row.keys() == expected.keys()
        and all(type(row[k]) is type(v) for k, v in expected.items())
    )
    return shape and row == expected, shape


def parent_valid(r, raw, ids):
    try:
        item = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False
    kind = r["kind"]
    expected = dict(
        project_id=ids["project"],
        iid=ids[kind],
        id=ids[kind[:-1] + "_id"],
        state="opened",
        time_stats=stats(*r["totals"]),
    )
    return isinstance(item, dict) and all(
        ledger.encode(item.get(k)) == ledger.encode(v) for k, v in expected.items()
    )


def project(r, status, media, headers, body, schema_ok, parent_ok):
    row = resource_projection(r, status, media, headers, body)
    checked = status == r["expected"] and status < 400
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "invalid time schema verdict")
    ledger.require(
        type(parent_ok) is bool if r["action"] == STATS and r["expected"] == 200 else parent_ok is None,
        "invalid parent verdict",
    )
    if schema_ok is False:
        row["differences"].append("schema")
    if parent_ok is False:
        row["differences"].append("parent")
    return dict(row, schema_ok=schema_ok, parent_ok=parent_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for r in requests(bool(handles)):
        method, path = target(r, ids)
        token = credentials[r["role"]]
        status, headers, raw = exchange(origin, token, method, path, r["payload"])
        media = headers.get("content-type", "").split(";")[0] == "application/json"
        body, shape = valid(r, raw)
        parent = None
        if r["action"] == STATS and r["expected"] == 200:
            code, fields, data = exchange(origin, token, "GET", path.rsplit("/", 1)[0], None)
            parent = (
                code == 200
                and fields.get("content-type", "").split(";")[0] == "application/json"
                and parent_valid(r, data, ids)
            )
        rows.append(
            project(
                r,
                status,
                media,
                sorted(set(headers) - {"content-type"}),
                body,
                shape if status == r["expected"] else None,
                parent,
            )
        )
        snapshots.append([status, headers, ledger.digest(raw), parent])
    handles["initialized"] = True
    return rows, snapshots[-len(list(requests(True))) :]
