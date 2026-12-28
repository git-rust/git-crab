"""W05 same-project merge request transitions. All raw objects stay in memory."""

import re
import subprocess
import time

import ce_sources
import git_content
import ledger
import oracle

GUIDE = git_content.git.GUIDE
TITLE = "Review guide"
ROOT = "/projects/:id/merge_requests"
MR = ROOT + "/:merge_request_iid"
THREADS = ROOT + "/:noteable_id/discussions"
THREAD = THREADS + "/:discussion_id"
SPECS = "spec/requests/api/"
SHARED = "spec/support/shared_examples/requests/api/"
CASES = {
    # method, route, expected HTTP status, RSpec family and example
    "create": ("POST", ROOT, 201, "merge_requests", 2870),
    "detail": ("GET", MR, 200, "merge_requests", 1807),
    "diffs": ("GET", MR + "/diffs", 200, "merge_requests", 2441),
    "versions": ("GET", MR + "/versions", 200, "merge_request_diffs", 18),
    "version": ("GET", MR + "/versions/:version_id", 200, "merge_request_diffs", 67),
    "comment": ("POST", THREADS, 201, "diff_discussions", 32),
    "thread": ("GET", THREAD, 200, "diff_discussions", 18),
    "reply": ("POST", THREAD + "/notes", 201, "diff_discussions", 77),
    "list": ("GET", THREADS, 200, "discussions", 79),
    "start.absent": ("POST", THREADS, 400, "discussions", 181),
    "start.empty": ("POST", THREADS, 400, "discussions", 181),
    "reply.absent": ("POST", THREAD + "/notes", 400, "discussions", 306),
    "reply.empty": ("POST", THREAD + "/notes", 400, "discussions", 306),
    "resolve.absent": ("PUT", THREAD, 400, "resolvable_discussions", 85),
    "resolve.empty": ("PUT", THREAD, 400, "resolvable_discussions", 85),
    "resolve": ("PUT", THREAD, 200, "resolvable_discussions", 37),
    "unresolve": ("PUT", THREAD, 200, "resolvable_discussions", 70),
    "denied": ("PUT", MR + "/merge", 401, "merge_requests", 4308),
    "stale": ("PUT", MR + "/merge", 409, "merge_requests", 4316),
    "merge": ("PUT", MR + "/merge", 200, "merge_requests", 4323),
}
REPORTER = {"detail", "diffs", "versions", "version", "comment", "thread", "denied"}
READ = ("detail", "diffs", "versions", "version")
HISTORY = (*READ, "version", "thread")
STAGES = {
    "open": ("create", *READ, "list", "start.absent", "list", "start.empty", "list",
             "comment", "reply.absent", "thread", "reply.empty", "thread", "reply", "thread",
             "resolve", "thread", "resolve.absent", "thread", "resolve.empty", "thread", "unresolve", "thread"),
    "push": HISTORY,
    "restarted": (*HISTORY, "reply", "resolve", "thread", "denied", *HISTORY, "stale", *HISTORY, "merge", "detail"),
    "merged": HISTORY,
}


def catalog(checkout):
    specs, result = {}, {}
    for case, (method, route, status, family, line) in CASES.items():
        path = (SHARED + family + "_shared_examples.rb" if family.endswith("discussions")
                else SPECS + family + "_spec.rb")
        if path not in specs:
            specs[path] = subprocess.check_output([*ce_sources.git(checkout), "show", ledger.CE + ":" + path])
        content = specs[path]
        if not content.splitlines()[line - 1].strip().startswith((b"it '", b'it "')):
            raise ValueError("unavailable CE selector")
        result[case] = dict(route=method + " " + route, selector=f"{path}#L{line}", expected_status=status,
                            role="reporter" if case in REPORTER else "owner", source_sha256=ledger.digest(content))
    return result


def profile():
    for name in CASES:
        yield dict(case_id="w05." + name, role="reporter" if name in REPORTER else "owner", domain="W05",
                   driver="contract", client="rest-v4", data_state="private-review", config="merge-commit",
                   legs=list(ledger.LEGS), steps=[
                       dict(id=f"{stage}.{n}", kind="write" if CASES[name][0] != "GET" else
                            "read" if stage == "open" else "readback")
                       for stage, cases in STAGES.items() for n, case in enumerate(cases) if case == name])


def mappings(catalogue):
    for route in sorted({v["route"] for v in catalogue.values()}):
        keys = [k for k, v in catalogue.items() if v["route"] == route]
        yield dict(kind="rest", id=route, domain="W05", fixture="private-review", clients=["rest-v4"],
                   roles=sorted({catalogue[k]["role"] for k in keys}), data_states=["private-review"],
                   scenario_ids=["w05." + k for k in keys])


def number(value):
    return type(value) is int and value > 0


def valid_time(value):
    try:
        oracle.timestamp(value, "")
        return True
    except oracle.Failure:
        return False


def diff_errors(diffs, advanced):
    errors = git_content.errors(diffs, [dict(new_path=GUIDE, old_path=GUIDE, new_file=False,
                                             renamed_file=False, deleted_file=False)], "/diffs")
    if not errors:
        patch = diffs[0].get("diff")
        lines = patch.splitlines() if isinstance(patch, str) else []
        if "+Review the changes." not in lines or ("+Read back the new branch." in lines) != advanced:
            errors.append("patch")
    return errors


class Review:
    def __init__(self, base, topic, project, actors):
        self.base = base
        self.heads = [topic]
        self.ids = {}
        self.versions = {}
        self.project = project
        self.actors = actors
        self.notes = []
        self.rows = []
        self.thread = None
        self.merged = None
        self.resolved = False
        self.position = dict(position_type="text", base_sha=base, start_sha=base, head_sha=topic,
                             old_path=GUIDE, new_path=GUIDE, new_line=2)

    def start(self, stage, request):
        self.stage, self.request, self.step = stage, request, 0

    def call(self, name, payload=None, *, version=None, ready=None):
        method, route, status, _, _ = CASES[name]
        path = route.replace(":id", str(self.project)).replace(":merge_request_iid", str(self.ids.get("iid")))
        path = path.replace(":noteable_id", str(self.ids.get("iid"))).replace(":discussion_id", str(self.thread))
        if version is not None:
            path = path.replace(":version_id", str(version))
        role = "reporter" if name in REPORTER else "owner"
        if ready is not None and method != "GET":
            raise ValueError("no mutation retries")
        deadline = time.monotonic() + 10
        timed_out = False
        while True:
            code, headers, body = self.request(role, method, path, payload)
            if code != status or ready is None or ready(body):
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.25)
        self.errors = []
        if timed_out:
            self.errors.append("readiness_timeout")
        if code != status:
            self.errors.append("status")
        if headers.get("Content-Type") != "application/json":
            self.errors.append("media_type")
        if name in ("versions", "list", "diffs") and not all(
                k in headers for k in ("X-Page", "X-Total", "X-Per-Page", "Link")):
            self.errors.append("pagination")
        self.rows.append(dict(case_id="w05." + name, step=f"{self.stage}.{self.step}", status=code,
                              differences=self.errors))
        if code >= 400:
            self.rows[-1]["envelope"] = next((k for k in ("error", "message")
                                             if isinstance(body, dict) and k in body), "other")
        self.step += 1
        return body

    def require(self, ok, reason):
        if not ok:
            self.errors.append(reason)
            raise git_content.t05.Difference("blocked_by_" + reason)

    def check(self, data, **expected):
        self.errors.extend(git_content.errors(data, expected))

    def open(self):
        data = self.call("create", dict(title=TITLE, source_branch="topic", target_branch="main"))
        self.require(isinstance(data, dict) and all(number(data.get(k)) for k in ("id", "iid")), "mr_identity")
        self.ids = {k: data[k] for k in ("id", "iid")}
        self.check(data, title=TITLE, state="opened", project_id=self.project,
                   source_branch="topic", target_branch="main")

    def detail(self):
        tip = self.heads[0]
        data = self.call("detail", ready=lambda d: isinstance(d, dict) and d.get("sha") == tip
                         and isinstance(d.get("diff_refs"), dict) and d["diff_refs"].get("head_sha") == tip)
        self.check(data, **self.ids, project_id=self.project, title=TITLE, target_branch="main", source_branch="topic",
                   author={"id": self.actors["owner"]}, sha=tip,
                   diff_refs=dict(base_sha=self.base, start_sha=self.base, head_sha=tip))
        if self.merged is None:
            self.check(data, state="opened", merge_commit_sha=None, merged_at=None)
            self.require(isinstance(data, dict) and data.get("state") == "opened", "not_open")
        else:
            self.check(data, **self.merged, state="merged", merge_user=dict(id=self.actors["owner"]))

    def history(self):
        self.detail()
        changes = self.call("diffs")
        self.errors.extend(diff_errors(changes, len(self.heads) > 1))
        versions = self.call("versions", ready=lambda v: isinstance(v, list) and len(v) == len(self.heads)
                             and isinstance(v[0], dict) and v[0].get("head_commit_sha") == self.heads[0]
                             and v[0].get("state") == "collected")
        self.require(isinstance(versions, list) and len(versions) == len(self.heads)
                     and all(isinstance(v, dict) and number(v.get("id")) for v in versions), "version_identity")
        for row, tip in zip(versions, self.heads, strict=True):
            version_id = self.versions.setdefault(tip, row["id"])
            self.check(row, id=version_id, merge_request_id=self.ids["id"], base_commit_sha=self.base,
                       start_commit_sha=self.base, head_commit_sha=tip, state="collected")
        self.require(len(set(self.versions.values())) == len(self.heads), "version_replaced")
        for index, tip in enumerate(self.heads):
            version = self.call("version", version=self.versions[tip])
            chain = self.heads[index:] + [self.base]
            commits = [dict(id=h, parent_ids=[p]) for h, p in zip(chain[:-1], chain[1:], strict=True)]
            self.check(version, id=self.versions[tip], head_commit_sha=tip, commits=commits)
            self.errors.extend(diff_errors(version.get("diffs") if isinstance(version, dict) else None,
                                           tip != self.heads[-1]))
        if self.thread:
            self.discussion()

    def note(self, data, text, actor):
        self.require(isinstance(data, dict) and number(data.get("id"))
                     and all(n["id"] != data["id"] for n in self.notes), "note_identity")
        expected = dict(id=data["id"], body=text, type="DiffNote", author=dict(id=self.actors[actor]))
        self.notes.append(expected)
        self.check(data, **expected)

    def comment(self):
        before = self.call("list")
        self.require(isinstance(before, list), "discussion_list")
        for case, payload in (("start.absent", None), ("start.empty", {})):
            self.call(case, payload)
            if ledger.encode(self.call("list")) != ledger.encode(before):
                self.errors.append("changed_discussions")
        text = "Review the second line"
        data = self.call("comment", dict(body=text, position=self.position))
        self.require(isinstance(data, dict) and isinstance(data.get("id"), str)
                     and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", data["id"]) and isinstance(data.get("notes"), list)
                     and len(data["notes"]) == 1, "thread_identity")
        self.thread = data["id"]
        self.note(data["notes"][0], text, "reporter")
        self.check(data["notes"][0], position=self.position)
        self.reject("reply")

    def reject(self, operation):
        for suffix, payload in ((".absent", None), (".empty", {})):
            self.call(operation + suffix, payload)
            self.discussion()

    def reply(self, text):
        self.note(self.call("reply", dict(body=text)), text, "owner")

    def discussion(self, action="thread"):
        if action != "thread":
            self.resolved = action == "resolve"
        data = self.call(action, None if action == "thread" else dict(resolved=self.resolved))
        expected = [dict(n, resolved=self.resolved) for n in self.notes]
        self.check(data, id=self.thread, individual_note=False, resolvable=True, resolved=self.resolved, notes=expected)
        if isinstance(data, dict) and isinstance(data.get("notes"), list):
            for note in data["notes"]:
                if not isinstance(note, dict):
                    continue
                if self.resolved and not valid_time(note.get("resolved_at")):
                    self.errors.append("resolution_time")
                if not self.resolved and note.get("resolved_at") is not None:
                    self.errors.append("unexpected_resolution_time")
                position = note.get("position")
                if not isinstance(position, dict) or position.get("head_sha") not in self.heads:
                    self.errors.append("position_head")
                else:
                    self.check(position, **(self.position | {"head_sha": position["head_sha"]}))

    def accept(self, name):
        tip = self.heads[-1 if name == "stale" else 0]
        data = self.call(name, dict(sha=tip, should_remove_source_branch=False))
        if name == "denied":
            self.check(data, message="401 Unauthorized")
        elif name == "stale":
            if not isinstance(data, dict) or not str(data.get("message", "")).startswith(
                    "SHA does not match HEAD of source branch"):
                self.errors.append("stale_message")
        else:
            self.require(isinstance(data, dict) and valid_time(data.get("merged_at"))
                         and isinstance(data.get("merge_commit_sha"), str)
                         and re.fullmatch("[a-f0-9]{40}", data["merge_commit_sha"]), "merge_identity")
            self.merged = {k: data[k] for k in ("merge_commit_sha", "merged_at")}
            self.check(data, **self.ids, state="merged", merge_user=dict(id=self.actors["owner"]))
