"""R00. Cross-check a single private contribution across W01 through W05."""
import re

import git_content
import ledger
import reviews

BASE = "/projects/:id"
MEMBER = BASE+"/members/:user_id"
ISSUES = BASE+"/issues"
ISSUE = ISSUES+"/:issue_iid"
BRANCH = BASE+"/repository/branches/:branch"
OWNER = "owner"
DEV = "developer"
NAMES = {OWNER: "r00owner", DEV: "r00dev"}
PROJECT = "journey"
PATH = NAMES[OWNER]+"/"+PROJECT
TITLE = "Document a synthetic change"
COMMENT = "Please confirm the new line"
REPLY = "Confirmed in the contributor clone"
REMAINDER = ["UI", "GraphQL", "CI", "Runner", "packages", "OCI", "deployment", "release",
             "webhook", "mail", "LFS", "rename_transfer", "isolated_domain_baselines", "CE", "DB_swap",
             "performance", "registry_closure"]


class Handoff(Exception):
    """Fixed diagnostic identifiers, independent of responses and user data."""

    def __init__(self, owner, step):
        super().__init__(step)
        self.owner, self.step = owner, step


def check(ok, owner, step):
    if not ok:
        raise Handoff(owner, step)


def fields(actual, expected, owner, step):
    check(not git_content.errors(actual, expected), owner, step)


def identity(data, owner):
    check(isinstance(data, dict) and all(reviews.number(data.get(key)) for key in ("id", "iid", "project_id")),
          owner, "resource_identity")
    return {key: data[key] for key in ("id", "iid", "project_id")}


def link(issue, mr, related, back, decoy):
    """Successful independent reads can refer to the wrong work item."""
    check(isinstance(related, list) and len(related) == 1 and identity(related[0], "W05") == issue,
          "W05", "mr_to_issue")
    check(isinstance(back, list) and len(back) == 1 and identity(back[0], "W04") == mr, "W04", "issue_to_mr")
    check(decoy == [], "W04", "unrelated_issue")


def merge_graph(base, source, merged, parents, same_tree):
    check(all(isinstance(oid, str) and re.fullmatch("[0-9a-f]{40}", oid)
              for oid in (base, source, merged)) and len({base, source, merged}) == 3, "W05", "merge_identity")
    check(parents == [base, source] and same_tree is True, "W03", "merge_graph")


def start(fault):
    if fault not in ("none", "wrong-issue"):
        raise ValueError("unapproved negative control")
    return dict(mode="composed_contributor", stage="preflight", fault=fault, paired=False,
                behavioral_passes=0, ce_sha=ledger.CE, blocked_legs=list(ledger.LEGS),
                component_votes=0, remaining=REMAINDER.copy(), steps=[], requested_routes=[], git=[])


class Journey:
    def __init__(self, result, routes):
        self.result = result
        self.routes = routes
        self.values = {}
        self.actors = {}
        self.merged = None
        self.notes = []

    def phase(self, stage, request):
        self.result["stage"] = stage
        self.request = request

    def call(self, owner, name, actor, method, route, payload=None, *, status=200, **ids):
        key = method+" "+route
        if key not in self.routes or actor not in NAMES:
            raise ValueError("unregistered contributor request")
        values = self.values | ids
        path = re.sub(r":([a-z_]+)", lambda match: str(values[match[1]]), route)
        if not re.fullmatch(r"/[a-zA-Z0-9/_-]+", path):
            raise ValueError("unexpected path")
        code, headers, body = self.request(actor, method, path, payload)
        rows = self.result["steps"]
        selector = f"{self.result['stage']}.{name}.{len(rows)+1}"
        ledger.token(selector)
        rows.append(dict(owner=owner, selector=selector, role=actor, route=key, status=code))
        check(code == status, owner, name+"_status")
        if status in (200, 201):
            check(headers.get("Content-Type") == "application/json", owner, name+"_content_type")
        return body

    def setup(self):
        for actor, username in NAMES.items():
            user = self.call("W01", "self", actor, "GET", "/user")
            check(user.get("username") == username and reviews.number(user.get("id"))
                  and user.get("is_admin", False) is False, "W01", "actor")
            self.actors[actor] = user["id"]
        check(len(set(self.actors.values())) == 2, "W01", "distinct_actors")
        item = self.call("W02", "project", OWNER, "POST", "/projects", dict(
            name=PROJECT, path=PROJECT, visibility="private", default_branch="main",
            auto_devops_enabled=False, builds_access_level="enabled" if "ci" in self.result else "disabled",
            initialize_with_readme=False), status=201)
        check(reviews.number(item.get("id")), "W02", "project_id")
        self.values.update(id=item["id"], user_id=self.actors[DEV])
        member = self.call("W02", "grant", OWNER, "POST", BASE+"/members",
                           dict(user_id=self.actors[DEV], access_level=30), status=201)
        fields(member, dict(id=self.actors[DEV], access_level=30), "W02", "granted_role")
        fields(self.call("W02", "membership", OWNER, "GET", MEMBER),
               dict(id=self.actors[DEV], access_level=30), "W02", "member_role")

    def private(self, actor, remote):
        project = self.call("W02", "private_project", actor, "GET", BASE)
        fields(project, dict(id=self.values["id"], path_with_namespace=PATH, visibility="private",
                             http_url_to_repo=remote, default_branch="main"), "W02", "private_origin")

    def issues(self):
        for key, title in (("decoy", "Other work item"), ("target", TITLE)):
            row = self.call("W04", key, DEV, "POST", ISSUES, {"title": title}, status=201)
            fields(row, dict(title=title, project_id=self.values["id"], state="opened",
                             author=dict(id=self.actors[DEV])), "W04", key)
            if key == "decoy":
                self.decoy = identity(row, "W04")
            else:
                self.issue = identity(row, "W04")
        check(self.issue["iid"] != self.decoy["iid"] and self.issue["id"] != self.decoy["id"],
              "W04", "distinct_issues")
        self.values.update(issue_iid=self.issue["iid"], branch=f"issue-{self.issue['iid']}")
        self.result["target_iid"] = self.issue["iid"]

    def branch(self, name, expected):
        item = self.call("W03", "branch", OWNER, "GET", BRANCH, branch=name)
        fields(item, dict(name=name, commit=dict(id=expected)), "W03", "branch_head")

    def open(self, base, topic):
        self.base, self.topic = base, topic
        self.branch("main", base)
        self.branch(self.values["branch"], topic)
        ref = self.decoy if self.result["fault"] == "wrong-issue" else self.issue
        self.description = "Related to #"+str(ref["iid"])
        mr = self.call("W05", "open", DEV, "POST", reviews.ROOT, dict(
            title=TITLE, source_branch=self.values["branch"], target_branch="main",
            description=self.description), status=201)
        self.mr = identity(mr, "W05")
        check(self.mr["project_id"] == self.issue["project_id"], "W05", "same_project")
        self.values.update(merge_request_iid=self.mr["iid"], noteable_id=self.mr["iid"])
        self.result["mr_iid"] = self.mr["iid"]
        self.readback()

    def readback(self):
        row = self.call("W04", "issue", OWNER, "GET", ISSUE)
        fields(row, dict(**self.issue, title=TITLE, state="opened", author=dict(id=self.actors[DEV])),
               "W04", "issue_identity")
        detail = self.call("W05", "review", OWNER, "GET", reviews.MR)
        expected = dict(**self.mr, state="merged" if self.merged else "opened", title=TITLE,
                        author=dict(id=self.actors[DEV]), sha=self.topic, description=self.description,
                        source_branch=self.values["branch"], target_branch="main", merge_commit_sha=self.merged,
                        diff_refs=dict(base_sha=self.base, start_sha=self.base, head_sha=self.topic))
        if self.merged:
            expected.update(merge_user=dict(id=self.actors[OWNER]))
        fields(detail, expected, "W05", "review_identity")
        related = self.call("W05", "related_issues", OWNER, "GET", reviews.MR+"/related_issues")
        back = self.call("W04", "related_mrs", OWNER, "GET", ISSUE+"/related_merge_requests")
        decoy = self.call("W04", "unrelated_mrs", OWNER, "GET", ISSUE+"/related_merge_requests",
                          issue_iid=self.decoy["iid"])
        link(self.issue, self.mr, related, back, decoy)

    def discuss(self):
        self.position = dict(position_type="text", base_sha=self.base, start_sha=self.base,
                             head_sha=self.topic, old_path=reviews.GUIDE, new_path=reviews.GUIDE, new_line=2)
        data = self.call("W05", "comment", OWNER, "POST", reviews.THREADS,
                         dict(body=COMMENT, position=self.position), status=201)
        check(isinstance(data.get("id"), str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", data["id"])
              and len(data["notes"]) == 1, "W05", "discussion_identity")
        self.values["discussion_id"] = data["id"]
        reply = self.call("W05", "reply", DEV, "POST", reviews.THREAD+"/notes", {"body": REPLY}, status=201)
        for note, text, actor in ((data["notes"][0], COMMENT, OWNER), (reply, REPLY, DEV)):
            check(reviews.number(note.get("id")), "W05", "note_identity")
            self.notes.append(dict(id=note["id"], author=dict(id=self.actors[actor]),
                                   body=text, type="DiffNote", position=self.position))
        check(self.notes[0]["id"] != self.notes[1]["id"], "W05", "distinct_notes")
        self.thread(False)
        self.call("W05", "resolve", OWNER, "PUT", reviews.THREAD, {"resolved": True})
        self.thread(True)

    def thread(self, resolved=True):
        data = self.call("W05", "discussion", OWNER, "GET", reviews.THREAD)
        fields(data, dict(id=self.values["discussion_id"], resolved=resolved, resolvable=True,
                          notes=[dict(row, resolved=resolved) for row in self.notes]), "W05", "thread_graph")

    def merge(self):
        row = self.call("W05", "merge", OWNER, "PUT", reviews.MR+"/merge",
                        dict(sha=self.topic, should_remove_source_branch=False))
        fields(row, dict(**self.mr, state="merged", merge_user=dict(id=self.actors[OWNER])), "W05", "merged")
        check(reviews.valid_time(row.get("merged_at")) and isinstance(row.get("merge_commit_sha"), str)
              and re.fullmatch("[a-f0-9]{40}", row["merge_commit_sha"]), "W05", "merge_commit")
        self.merged = row["merge_commit_sha"]

    def deny(self, revoke=False):
        if revoke:
            self.call("W02", "remove", OWNER, "DELETE", MEMBER, status=204)
        self.call("W02", "removed", OWNER, "GET", MEMBER, status=404)
        self.call("W02", "denied_project", DEV, "GET", BASE, status=404)
        self.call("W04", "denied_issue", DEV, "GET", ISSUE, status=404)
        self.call("W05", "denied_review", DEV, "GET", reviews.MR, status=404)


def timeline():
    """Each step belongs to exactly one package. Replays produce no component votes."""
    read = ("issue", "review", "related_issues", "related_mrs", "unrelated_mrs")
    graph = ("private_project", *read, "discussion", "branch", "branch")
    denied = ("removed", "denied_project", "denied_issue", "denied_review")
    return {
        "initial": ("self", "self", "project", "grant", "membership", "private_project",
                    "private_project", "decoy", "target", "branch", "branch", "open", *read,
                    "comment", "reply", "discussion", "resolve", "discussion", "merge", *graph),
        "restart": ("private_project", *graph, "remove", *denied, *graph),
        "revoked": (*denied, *graph),
    }


def validate(result):
    expected = [f"{stage}.{name}" for stage, names in timeline().items() for name in names]
    selectors = [f"{name}.{index}" for index, name in enumerate(expected, 1)]
    check([row["selector"] for row in result["steps"]] == selectors, "R00", "incomplete_http")
    for row in result["steps"]:
        name = row["selector"].split(".")[1]
        created = {"project", "grant", "target", "decoy", "open", "comment", "reply"}
        status = 201 if name in created else 204 if name == "remove" else 200
        if name.startswith("denied_") or name == "removed":
            status = 404
        check(row["status"] == status, "R00", "unexpected_status")
    check(result["fault"] == "none", "R00", "accepted_broken_link")
    if "ci" in result:
        check(result["no_ci"] == [] and result["ci"]["checked"] == list(timeline()), "W07", "missing_job_check")
    else:
        check(result["no_ci"] == list(timeline()), "W07", "missing_ci_check")
    checkpoints = [("initial", "merged"), ("restart", "reloaded"),
                   ("restart", "after_restart"), ("revoked", "after_revoked")]
    if "artifact_lifecycle" in result:
        check("ci" in result and "publication" in result, "R00", "missing_publication_job")
        checkpoints.append(("retained", "retained"))
    check(result["verified"] == [event for _, event in checkpoints], "R00", "incomplete_readback")
    git = result["git"]
    failures = [row for row in git if row["expected_denial"]]
    check([row["selector"] for row in failures] == ["restart.push_after_removal", "revoked.push_after_removal"]
          and all(row.get("removed_member") in (403, 404) and row.get("owner_status") == 200 and
                  row["exit"] > 0 for row in failures), "W03", "missing_denial")
    expected = ["initial.initial_push", "initial.clone"]
    if result["with_lfs"]:
        expected.append("initial.upload")
    expected.append("initial.push")
    for stage, event in checkpoints:
        if event.startswith("after_"):
            expected.append(stage+".push_after_removal")
        expected.extend(stage+"."+event+"_"+operation for operation in ("refs", "clone"))
        if result["with_lfs"]:
            expected.append(stage+"."+event+"_lfs_pull")
    check([row["selector"] for row in git] == expected
          and all(row["exit"] == 0 for row in git if not row["expected_denial"]), "R00", "incomplete_git")


def finish(result):
    validate(result)
    result["stage"] = "finished"
    result["outcome"] = "local_match"
