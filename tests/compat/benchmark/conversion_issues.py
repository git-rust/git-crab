"""D05. Reconcile e8_export issue rows with round A before staging the CE copy."""
from datetime import datetime
import re

import ledger


def instant(value):
    ledger.require(isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[-+][0-9]{2}:[0-5][0-9])",
        value), "invalid issue timestamp")
    return datetime.fromisoformat(value)


def matches(row, **expected):
    # PostgreSQL JSON booleans and numbers must stay distinct, even for ID 1.
    ledger.require(all(type(row[k]) is type(v) and row[k] == v for k, v in expected.items()),
                   "unexpected issue or transition field")


def transitions(issue, count, marker_created):
    events = issue["resource_state_events"]
    ledger.require(isinstance(events, list) and len(events) == count == 44, "incomplete UI history")
    previous_id = 0
    previous_time = instant(issue["created_at"])
    for index, event in enumerate(events):
        matches(event, issue_id=issue["id"], user_id=issue["author_id"], namespace_id=issue["namespace_id"],
                state="reopened" if index % 2 else "closed", imported_from=0,
                merge_request_id=None, epic_id=None, source_commit=None, source_merge_request_id=None,
                close_after_error_tracking_resolve=False, close_auto_resolve_prometheus_alert=False)
        stamp = instant(event["created_at"])
        ledger.require(type(event["id"]) is int and previous_id < event["id"] < 2**63
                       and stamp > previous_time, "out-of-order UI history")
        previous_id, previous_time = event["id"], stamp
    # e8_source creates the marker after capturing the work item's completed timeline.
    ledger.require(previous_time < marker_created, "late UI history")
    return len(events)


def check(data, state, owner, run_id):
    """The SQL export contains the work item and marker in IID order. The disposable issue is gone."""
    lines = data.split(b"\n")
    ledger.require(len(lines) == 3 and not lines[-1], "expected two exported UI issues")
    work, marker = map(ledger.decode, lines[:2])
    ui, proof = state["ui"], state["marker"]
    matches(ui, title="E7 work item " + run_id, description="Review **release**", state="opened", outsider=404)
    matches(proof, project_id=state["projects"]["ui"], retried=True, outsider=404)
    iids = (state["work_item"], proof["iid"], proof["deleted"])
    ledger.require(all(type(i) is int for i in iids) and 0 < iids[0] < iids[1] < iids[2] < 2**31,
                   "wrong or reused issue IID")
    namespace = work["namespace_id"]
    ledger.require(type(namespace) is int and 0 < namespace < 2**63, "invalid UI namespace")
    for row in (work, marker):
        matches(row, author_id=owner, project_id=proof["project_id"], namespace_id=namespace,
                state_id=1, state="opened", closed_at=None, closed_by_id=None, confidential=False,
                service_desk_reply_to=None, imported_from=0)
        ledger.require(type(row["id"]) is int and 0 < row["id"] < 2**63
                       and (row["discussion_locked"] is None or row["discussion_locked"] is False)
                       and instant(row["created_at"]) <= instant(row["updated_at"]), "invalid UI issue")
    matches(work, iid=iids[0], title=ui["title"], description=ui["description"])
    matches(marker, id=proof["id"], iid=iids[1], title=state["origin"], resource_state_events=[])
    ledger.require(work["id"] != marker["id"] and marker["description"] in (None, ""), "wrong UI marker")
    count = transitions(work, state["events"], instant(marker["created_at"]))
    return dict(ui_issues=2, issue_state_events=count)
