"""W10 project callbacks, journal replay, durable effects and independent preferences."""

import re
import time

import effects_receiver as receiver
import ledger

S = "spec/requests/api/"
SHARED = "spec/support/shared_examples/requests/api/hooks_shared_examples.rb"
RULES = {
    "hook-filter": (S + "project_hooks_spec.rb", 53, "issues_events"),
    "hook-replay": (S + "project_hooks_spec.rb", 77, "resend web-hook event endpoint"),
    "success": (SHARED, 1173, "expect(json_response['response_status']).to eq(200)"),
    "denial": (SHARED, 1185, "have_gitlab_http_status(:forbidden)"),
    "reused-key": (
        "spec/services/web_hooks/events/resend_service_spec.rb",
        41,
        "idempotency_key: log.idempotency_key",
    ),
    "preferences": (
        S + "notification_settings_spec.rb",
        103,
        "notification_settings_for(project).level",
    ),
    "custom": (S + "notification_settings_spec.rb", 120, "level: 'custom', new_note: true"),
    "event": (S + "notification_settings_spec.rb", 124, "['new_note']).to be_truthy"),
}
ROUTES = {
    "create": "POST /projects/:id/hooks",
    "hooks": "GET /projects/:id/hooks",
    "hook": "GET /projects/:id/hooks/:hook_id",
    "history": "GET /projects/:id/hooks/:hook_id/events",
    "resend": "POST /projects/:id/hooks/:hook_id/events/:hook_log_id/resend",
    "issue": "POST /projects/:id/issues",
    "read": "GET /projects/:id/issues/:issue_iid",
    "global": "GET /notification_settings",
    "prefs": "GET /projects/:id/notification_settings",
    "update": "PUT /projects/:id/notification_settings",
}
TITLE = "W10 local receipt"


def positive(value):
    return type(value) is int and value > 0


def target(kind, *ids):
    route = ROUTES[kind].split()[1]
    ledger.require(
        len(ids) == route.count(":") and all(positive(n) for n in ids), "unbound W10 route"
    )
    values = iter(ids)
    return "/api/v4" + re.sub(r":\w+", lambda _: str(next(values)), route)


def matches(data, fields):
    return isinstance(data, dict) and all(
        k in data and ledger.encode(data[k]) == ledger.encode(v) for k, v in fields.items()
    )


def identity(data, pid, actor, issue, iid):
    return (
        matches(data, dict(event_type="issue", object_kind="issue"))
        and matches(data.get("project"), dict(id=pid))
        and matches(data.get("user"), dict(id=actor))
        and matches(
            data.get("object_attributes"),
            dict(project_id=pid, id=issue, iid=iid, title=TITLE, action="open", confidential=False),
        )
    )


def journal(rows, first, statuses):
    if not first.get("valid") or not isinstance(rows, list) or len(rows) != len(statuses):
        return False
    previous = None
    for row, status in zip(rows, statuses):
        if not (
            matches(
                row, dict(trigger="issue_hooks", response_status=status, request_data=first["body"])
            )
            and positive(row.get("id"))
            and (previous is None or previous > row["id"])
            and matches(
                row.get("request_headers"),
                {
                    "X-Gitlab-Token": "[REDACTED]",
                    "X-Gitlab-Event": "Issue Hook",
                    "Idempotency-Key": first["key"],
                },
            )
        ):
            return False
        previous = row["id"]
    return True


class Lab:
    def __init__(self, http, sink, pid, owner):
        self.http, self.sink, self.pid, self.owner = http, sink, pid, owner
        self.names = set()
        self.rows = []
        self.hook = self.filtered = self.issue = self.iid = self.failed = None
        self.first = {}
        self.original = None
        self.log_ids = None

    def start(self, label, route, actor, status):
        ledger.require(label not in self.names, "reused selector")
        self.names.add(label)
        self.row = dict(
            selector=label,
            route=route,
            role=actor,
            expected_status=status,
            status="blocked",
            differences=[],
        )
        self.rows.append(self.row)

    def check(self, ok, label):
        if not ok:
            self.row["differences"].append(label)
        return ok

    def request(self, name, kind, *ids, actor="owner", status=200, data=None, wait=0):
        self.start(name, ROUTES[kind], actor, status)
        if None in ids:
            return None
        method = ROUTES[kind].split()[0]
        path = target(kind, *ids)
        for attempt in range(41):
            response = self.http(actor, method, path, data)
            body = response["body"]
            if not (
                wait
                and response["status"] == 200
                and isinstance(body, list)
                and len(body) < wait
                and attempt < 40
            ):
                break
            time.sleep(0.1)
        self.row["status"] = response["status"]
        if not self.check(response["status"] == status and response["transport"] is True, "status"):
            return None
        if status >= 400:
            self.check(
                isinstance(body, dict) and bool(body.get("message") or body.get("error")), "error"
            )
            return None
        self.check(
            (response["headers"].get("content-type") or "").split(";")[0] == "application/json",
            "json",
        )
        if self.sink is not None and kind in {"hooks", "history", "hook", "create"}:
            self.check(self.sink.token.encode() not in ledger.encode(body), "masked")
        if kind in {"hooks", "history"}:
            if not self.check(
                isinstance(body, list) and all(isinstance(item, dict) for item in body), "list"
            ):
                return None
            self.row["count"] = len(body)
        elif not self.check(isinstance(body, dict), "object"):
            return None
        return body

    def preferences(self):
        self.request("anonymous", "global", actor="anonymous", status=401)
        self.original = self.request("before", "global")
        row = self.request("inherited", "prefs", self.pid)
        if row is not None:
            self.check(row == {"level": "global"}, "inherit")
        self.request(
            "denied", "update", self.pid, actor="outsider", status=404, data=dict(level="watch")
        )
        for label, fields in (
            ("custom", dict(level="custom", new_note=True, moved_project=True)),
            ("patch", dict(fixed_pipeline=False)),
        ):
            row = self.request(label, "update", self.pid, data=fields)
            if row is not None:
                self.custom(row, label == "patch")

    def custom(self, row, patched=True):
        expected = dict(new_note=True, moved_project=True)
        if patched:
            expected["fixed_pipeline"] = False
        self.check(
            matches(row, dict(level="custom")) and matches(row.get("events"), expected),
            "custom-events",
        )

    def callbacks(self, name, count):
        self.start(name, None, "receiver", count)
        items = self.sink.await_count(count)
        self.row["status"] = len(items)
        if not self.check(receiver.same(items, count), "attempts"):
            return False
        self.first = items[0]
        return self.check(
            identity(self.first["body"], self.pid, self.owner, self.issue, self.iid), "payload"
        )

    def queue(self, name, read, expected):
        self.start(name, None, "queue", list(expected))
        actual = read()
        self.row["status"] = list(actual)
        self.check(actual == expected, "durability")

    def seed(self):
        self.preferences()
        opts = dict(url=self.sink.url, token=self.sink.token, push_events=False, issues_events=True)
        self.request("forbidden", "create", self.pid, actor="reporter", data=opts, status=403)
        row = self.request("create", "create", self.pid, data=opts, status=201)
        if row is None or not self.check(
            positive(row.get("id")) and matches(row, dict(issues_events=True, push_events=False)),
            "hook",
        ):
            return False
        self.hook = row["id"]
        # Same receiver, disjoint trigger. No push is made.
        row = self.request(
            "filter",
            "create",
            self.pid,
            data=dict(opts, push_events=True, issues_events=False),
            status=201,
        )
        if row is None or not self.check(
            positive(row.get("id"))
            and row["id"] != self.hook
            and matches(row, dict(issues_events=False, push_events=True)),
            "filter",
        ):
            return False
        self.filtered = row["id"]
        row = self.request("issue", "issue", self.pid, data=dict(title=TITLE), status=201)
        if row is None or not self.check(
            positive(row.get("id"))
            and positive(row.get("iid"))
            and matches(row, dict(project_id=self.pid, title=TITLE)),
            "issue",
        ):
            return False
        self.issue, self.iid = row["id"], row["iid"]
        return self.callbacks("accepted", 1)

    def resume(self, counts):
        if not self.first or not self.callbacks("retry", 2):
            self.request("resend", "resend", self.pid, self.hook, None, data={}, status=201)
            return
        rows = self.request("failed", "history", self.pid, self.hook, wait=1)
        self.queue("logged", counts, (0, 1))
        if rows is not None and self.check(journal(rows, self.first, ["503"]), "journal"):
            self.failed = rows[0]["id"]
        self.request(
            "resend.denied",
            "resend",
            self.pid,
            self.hook,
            self.failed,
            actor="reporter",
            status=403,
            data={},
        )
        row = self.request(
            "resend", "resend", self.pid, self.hook, self.failed, status=201, data={}
        )
        if row is not None:
            self.check(matches(row, dict(response_status=200)), "ack")
            self.callbacks("delivered", 3)

    def verify(self, stage):
        row = self.request(stage + ".project", "prefs", self.pid)
        if row is not None:
            self.custom(row)
        row = self.request(stage + ".global", "global")
        if row is not None:
            self.check(row == self.original, "global")
        row = self.request(stage + ".other", "prefs", self.pid, actor="reporter")
        if row is not None:
            self.check(row == {"level": "global"}, "independent")
        self.request(stage + ".private", "prefs", self.pid, actor="outsider", status=404)
        row = self.request(stage + ".issue", "read", self.pid, self.iid)
        if row is not None:
            self.check(matches(row, dict(id=self.issue, title=TITLE, state="opened")), "issue")
        hooks = self.request(stage + ".hooks", "hooks", self.pid)
        if hooks is not None:
            self.check(
                len(hooks) == 2
                and all(
                    any(matches(h, dict(id=key)) for h in hooks)
                    for key in (self.hook, self.filtered)
                ),
                "inventory",
            )
        row = self.request(stage + ".detail", "hook", self.pid, self.hook)
        if row is not None:
            self.check(
                matches(
                    row,
                    dict(id=self.hook, url=self.sink.url, push_events=False, issues_events=True),
                ),
                "settings",
            )
        self.request(
            stage + ".denied", "history", self.pid, self.hook, actor="reporter", status=403
        )
        rows = self.request(stage + ".ignored", "history", self.pid, self.filtered)
        if rows is not None:
            self.check(not rows, "unexpected")
        rows = self.request(
            stage + ".history", "history", self.pid, self.hook, wait=2 if self.failed else 0
        )
        if rows is not None and self.check(journal(rows, self.first, ["200", "503"]), "journal"):
            ids = [row["id"] for row in rows]
            if self.log_ids is None:
                self.log_ids = ids
            self.check(ids == self.log_ids and ids[1] == self.failed, "stable-ids")
        if self.failed:
            self.callbacks(stage + ".receiver", 3)
