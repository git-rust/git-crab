"""Loopback CI wire diagnostic. Never interprets a job step, variable or URL."""

import time
import zlib

import ledger
import pipelines_contract as c
import runner_data as d


class Lab:
    def __init__(self, http, pid, sha):
        self.http, self.pid, self.sha = http, pid, sha
        self.names = set()
        self.rows = []
        self.pipeline = self.runner = self.producer = self.consumer = None
        self.credential = self.active = None
        self.completed = False

    def check(self, ok, label):
        if not ok:
            self.row["differences"].append(label)
        return ok

    def ask(
        self,
        name,
        kind,
        *ids,
        actor="owner",
        status=200,
        data=None,
        headers=None,
        raw=False,
        waiting=False,
        collecting=False,
    ):
        ledger.require(name not in self.names, "reused selector")
        self.names.add(name)
        route = d.ROUTES[kind]
        self.row = dict(
            selector=name,
            route=route,
            role=actor,
            expected_status=status,
            status="blocked",
            differences=[],
        )
        self.rows.append(self.row)
        self.headers = {}
        if None in ids:
            return None
        method = route.split()[0]
        path = d.target(kind, *ids)
        deadline = time.monotonic() + 40 if collecting else None
        if collecting:
            ledger.require(kind == "archive" and status == 404 and not waiting, "unexpected collection probe")
            self.row["whole_before_collection"] = 0
        for attempt in range(41 if collecting else 21):
            code, self.headers, body = self.http(actor, method, path, data, headers or {})
            if deadline is not None:
                self.row.setdefault("first_status", code)
                if not self.check(time.monotonic() <= deadline, "collection_deadline") or code != 200:
                    break
                if not self.check(body == d.archive(d.SHORT), "unexpected_pending_archive"):
                    break
                self.row["whole_before_collection"] += 1
                self.row["sha256"] = ledger.digest(body)
                if attempt < 40:
                    time.sleep(1)
            elif waiting and code == 200 and body.strip() == b"[]" and attempt < 20:
                time.sleep(0.25)
            else:
                break
        self.row["status"] = code
        if not self.check(code == status, "status"):
            if status == 206:
                self.row["range_result"] = (
                    "whole-archive" if code == 200 and body == d.archive() else "other"
                )
            return None
        if raw:
            return body
        if status == 204:
            return self.check(not body, "empty")
        if status >= 400:
            return None
        if not self.check(
            (self.headers.get("content-type") or "").split(";")[0] == "application/json", "json"
        ):
            return None
        try:
            value = ledger.decode(body)
        except (ValueError, RecursionError):
            self.check(False, "json-body")
            return None
        if kind in {"list", "jobs", "pipeline_jobs", "tree"}:
            if self.check(
                isinstance(value, list) and all(isinstance(item, dict) for item in value), "list"
            ):
                return value
        elif self.check(isinstance(value, dict), "object"):
            return value
        return None

    def download(self, label, kind, *ids, expected, actor="owner", headers=None, status=200):
        data = self.ask(label, kind, *ids, actor=actor, raw=True, headers=headers, status=status)
        if data is not None:
            self.row["length"] = len(data)
            if self.check(data == expected, "bytes"):
                self.row["sha256"] = ledger.digest(data)
                return True
        return False

    def poll(self, stage, label=None):
        data = dict(token=self.credential, system_id=d.MANAGER, info=d.INFO)
        row = self.ask(stage, "poll", actor="anonymous", status=201 if label else 204, data=data)
        if not label or row is None:
            return None
        key = self.producer if label == "producer" else self.consumer
        if self.check(d.assigned(row, self.pid, self.pipeline, self.sha, key, label), "binding"):
            return row
        return None

    def append(self, name, start, chunk, gap=False):
        token = self.active
        headers = {
            "JOB-TOKEN": token,
            "Content-Type": "text/plain",
            "Content-Range": f"{start}-{start + len(chunk) - 1}",
        }
        body = self.ask(
            name,
            "append",
            self.producer,
            data=chunk,
            headers=headers,
            raw=True,
            actor="anonymous",
            status=416 if gap else 202,
        )
        if body is None:
            return False
        if gap:
            return self.check(self.headers.get("range") == f"0-{len(d.HEAD)}", "offset")
        return self.check(d.ack(self.headers, start + len(chunk)), "ack")

    def state(self, name, key, expected):
        row = self.ask(name, "job", self.pid, key)
        if row is not None:
            return self.check(
                c.matches(row, dict(id=key, status=expected, ref="main"))
                and c.matches(row.get("pipeline"), dict(id=self.pipeline, sha=self.sha))
                and c.matches(row.get("runner"), dict(id=self.runner)),
                "ownership",
            )
        return False

    def setup_runner(self):
        opts = dict(
            runner_type="project_type",
            project_id=self.pid,
            description="Synthetic",
            tag_list=["receipt"],
            run_untagged=False,
            paused=True,
        )
        self.ask("denied", "create", status=403, data=opts, actor="reporter")
        row = self.ask("create", "create", status=201, data=opts)
        if row is None or not self.check(
            c.positive(row.get("id"))
            and isinstance(row.get("token"), str)
            and bool(row["token"].strip()),
            "credentials",
        ):
            return False
        self.runner, self.credential = row["id"], row["token"]
        check = self.ask(
            "verify",
            "verify",
            data=dict(token=self.credential, system_id=d.MANAGER),
            actor="anonymous",
        )
        if check is None or not self.check(c.matches(check, dict(id=self.runner)), "identity"):
            return False
        rows = self.ask("registered", "list", self.pid)
        if rows is not None:
            self.check(
                len(rows) == 1
                and c.matches(
                    rows[0], dict(id=self.runner, runner_type="project_type", paused=True)
                )
                and "token" not in rows[0],
                "scope",
            )
        self.poll("paused")
        for stage, tag in (("mismatch", "other"), ("eligible", "receipt")):
            value = self.ask(stage, "edit", self.runner, data=dict(paused=False, tag_list=[tag]))
            if value is None or not self.check(
                c.matches(value, dict(id=self.runner, paused=False, tag_list=[tag])), "tags"
            ):
                return False
            if tag == "other":
                self.poll("not-eligible")
        return True

    def seed(self):
        rows = self.ask("queued", "jobs", self.pid, waiting=True)
        if rows is None or not self.check(
            len(rows) == 2 and all(c.positive(row.get("id")) for row in rows), "count"
        ):
            return
        jobs = {row.get("name"): row for row in rows if isinstance(row.get("name"), str)}
        if not self.check(set(jobs) == {"producer", "consumer"}, "jobs"):
            return
        pipeline = jobs["producer"].get("pipeline")
        if not self.check(
            isinstance(pipeline, dict)
            and c.positive(pipeline.get("id"))
            and all(
                c.matches(jobs[name], dict(status=state, runner=None, ref="main"))
                and c.matches(jobs[name].get("pipeline"), dict(id=pipeline["id"], sha=self.sha))
                for name, state in (("producer", "pending"), ("consumer", "created"))
            )
            and jobs["producer"]["id"] != jobs["consumer"]["id"],
            "queue",
        ):
            return
        self.producer, self.consumer = jobs["producer"]["id"], jobs["consumer"]["id"]
        self.pipeline = pipeline["id"]
        if not self.setup_runner():
            return
        producer = self.poll("assign.producer", "producer")
        if producer is None or not self.check(producer.get("dependencies") == [], "producer"):
            return
        self.active = producer["token"]
        self.poll("busy")
        self.state("running", self.producer, "running")
        self.append("prefix", 0, d.HEAD)
        self.download("persist", "trace", self.pid, self.producer, expected=d.HEAD)

    def finish(self, name, key, token, trace):
        data = dict(
            token=token,
            state="success",
            output=dict(bytesize=len(trace), checksum=f"crc32:{zlib.crc32(trace):08x}"),
        )
        return self.ask(name, "update", key, data=data, actor="anonymous", raw=True) is not None

    def resume(self, *, consumer_archive=None):
        if self.active is None:
            self.ask("resume", "job", self.pid, None)
            return
        if not self.state("recovered", self.producer, "running"):
            return
        self.poll("no-reassignment")
        self.download("recovered-prefix", "trace", self.pid, self.producer, expected=d.HEAD)
        self.append("replay", 0, d.HEAD)
        self.append("gap", len(d.HEAD) + 3, d.TAIL, True)
        self.download("unchanged", "trace", self.pid, self.producer, expected=d.HEAD)
        self.append("continue", len(d.HEAD), d.TAIL)
        payload, media = d.multipart()
        headers = {"JOB-TOKEN": self.active, "Content-Type": media}
        if (
            self.ask(
                "upload",
                "upload",
                self.producer,
                actor="anonymous",
                status=201,
                raw=True,
                data=payload,
                headers=headers,
            )
            is None
        ):
            return
        if not self.finish("finish.producer", self.producer, self.active, d.HEAD + d.TAIL):
            return
        job = self.poll("assign.consumer", "consumer")
        if job is None or not self.check(
            job["token"] != self.active
            and d.dependency(job.get("dependencies"), self.producer, job["token"]),
            "dependency",
        ):
            return
        if not self.download(
            "handoff",
            "dependency",
            self.producer,
            actor="anonymous",
            expected=d.archive(),
            headers={"JOB-TOKEN": job["token"]},
        ):
            return
        if consumer_archive is not None and not consumer_archive(job["token"]):
            return
        self.completed = self.finish("finish.consumer", self.consumer, job["token"], b"")

    def verify(self, stage):
        if not self.completed:
            self.ask(stage + ".blocked", "pipeline", self.pid, None)
            return
        self.poll(stage + ".idle")
        runner = self.ask(stage + ".runner", "detail", self.runner)
        if runner is not None:
            self.check(
                c.matches(runner, dict(id=self.runner, paused=False, tag_list=["receipt"])),
                "runner",
            )
        pipeline = self.ask(stage + ".pipeline", "pipeline", self.pid, self.pipeline)
        if pipeline is not None:
            self.check(
                c.pipeline(pipeline, self.pid, self.sha, "push", "success", self.pipeline),
                "aggregate",
            )
        for kind, keys in (("jobs", (self.pid,)), ("pipeline_jobs", (self.pid, self.pipeline))):
            rows = self.ask(stage + "." + kind, kind, *keys)
            if rows is not None:
                self.check(
                    len(rows) == 2
                    and all(
                        any(
                            c.matches(row, dict(id=key, name=label, status="success"))
                            and c.matches(row.get("runner"), dict(id=self.runner))
                            for row in rows
                        )
                        for key, label in ((self.producer, "producer"), (self.consumer, "consumer"))
                    ),
                    "unique-jobs",
                )
        path = (self.pid, self.producer)
        row = self.ask(stage + ".metadata", "job", *path)
        if row is not None:
            self.check(d.metadata(row.get("artifacts_file")), "archive-size")
        tree = self.ask(stage + ".tree", "tree", *path)
        if tree is not None:
            self.check(
                len(tree) == 1
                and c.matches(
                    tree[0],
                    dict(name="receipt.txt", path="receipt.txt", type="file", size=len(d.RECEIPT)),
                ),
                "tree",
            )
        for kind, expected in (
            ("trace", d.HEAD + d.TAIL),
            ("archive", d.archive()),
            ("file", d.RECEIPT),
        ):
            self.download(stage + "." + kind, kind, *path, expected=expected, actor="reporter")
            self.ask(stage + ".denied." + kind, kind, *path, actor="outsider", status=404)
        if self.download(
            stage + ".range",
            "archive",
            *path,
            expected=d.archive()[2:9],
            status=206,
            headers={"Range": "bytes=2-8"},
        ):
            self.check(
                self.headers.get("content-range") == f"bytes 2-8/{len(d.archive())}",
                "content-range",
            )

    def cleanup(self):
        if self.runner is not None:
            self.ask("remove", "remove", self.runner, status=204)
            rows = self.ask("removed", "list", self.pid)
            if rows is not None:
                self.check(not rows, "remaining")
