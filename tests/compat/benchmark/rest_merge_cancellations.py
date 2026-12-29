"""Diagnostic-only probes. No automatic merge is armed, no coverage links."""

from urllib.parse import quote

import ledger
import rest_issuable_awards as parents
import rest_merge_actions as actions
import rest_snippet_notes as common
from rest_client import resource_exchange as exchange, resource_projection

GROUP = parents.GROUP
PATH = parents.PATH
MODE = "single_engine_inactive_cancellations"
ROUTES = {"POST " + actions.reviews.MR + "/" + name: name for name in
          ("cancel_auto_merge", "cancel_merge_when_pipeline_succeeds")}
MESSAGE = "Can't cancel the automatic merge"


def check_ce(repo):
    actions.check_ce(repo)
    parents.check_ce(repo)


def requests():
    for route, name in ROUTES.items():
        current = name == "cancel_auto_merge"
        for role in actions.ROLES:
            if role in ("owner", "maintainer"):
                status = 409 if current else 201
                error = dict(message=MESSAGE) if current else dict(status="error", http_status=406, message=MESSAGE)
            else:
                status = {"reporter": 403 if current else 401, "anonymous": 401, "outsider": 404}[role]
                error = dict(message={401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Project Not Found"}[status])
            yield dict(id=route, name=name, step="inactive", role=role, expected=status, error=error)
        yield dict(id=route, name=name, step="absent", role="owner", expected=404, error={"message": "404 Not found"})


def target(req, ids):
    _, path = req["id"].split()
    path = path.replace(":id", quote(parents.project_key(req, ids), safe=""))
    return "/api/v4" + path.replace(":merge_request_iid", str(ids["iid"]) if req["step"] == "inactive" else "99999")


def digest():
    ids = dict(project=42, iid=1)
    return ledger.digest(ledger.encode([actions.PINS, parents.PINS, PATH, ROUTES, list(requests()),
                                        [target(r, ids) for r in requests()]]))


def inactive(row, ids, handles):
    if not (isinstance(row, dict) and all(common.numeric(row.get(k)) for k in ("project_id", "id", "iid"))
            and row["id"] == ids["merge_requests"] and row["project_id"] == ids["project"]
            and row["iid"] == ids["iid"] and row.get("source_branch") == "reaction"
            and row.get("target_branch") == "main" and row.get("state") == "opened"
            and row.get("merge_when_pipeline_succeeds") is False and actions.object_id(row.get("sha"))):
        return False
    return handles.setdefault("head", row["sha"]) == row["sha"]


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    path = f"merge_requests/{ids['iid']}"
    before = actions.get(origin, credentials["owner"], ids, path)
    ledger.require(inactive(before, ids, handles), "expected an open review without auto-merge")
    for req in requests():
        status, headers, raw = exchange(origin, credentials[req["role"]], "POST", target(req, ids), None)
        try:
            body = ledger.encode(ledger.decode(raw)) == ledger.encode(req["error"])
        except (ValueError, RecursionError):
            body = False
        media = headers.get("content-type", "").split(";")[0] == "application/json"
        row = resource_projection(req, status, media, sorted(set(headers) - {"content-type"}), body)
        after = actions.get(origin, credentials["owner"], ids, path)
        row["inactive_ok"] = inactive(after, ids, handles)
        if not row["inactive_ok"]:
            row["differences"].append("inactive")
        rows.append(row)
        snapshots.append([status, headers, ledger.digest(raw), ledger.digest(ledger.encode(after))])
    return rows, snapshots
