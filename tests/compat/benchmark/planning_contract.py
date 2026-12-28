"""CE selectors and typed observations. Callers retain raw identities only in memory."""

from datetime import datetime
import re
from urllib.parse import urlencode

import ledger

SHARED = "spec/support/shared_examples/requests/api/"
SPEC = "spec/requests/api/"
RULES = {
    "count": ("lib/api/entities/issue_basic.rb", 39, "expose(:merge_requests_count"),
    "replacement": (
        "app/services/resource_events/change_milestone_service.rb",
        27,
        "milestone.blank? ? :remove : :add",
    ),
    "labels-add": (
        "app/services/resource_events/change_labels_service.rb",
        25,
        "labels = added_labels.map",
    ),
    "labels-remove": (
        "app/services/resource_events/change_labels_service.rb",
        30,
        "labels += removed_labels.map",
    ),
    "history-table": ("db/structure.sql", 63941, "ALTER TABLE ONLY resource_milestone_events"),
    "history-delete": (
        "db/structure.sql",
        63942,
        "(milestone_id) REFERENCES milestones(id) ON DELETE CASCADE",
    ),
    "project-issue": (SPEC + "issues/issues_spec.rb", 1412, "['references']['full']"),
    "filter": (SPEC + "issues/issues_spec.rb", 917, "iids:"),
    "board": (SPEC + "boards_spec.rb", 44, "have_gitlab_http_status(:created)"),
    "column": (SHARED + "boards_shared_examples.rb", 181, "['label']['name']"),
    "move": (SHARED + "boards_shared_examples.rb", 210, "['position']"),
    "invalid-column": (SHARED + "boards_shared_examples.rb", 188, "(:bad_request)"),
    "note": (SPEC + "notes_spec.rb", 234, "['body']"),
    "denied-note": (SPEC + "notes_spec.rb", 224, "(:not_found)"),
    "milestone": (
        SHARED + "resource_milestone_events_api_shared_examples.rb",
        15,
        "event.milestone.id",
    ),
    "pagination": (SHARED + "resource_milestone_events_api_shared_examples.rb", 39, "X-Total"),
    "label": (SHARED + "resource_label_events_api_shared_examples.rb", 75, "event.id"),
    "state": (SHARED + "resource_state_events_api_shared_examples.rb", 17, "event.state"),
}
ROUTES = {
    "create": "POST /projects/:id/issues",
    "issue": "GET /projects/:id/issues/:issue_iid",
    "edit": "PUT /projects/:id/issues/:issue_iid",
    "filter": "GET /projects/:id/issues",
    "label": "POST /projects/:id/labels",
    "note": "POST /projects/:id/issues/:noteable_id/notes",
    "note_detail": "GET /projects/:id/issues/:noteable_id/notes/:note_id",
    "board": "POST /projects/:id/boards",
    "board_detail": "GET /projects/:id/boards/:board_id",
    "column": "POST /projects/:id/boards/:board_id/lists",
    "columns": "GET /projects/:id/boards/:board_id/lists",
    "move": "PUT /projects/:id/boards/:board_id/lists/:list_id",
    "milestone": "POST /projects/:id/milestones",
    "delete": "DELETE /projects/:id/milestones/:milestone_id",
    "detail": "GET /projects/:id/issues/:eventable_id/resource_milestone_events/:event_id",
    **{
        kind + "_events": "GET /projects/:id/issues/:eventable_id/resource_" + kind + "_events"
        for kind in ("milestone", "label", "state")
    },
}


def positive(value):
    return type(value) is int and value > 0


def target(route, *ids, query=None):
    raw = ROUTES[route].split()[1]
    ledger.require(
        len(ids) == raw.count(":") and all(positive(v) for v in ids), "unbound W04 target"
    )
    values = iter(ids)
    path = re.sub(r":\w+", lambda _: str(next(values)), raw)
    return "/api/v4" + path + ("?" + urlencode(query) if query else "")


def matches(data, fields):
    return isinstance(data, dict) and all(
        k in data and ledger.encode(data[k]) == ledger.encode(v) for k, v in fields.items()
    )


def lists_match(rows, want):
    if not isinstance(rows, list) or len(rows) != len(want):
        return False
    return all(
        matches(row, dict(id=lid, position=position)) and matches(row.get("label"), dict(id=label))
        for position, (row, (lid, label)) in enumerate(zip(rows, want))
    )


def history(rows, kind, ids, want, issue, actor):
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        return ["list"], []
    actions = []
    seen = set()
    previous = None
    reverse = {v: k for k, v in ids.items() if positive(v)}
    failures = set()
    for item in rows:
        key = item.get("id")
        if not positive(key) or key in seen:
            failures.add("id")
        else:
            seen.add(key)
        if not matches(item, dict(resource_id=issue, resource_type="Issue")):
            failures.add("issue")
        if not matches(item.get("user"), dict(id=actor)):
            failures.add("actor")
        try:
            stamp = datetime.fromisoformat(item["created_at"])
            if stamp.tzinfo is None or previous and stamp < previous:
                failures.add("timestamp")
            else:
                previous = stamp
        except (ValueError, TypeError, KeyError):
            failures.add("timestamp")
        if kind == "state":
            state = item.get("state")
            actions.append(state if state in ("closed", "reopened") else "?")
        else:
            value = item.get(kind)
            ident = value.get("id") if isinstance(value, dict) else None
            name = reverse.get(ident, "?") if positive(ident) else "null" if value is None else "?"
            action = item.get("action")
            actions.append((action if action in ("add", "remove") else "?") + " " + name)
    if actions != want:
        failures.add("order")
    return sorted(failures), actions
