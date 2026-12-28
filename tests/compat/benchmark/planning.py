"""W04 independent board and issue lifecycles in two fresh private projects."""

import ledger
import planning_contract as c

COLORS = {"Blue": "#0055aa", "Red": "#cc0011"}
LABELS = ["add Blue", "add Red", "remove Blue"]
MILESTONES = ["add A", "add B"]
STATES = ["closed", "reopened"]
NOTE = "Review the two planning lanes"


class Journey:
    def __init__(self, http, ids, projects):
        self.http = http
        self.ids = ids
        self.owner = ids["owner"]
        self.projects = projects
        self.left = projects["left"]
        self.issues = {}
        self.labels = {}
        self.milestones = {}
        self.columns = {}
        self.rows = []
        self.names = set()
        self.stamps = {}
        self.first_event = None

    def request(
        self, name, kind, *keys, actor="owner", data=None, query=None, status=None, blocked=False
    ):
        ledger.require(name not in self.names, "reused selector")
        self.names.add(name)
        route = c.ROUTES[kind]
        method = route.split()[0]
        if status is None:
            status = {"GET": 200, "POST": 201, "PUT": 200, "DELETE": 204}[method]
        self.row = dict(
            selector=name,
            route=route,
            role=actor,
            expected_status=status,
            status="blocked",
            differences=[],
        )
        self.rows.append(self.row)
        if blocked or None in keys:
            return None
        response = self.http(actor, method, c.target(kind, *keys, query=query), data)
        self.row["status"] = response["status"]
        if not self.check(
            response["status"] == status and response["transport"] is True,
            "status",
            836 if kind == "detail" and status == 404 and response["status"] == 200 else None,
        ):
            return None
        if status == 204:
            self.check(response["empty"], "expected-empty")
            return True
        content = response["headers"].get("content-type")
        self.check(isinstance(content, str) and content.split(";")[0] == "application/json", "json")
        body = response["body"]
        if status >= 400:
            self.check(
                isinstance(body, dict) and bool(body.get("message") or body.get("error")), "error"
            )
            return None
        if kind in {"filter", "columns", "milestone_events", "label_events", "state_events"}:
            if not self.check(
                isinstance(body, list) and all(isinstance(item, dict) for item in body), "list"
            ):
                return None
            self.row["length"] = len(body)
            total = response["headers"].get("x-total")
            self.row["total"] = (
                int(total)
                if isinstance(total, str)
                and total.isascii()
                and total.isdigit()
                and len(total) <= 10
                else None
            )
            if query and "per_page" in query:
                self.check(
                    all(
                        response["headers"].get("x-" + k.replace("_", "-")) == str(query[k])
                        for k in ("per_page", "page")
                    ),
                    "pagination",
                )
        elif not self.check(isinstance(body, dict), "object"):
            return None
        return body

    def check(self, ok, label, related=None):
        if not ok and self.row["status"] != "blocked":
            self.row["differences"].append(label)
            if related and related not in self.row.setdefault("related_issues", []):
                self.row["related_issues"].append(related)
        return bool(ok)

    def bind(self, item, fields):
        if item is not None and self.check(
            c.matches(item, fields) and c.positive(item.get("id")), "identity"
        ):
            return item["id"]
        return None

    def unique(self, item, fields, objects):
        key = self.bind(item, fields)
        if key and self.check(key not in objects.values(), "duplicate-id"):
            return key
        return None

    def create_issue(self, side, iid, title):
        pid = self.projects[side]
        item = self.request(f"new.{side}.{iid}", "create", pid, data=dict(title=title))
        key = self.bind(item, dict(iid=iid, title=title, project_id=pid, state="opened"))
        if key and self.check(key not in self.issues.values(), "duplicate-global-id"):
            self.issues[side, iid] = key
            self.issue_contract(item, side, iid)

    def issue_contract(self, item, side, iid):
        self.check(
            c.matches(
                item, dict(id=self.issues[side, iid], iid=iid, project_id=self.projects[side])
            ),
            "id",
        )
        self.check(c.matches(item.get("author"), dict(id=self.owner)), "author")
        code = f"#{iid}"
        self.check(
            c.matches(
                item.get("references"),
                dict(short=code, relative=code, full="swap-lab/planning-" + side + code),
            ),
            "references",
        )
        self.check(c.matches(item, dict(merge_requests_count=0)), "merge_requests_count", 509)

    def board(self):
        main = self.request("board.create", "board", self.left, data=dict(name="Roadmap"))
        self.board_id = self.bind(main, dict(name="Roadmap"))
        self.request(
            "board.denied", "board_detail", self.left, self.board_id, actor="outsider", status=404
        )
        for position, name in enumerate(COLORS):
            label = self.labels[name]
            item = self.request(
                "column." + name,
                "column",
                self.left,
                self.board_id,
                data=dict(label_id=label),
                blocked=not label,
            )
            ident = self.bind(item, dict(position=position))
            if (
                ident
                and self.check(ident not in self.columns.values(), "duplicate-column")
                and self.check(c.matches(item.get("label"), dict(id=label, name=name)), "label")
            ):
                self.columns[name] = ident
        self.request(
            "column.invalid",
            "column",
            self.left,
            self.board_id,
            data=dict(label_id=999999),
            status=400,
        )
        self.lists("board.before", ["Blue", "Red"])
        first = self.columns.get("Blue")
        item = self.request(
            "board.move",
            "move",
            self.left,
            self.board_id,
            first,
            data=dict(position=1),
            blocked=len(self.columns) != 2,
        )
        if item is not None:
            self.check(c.matches(item, dict(id=first, position=1)), "position")
        self.lists("board.after", ["Red", "Blue"])

    def lists(self, name, order):
        items = self.request(
            name, "columns", self.left, self.board_id, blocked=len(self.columns) != 2
        )
        if items is not None:
            self.check(
                c.lists_match(items, [(self.columns[n], self.labels[n]) for n in order]), "order"
            )
            self.check(self.row["total"] == len(order), "x-total")

    def events(self, name, kind, want, *, query=None, total=None, related=None, record=False):
        blocked = {
            "state": False,
            "milestone": not all(self.milestones.values()),
            "label": not all(self.labels.values()),
        }[kind]
        items = self.request(
            name, kind + "_events", self.left, self.iid, blocked=blocked, query=query
        )
        if items is None:
            return []
        objects = {"label": self.labels, "milestone": self.milestones, "state": {}}[kind]
        issues, trace = c.history(items, kind, objects, want, self.issues["left", 1], self.owner)
        self.row.update(sequence=trace, expected_sequence=want)
        for issue in issues:
            self.check(False, issue, related if issue == "order" else None)
        self.check(self.row["total"] == (len(want) if total is None else total), "x-total", related)
        if record:
            stamp = [(item.get("id"), item.get("created_at")) for item in items]
            expected = self.stamps.setdefault(kind if record is True else record, stamp)
            self.check(ledger.encode(expected) == ledger.encode(stamp), "event-identity")
        return items

    def changes(self):
        for name, label in self.labels.items():
            body = self.request(
                "set." + name,
                "edit",
                self.left,
                self.iid,
                data=dict(labels=name),
                blocked=not label,
            )
            if body is not None:
                self.check(c.matches(body, dict(labels=[name], id=self.issues["left", 1])), "label")
        self.events("replacement.labels", "label", LABELS, related=823)
        for name in ("A", "B", "retry"):
            mid = self.milestones["B" if name == "retry" else name]
            item = self.request(
                "set." + name,
                "edit",
                self.left,
                self.iid,
                data=dict(milestone_id=mid),
                blocked=not mid,
            )
            if item is not None:
                self.check(c.matches(item.get("milestone"), dict(id=mid)), "milestone")
            if name == "A":
                rows = self.events("assign", "milestone", ["add A"])
                if rows and not self.row["differences"]:
                    self.first_event = rows[0]["id"]
            else:
                self.events(
                    "replacement." + name,
                    "milestone",
                    MILESTONES,
                    related=822,
                    record="same-assignment",
                )
        self.events(
            "replacement.page2",
            "milestone",
            ["add B"],
            query=dict(per_page=1, page=2),
            total=2,
            related=822,
        )
        self.deleted = self.request("delete.A", "delete", self.left, self.milestones["A"])
        for event, state in (("close", "closed"), ("reopen", "opened")):
            item = self.request(event, "edit", self.left, self.iid, data=dict(state_event=event))
            if item is not None:
                self.check(c.matches(item, dict(id=self.issues["left", 1], state=state)), "state")
        item = self.request("note.create", "note", self.left, self.iid, data=dict(body=NOTE))
        self.note = self.bind(item, dict(body=NOTE, system=False))

    def seed(self):
        self.create_issue("right", 1, "Control")
        self.create_issue("left", 1, "Planning")
        self.create_issue("left", 2, "Second")
        self.iid = 1 if ("left", 1) in self.issues else None
        self.request("missing.issue", "issue", self.left, 999999, status=404)
        self.request(
            "denied.write",
            "edit",
            self.left,
            self.iid,
            actor="outsider",
            data=dict(title="Denied"),
            status=404,
        )
        for name, color in COLORS.items():
            item = self.request(
                "label." + name, "label", self.left, data=dict(name=name, color=color)
            )
            self.labels[name] = self.unique(item, dict(name=name), self.labels)
        self.board()
        for title in ("A", "B"):
            item = self.request(
                "milestone." + title, "milestone", self.left, data=dict(title=title)
            )
            self.milestones[title] = self.unique(
                item, dict(title=title, state="active"), self.milestones
            )
        self.changes()

    def verify(self, stage):
        for side, iid, title in (
            ("left", 1, "Planning"),
            ("left", 2, "Second"),
            ("right", 1, "Control"),
        ):
            item = self.request(
                f"{stage}.{side}.{iid}",
                "issue",
                self.projects[side],
                iid,
                blocked=(side, iid) not in self.issues,
            )
            if item is None:
                continue
            self.issue_contract(item, side, iid)
            changed = side == "left" and iid == 1
            self.check(
                c.matches(
                    item, dict(title=title, state="opened", labels=["Red"] if changed else [])
                ),
                "state",
            )
            self.check(
                c.matches(item.get("milestone"), dict(id=self.milestones["B"]))
                if changed
                else c.matches(item, dict(milestone=None)),
                "milestone",
            )
        page = self.request(
            stage + ".filter",
            "filter",
            self.left,
            query={"iids[]": 2, "page": 1, "per_page": 1, "order_by": "created_at", "sort": "asc"},
            blocked=("left", 2) not in self.issues,
        )
        if page is not None:
            self.row["iids"] = [
                v if c.positive(v) and v <= 2 else "?" for v in (r.get("iid") for r in page)
            ]
            self.check(
                len(page) == 1
                and self.row["total"] == 1
                and c.matches(
                    page[0], dict(id=self.issues["left", 2], iid=2, project_id=self.left)
                ),
                "filter",
                735,
            )
        item = self.request(stage + ".note", "note_detail", self.left, self.iid, self.note)
        if item is not None:
            self.check(
                c.matches(item, dict(id=self.note, body=NOTE, system=False))
                and c.matches(item.get("author"), dict(id=self.owner)),
                "attribution",
            )
        self.request(
            stage + ".denied",
            "note_detail",
            self.left,
            self.iid,
            self.note,
            actor="outsider",
            status=404,
        )
        self.lists(stage + ".columns", ["Red", "Blue"])
        self.events(stage + ".state", "state", STATES, record=True)
        self.events(stage + ".labels", "label", LABELS, record=True, related=823)
        self.events(
            stage + ".milestones",
            "milestone",
            ["add B"] if self.deleted else MILESTONES,
            record=True,
            related=836 if self.deleted else 822,
        )
        self.request(
            stage + ".deleted-detail",
            "detail",
            self.left,
            self.iid,
            self.first_event,
            status=404,
            blocked=not self.deleted,
        )
