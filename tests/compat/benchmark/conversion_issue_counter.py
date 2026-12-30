"""D05. Compare the E8 issue counter transfer with a fresh import that omits it."""

from dataclasses import dataclass
from datetime import datetime

import conversion_copies as copies
from conversion_issues import instant, matches
from conversion_packages import copy_rows
import conversion_readers as readers
from fixtures_local import local
import ledger
import rest_client
import snapshot

TABLES = ("public.projects", "public.issues", "public.internal_ids")
MODES = ("transfer", "omit-control")
TITLE = "Write after migration"


def source(stream, digest, item):
    """Bind the usage-0 counter to the UI project's own namespace and both live rows."""
    project, namespace = str(item.project), str(item.issues[0]["namespace_id"])
    expected = {str(i["id"]): (str(i["iid"]), str(i["author_id"])) for i in item.issues}
    live = set()
    found = False
    high = None
    for table, row in copy_rows(stream, digest, tables=TABLES):
        if table == "public.projects":
            if row["id"] == project or row["project_namespace_id"] == namespace:
                ledger.require(not found and (row["id"], row["project_namespace_id"]) == (project, namespace),
                               "wrong UI project namespace")
                found = True
        elif table == "public.issues":
            if row["project_id"] == project or row["namespace_id"] == namespace or row["id"] in expected:
                ledger.require((row["project_id"], row["namespace_id"]) == (project, namespace)
                               and row["id"] not in live and expected.get(row["id"]) == (row["iid"], row["author_id"]),
                               "wrong live UI issue")
                live.add(row["id"])
        elif row["usage"] == "0" and row["namespace_id"] == namespace:
            ledger.require(high is None and row["project_id"] == r"\N" and row["last_value"] == str(item.deleted),
                           "wrong UI counter")
            high = int(row["last_value"])
    ledger.require(found and live == expected.keys() and high is not None, "missing UI project, issue or counter")
    return high


def read_source(folder, raw, item):
    digest = raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"]
    with copies.directory(folder.parent/"direct") as direct, copies.regular(direct, "ce.sql", True) as sql:
        return source(sql, digest, item)


COUNTERS = """
SELECT json_agg(json_build_array(p.api_id,c.last_iid))
FROM issue_counters c JOIN projects p ON p.id=c.project_id
"""
TRANSFER = b"""
UPDATE issue_counters c SET last_iid=:'high'::bigint
FROM projects p WHERE p.id=c.project_id AND p.api_id=:'project'::bigint
  AND c.last_iid=:'visible'::bigint AND c.last_iid < :'high'::bigint
RETURNING c.last_iid;
"""
FRESH = """
SELECT json_agg(json_build_array(i.id,p.api_id,i.iid,i.author,i.title,i.created_at,i.updated_at))
FROM issues i JOIN projects p ON p.id=i.project_id
WHERE NOT EXISTS (SELECT FROM gitlab_issue_imports m WHERE m.issue_id=i.id)
  AND NOT i.is_closed AND NOT i.confidential AND i.description_is_null
"""


def verify(home, env, item, expected):
    local.verify_database(home, env)
    rows = ledger.decode(local.pg(env, COUNTERS))
    ledger.require(ledger.encode(rows) == ledger.encode([[item.project, expected]]), "wrong target counter")


def reserve(home, env, item, high, mode):
    visible = item.issues[-1]["iid"]
    ledger.require(mode in MODES and high == item.deleted > visible, "wrong reservation")
    verify(home, env, item, visible)
    if mode == "omit-control":
        return visible
    observed = snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-v", f"high={high}",
                               "-v", f"visible={visible}", "-v", f"project={item.project}", data=TRANSFER)
    ledger.require(observed == f"{high}\n".encode(), "counter transfer failed")
    verify(home, env, item, high)
    return high


def request(app, token, item, *, iid=None, missing=False):
    root = f"/api/v4/projects/{item.project}/issues"
    if iid is None:
        method, path, payload, status = "POST", root, dict(title=TITLE), 201
    else:
        method, path, payload, status = "GET", f"{root}/{iid}", None, 404 if missing else 200
    code, headers, raw = rest_client.resource_exchange(app, token, method, path, payload)
    ledger.require(code == status and headers.get("content-type") == "application/json" and "location" not in headers,
                   "unexpected allocation response")
    return ledger.decode(raw)


@dataclass(frozen=True)
class Allocation:
    id: int
    iid: int
    created: datetime
    updated: datetime


def allocation(app, tokens, names, ids, item, iid, *, create):
    readers.check_users(app, tokens, names, ids)
    row = request(app, tokens["owner"], item, iid=None if create else iid)
    if not create and iid != item.deleted:
        absent = request(app, tokens["owner"], item, iid=item.deleted, missing=True)
        ledger.require(absent == {"message": "404 Not found"}, "deleted issue returned after write")
    ledger.require(type(row["id"]) is int and 0 < row["id"] < 2**63, "invalid issue ID")
    matches(row, project_id=item.project, iid=iid, title=TITLE, description=None, state="opened",
            imported=False, imported_from="none", confidential=False, closed_at=None, closed_by=None,
            web_url=f"{app.base}/{item.owner}/d05-{item.project}/-/work_items/{iid}")
    matches(row["author"], username=item.owner, id=ids["owner"])
    created, updated = instant(row["created_at"]), instant(row["updated_at"])
    ledger.require(created <= updated, "wrong allocation time")
    return Allocation(row["id"], row["iid"], created, updated)


def readback(home, env, item, issue):
    verify(home, env, item, issue.iid)
    (row,) = ledger.decode(local.pg(env, FRESH))
    expected = [issue.id, item.project, issue.iid, item.owner, TITLE]
    ledger.require(ledger.encode(row[:-2]) == ledger.encode(expected)
                   and (instant(row[-2]), instant(row[-1])) == (issue.created, issue.updated), "wrong local issue")


def measure(item, high, before, iid):
    ledger.require(type(iid) is int and iid == before+1 and high == item.deleted
                   and before in (item.issues[-1]["iid"], high), "unexpected allocation")
    return dict(deleted_iid_reservation_verified=iid > high, native_creations=1,
                iid_gap_after_import=high-item.issues[-1]["iid"],
                iid_gap_before_write=high-before,
                reused_deleted_iid=iid == item.deleted)
