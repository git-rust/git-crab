"""Cross-check a private R00 contribution with two CE documents and a synthetic join."""

import contributor as c
import graphql_inventory as inv
import ledger
import reviews

LABELS = ("merged", "reloaded", "after_restart", "after_revoked")
DOCS = ("currentUser", "mergeRequestId", "R00Project")
FRAGMENT = "app/assets/javascripts/graphql_shared/fragments/user.fragment.graphql"
JOIN = """query R00Project($path: ID!, $issue: String!, $mr: String!) {
 currentUser { id username }
 project(fullPath: $path) {
  id fullPath
  issue(iid: $issue) { id iid title state author { id username } }
  mergeRequest(iid: $mr) {
   id iid title state sourceBranch targetBranch author { id username } project { id fullPath }
  }
 }
}"""


def validate_document(name, query):
    # Closed, directive-free documents only. Never accept an arbitrary query path.
    ledger.require(
        query.startswith("query " + name) and "@" not in query and "#import" not in query,
        "unexpected client or unresolved selection",
    )


def documents(scope, repo):
    lock, roots, plan = inv.read_plan(scope, repo)
    sources = {name: plan["operations"][name] for name in DOCS[:2]}
    files = plan["files"]
    queries = {name: files[row["source"]] for name, row in sources.items()}
    text = queries["currentUser"]
    ledger.require(
        text.startswith('#import "../fragments/user.fragment.graphql"\n')
        and text.count("...User") == 1
        and all(row["document_mentions_client"] is False for row in sources.values()),
        "changed CE operation",
    )
    queries["currentUser"] = (
        text[text.index("query currentUser") :].strip() + "\n\n" + files[FRAGMENT]
    )
    queries["R00Project"] = JOIN
    for name, value in queries.items():
        validate_document(name, value)
    return queries, dict(
        operations=sources,
        roots={key: roots[key] for key in ("Query.currentUser", "Query.project")},
        supplemental=["R00Project"],
        ce_version=lock["ce_version"],
        plan_sha256=lock["plan_sha256"],
        scope_approved=lock["approved"],
        scope_gitcrab_sha=lock["gitcrab_sha"],
        user_fragment=dict(source=FRAGMENT, sha256=ledger.digest(files[FRAGMENT].encode())),
        query_sha256={k: ledger.digest(v.encode()) for k, v in queries.items()},
    )


def variables(name, j, step, actor, fault):
    if name == "currentUser":
        return {}
    if name == "mergeRequestId":
        return dict(projectPath=c.PATH, iid=str(j.mr["iid"]))
    ledger.require(name == "R00Project", "unknown R00 operation")
    target = j.decoy if (fault, step, actor) == ("wrong-issue", "reloaded", c.DEV) else j.issue
    return dict(path=c.PATH, issue=str(target["iid"]), mr=str(j.mr["iid"]))


def selectors():
    return [
        f"{step}.{actor}.{name}" for step in LABELS for actor in (c.OWNER, c.DEV) for name in DOCS
    ]


def complete(sequence):
    ledger.require(sequence == selectors(), "incomplete GraphQL timeline")


def gid(kind, value):
    ledger.require(reviews.number(value), "missing REST identity")
    return f"gid://gitlab/{kind}/{value}"


def user(j, role):
    return dict(id=gid("User", j.actors[role]), username=c.NAMES[role])


def review_stats(j, project):
    if not isinstance(project, dict) or project.keys() != {"id", "mergeRequest"}:
        return ["W02.project"]
    mr = project["mergeRequest"]
    if not isinstance(mr, dict) or not reviews.valid_time(mr.get("preparedAt")):
        return ["W05.preparedAt"]
    # Guide plus the LFS pointer and tracking rule, and the optional CI configuration.
    file_count = (3 if j.result["with_lfs"] else 1) + int("ci" in j.result)
    expected = dict(
        id=gid("MergeRequest", j.mr["id"]),
        preparedAt=mr["preparedAt"],
        commitCount=1,
        diffStatsSummary=dict(fileCount=file_count),
    )
    errors = []
    if project["id"] != gid("Project", j.values["id"]):
        errors.append("W02.project")
    if ledger.encode(mr) != ledger.encode(expected):
        errors.append("W05.stats")
    return errors


def graph(j, project):
    if not isinstance(project, dict) or project.keys() != {
        "id",
        "fullPath",
        "issue",
        "mergeRequest",
    }:
        return ["W02.project"]
    parent = dict(id=gid("Project", j.values["id"]), fullPath=c.PATH)
    errors = []
    if {k: project[k] for k in parent} != parent:
        errors.append("W02.project")
    for kind, key, rest, domain in (
        ("Issue", "issue", j.issue, "W04"),
        ("MergeRequest", "mergeRequest", j.mr, "W05"),
    ):
        value = project[key]
        if not isinstance(value, dict):
            errors.append(domain + "." + key)
            continue
        row = value.copy()
        if row.pop("author", None) != user(j, c.DEV):
            errors.append(domain + ".author")
        expected = dict(
            id=gid(kind, rest["id"]), iid=str(rest["iid"]), title=c.TITLE, state="opened"
        )
        if kind == "MergeRequest":
            if row.pop("project", None) != parent:
                errors.append("W05.project")
            expected.update(state="merged", sourceBranch=j.values["branch"], targetBranch="main")
        if row != expected or rest["project_id"] != j.values["id"]:
            errors.append(domain + "." + key)
    return errors


def compare(j, step, actor, name, status, media, body):
    if status != 200:
        return ["T03.status"]
    if media != "application/json":
        return ["T03.media"]
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        return ["T03.data"]
    if body.get("errors", []) != []:
        return ["T03.errors"]
    data = body["data"]
    expected = (
        {"currentUser"}
        if name == "currentUser"
        else {"project"}
        if name == "mergeRequestId"
        else {"currentUser", "project"}
    )
    if data.keys() != expected:
        return ["T03.selection"]
    errors = []
    if "currentUser" in data:
        value = data["currentUser"]
        if name == "currentUser":
            if (
                not isinstance(value, dict)
                or value.keys() != inv.USER_FIELDS
                or any(v is not None and not isinstance(v, str) for v in value.values())
            ):
                return ["W01.fragment"]
            value = {k: value[k] for k in ("id", "username")}
        if value != user(j, actor):
            errors.append("W01.viewer")
    if "project" in data:
        project = data["project"]
        if actor == c.DEV and step.startswith("after_"):
            if project is not None:
                errors.append("W02.revoked")
        elif name == "mergeRequestId":
            errors.extend(review_stats(j, project))
        else:
            errors.extend(graph(j, project))
    return sorted(errors)
