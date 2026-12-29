"""W07 CI parser, pipeline state and trigger-history observations before Runner pickup."""

import time

import ledger
import pipelines_contract as c


class Journey:
    def __init__(self, http, ids, pid, sha):
        self.http, self.ids, self.pid, self.sha = http, ids, pid, sha
        self.names = set()
        self.rows = []
        self.pipes = {}
        self.jobs = {}
        self.triggers = {}
        self.removed = []
        self.history = {}

    def check(self, ok, label, related=None):
        if not ok:
            self.row["differences"].append(label)
            if related:
                self.row["related"] = related
        return ok

    def request(
        self,
        name,
        kind,
        *keys,
        actor="owner",
        data=None,
        query=None,
        status=None,
        error=None,
        blocked=False,
    ):
        ledger.require(name not in self.names, "reused selector")
        self.names.add(name)
        route = c.ROUTES[kind]
        method = route.split()[0]
        if status is None:
            status = {"GET": 200, "POST": 201, "DELETE": 204}[method]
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
        response = self.http(actor, method, c.target(kind, self.pid, *keys, query=query), data)
        self.row["status"] = response["status"]
        if not self.check(response["status"] == status and response["transport"] is True, "status"):
            return None
        if status == 204:
            return self.check(response["empty"] is True, "empty")
        media = response["headers"].get("content-type")
        self.check(isinstance(media, str) and media.split(";")[0] == "application/json", "json")
        body = response["body"]
        if status >= 400:
            self.check(
                isinstance(body, dict) and bool(body.get("message") or body.get("error")), "error"
            )
            if error is not None:
                self.check(c.matches(body, dict(error=error)), "diagnostic")
            return None
        if kind in {"list", "jobs", "bridges", "variables", "triggers", "schedules", "schedule_history"}:
            if not self.check(
                isinstance(body, list) and all(isinstance(item, dict) for item in body), "list"
            ):
                return None
            self.row["count"] = len(body)
        elif not self.check(isinstance(body, dict), "object"):
            return None
        return body

    def lint(self, stage):
        for label, extra, issue in (
            ("base", "", None),
            ("retry", "  retry: 1\n", 726),
            ("services", "  services:\n    - 127.0.0.1:1/inert:test\n", 725),
        ):
            row = self.request(
                stage + "." + label,
                "lint",
                status=200,
                data=dict(content=c.PROBE + extra, include_jobs=True),
            )
            if row is not None:
                self.check(c.matches(row, dict(valid=True, errors=[], warnings=[])), "valid", issue)
                jobs = row.get("jobs")
                self.check(
                    isinstance(jobs, list)
                    and len(jobs) == 1
                    and c.matches(jobs[0], dict(name="probe", stage="test", script=[":"])),
                    "job",
                    issue,
                )
        row = self.request(
            stage + ".invalid",
            "lint",
            status=200,
            data=dict(content="probe:\n  script: [\n", include_jobs=True),
        )
        if row is not None:
            errors = row.get("errors")
            self.check(
                c.matches(row, dict(valid=False, jobs=[], merged_yaml=None))
                and isinstance(errors, list)
                and bool(errors)
                and all(isinstance(err, str) and err for err in errors),
                "syntax",
            )
        for old, new in (("sha", "content_ref"), ("ref", "dry_run_ref")):
            self.request(
                stage + ".conflict." + old,
                "stored",
                query={old: self.sha, new: self.sha},
                status=400,
                error=f"{old}, {new} are mutually exclusive",
            )
        for actor, code in (("outsider", 404), ("reporter", 403)):
            self.request(
                stage + ".denied." + actor,
                "lint",
                actor=actor,
                status=code,
                data=dict(content=c.ROOT),
            )

    def stored(self, stage):
        for mode, actor in (("graph", "reporter"), ("dry", "owner"), ("plain", "owner")):
            dry = mode == "dry"
            query = dict(
                content_ref="main",
                dry_run=str(dry).lower(),
                include_jobs=str(mode != "plain").lower(),
            )
            row = self.request(stage + "." + mode, "stored", actor=actor, query=query)
            if row is not None:
                self.check(c.matches(row, dict(valid=True, errors=[], warnings=[])), "valid")
                self.check(c.merged(row.get("merged_yaml")), "merged")
                includes = row.get("includes")
                self.check(
                    isinstance(includes, list)
                    and len(includes) == 1
                    and c.matches(
                        includes[0],
                        dict(type="local", location="ci/check.yml", context_sha=self.sha),
                    ),
                    "include",
                )
                if mode == "plain":
                    self.check("jobs" not in row, "unexpected-jobs")
                else:
                    self.check(c.lint_graph(row.get("jobs"), dry), "needs-and-stages")

    def record(self, label, row, source):
        if row is None:
            return False
        key = row.get("id")
        when = c.stamp(row.get("created_at"))
        if self.check(
            c.pipeline(row, self.pid, self.sha, source, "pending", key)
            and when is not None
            and all(item[0] != key and item[1] != row["iid"] for item in self.pipes.values()),
            "binding",
        ):
            self.pipes[label] = (key, row["iid"], when)
            return True
        return False

    def number(self, label):
        return self.pipes[label][0] if label in self.pipes else None

    def detail(self, stage, label, state, actor="owner"):
        number = self.number(label)
        row = self.request(stage, "detail", number, actor=actor)
        if row is None:
            return False
        source = label if label in ("api", "push") else "trigger"
        return self.check(
            c.pipeline(row, self.pid, self.sha, source, state, number)
            and row["iid"] == self.pipes[label][1]
            and c.stamp(row.get("created_at")) == self.pipes[label][2],
            "pipeline",
        )

    def graph(self, stage, label, canceled):
        number = self.number(label)
        rows = self.request(stage, "jobs", number, actor="reporter")
        if rows is not None and self.check(c.jobs(rows, number, canceled), "jobs"):
            keys = {row["name"]: row["id"] for row in rows}
            self.check(self.jobs.setdefault(label, keys) == keys, "history")

    def new_trigger(self, label):
        row = self.request("trigger." + label, "create", data=dict(description="Inert " + label))
        if row is None:
            return None
        self.check(c.agrees(row, None), "empty")
        if self.check(
            c.positive(row.get("id"))
            and row["id"] not in self.triggers.values()
            and c.matches(row.get("owner"), dict(id=self.ids["owner"]))
            and isinstance(row.get("token"), str)
            and bool(row["token"].strip()),
            "binding",
        ):
            self.triggers[label] = row["id"]
            self.history[label] = {}
            return row["token"]
        return None

    def observe(self, stage):
        blocked = len(self.triggers) != 2
        for label, key in self.triggers.items():
            row = self.request(stage + "." + label, "trigger", key, blocked=blocked)
            if row is not None:
                self.check(
                    c.matches(row, dict(id=key)) and c.agrees(row, c.latest(self.history[label])),
                    "last-used",
                    845,
                )
        rows = self.request(stage + ".list", "triggers", blocked=blocked)
        if rows is not None:
            self.check(
                len(rows) == 2
                and all(
                    any(
                        c.matches(row, dict(id=key))
                        and c.agrees(row, c.latest(self.history[label]))
                        for row in rows
                    )
                    for label, key in self.triggers.items()
                ),
                "last-used-list",
                845,
            )

    def history_seed(self):
        target, control = self.new_trigger("T"), self.new_trigger("U")
        if not target or not control or not self.check(target != control, "distinct"):
            return
        self.observe("empty")
        for label, group, token in (("A", "T", target), ("B", "T", target), ("C", "U", control)):
            if label != "A":
                time.sleep(0.05)
            row = self.request(
                "fire." + label, "fire", actor="anonymous", data=dict(ref="main", token=token)
            )
            if not self.record(label, row, "trigger"):
                return
            key, _, when = self.pipes[label]
            if not self.check(
                all(key > k and when != v for k, v in self.history["T"].items()), "distinct"
            ):
                return
            self.history[group][key] = when
            self.observe("after." + label)
        for label in ("B", "A"):
            key = self.number(label)
            if not self.detail("owned." + label, label, "pending"):
                return
            if not self.request("remove." + label, "delete", key):
                return
            self.removed.append(label)
            del self.history["T"][key]
            self.request("absent." + label, "detail", key, status=404)
            self.detail("survives." + label, "A" if label == "B" else "C", "pending")
            self.observe("removed." + label)

    def pipeline_set(self, name, labels):
        expected = {self.number(label) for label in labels}
        rows = self.request(name, "list", blocked=None in expected)
        if rows is not None:
            self.check(
                len(rows) == len(labels)
                and all(c.positive(row.get("id")) for row in rows)
                and [row["id"] for row in rows] == sorted(expected, reverse=True),
                "unexpected-pipelines",
            )

    def seed(self):
        self.lint("lint")
        for actor, ref, code in (
            ("outsider", "main", 404),
            ("reporter", "main", 403),
            ("owner", "w07-absent", 400),
        ):
            self.request("create." + actor, "api", actor=actor, status=code, data=dict(ref=ref))
        rows = self.request("push.list", "list", query=dict(source="push", ref="main"))
        if rows is not None and self.check(len(rows) == 1, "push-count"):
            self.record("push", rows[0], "push")
        self.pipeline_set("before.create", ("push",))
        self.record("api", self.request("create.api", "api", data=dict(ref="main")), "api")
        number = self.number("api")
        self.graph("before.jobs", "api", False)
        self.request("cancel.reporter", "cancel", number, data={}, status=403, actor="reporter")
        self.detail("after.denied", "api", "pending")
        row = self.request("cancel.owner", "cancel", number, data={}, status=200)
        if row is not None:
            self.check(c.pipeline(row, self.pid, self.sha, "api", "canceled", number), "cancel")
        self.history_seed()

    def verify(self, stage):
        self.stored(stage)
        for label in ("push", "api"):
            canceled = label == "api"
            state = "canceled" if canceled else "pending"
            self.detail(stage + "." + label, label, state, "reporter")
            self.graph(stage + ".jobs." + label, label, canceled)
            self.request(
                stage + ".denied." + label,
                "detail",
                self.number(label),
                status=404,
                actor="outsider",
            )
            rows = self.request(
                stage + ".list." + label,
                "list",
                query=dict(source=label, ref="main"),
                blocked=label not in self.pipes,
            )
            if rows is not None:
                self.check(
                    len(rows) == 1
                    and c.pipeline(rows[0], self.pid, self.sha, label, state, self.number(label)),
                    "filter",
                )
        for kind in ("bridges", "variables"):
            rows = self.request(stage + "." + kind, kind, self.number("api"))
            if rows is not None:
                self.check(not rows, "unexpected")
        if self.removed == ["B", "A"]:
            self.observe(stage + ".history")
            self.pipeline_set(stage + ".persisted", ("push", "api", "C"))
        else:
            self.request(stage + ".history.list", "triggers", blocked=True)
        for label in ("A", "B"):
            self.request(
                stage + ".absent." + label,
                "detail",
                self.number(label),
                status=404,
                blocked=label not in self.removed,
            )
        self.detail(stage + ".control", "C", "pending")
