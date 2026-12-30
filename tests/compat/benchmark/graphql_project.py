"""Private T03 project fixture with an independently verified change of Git HEAD."""
import os

import admin_local
import fixtures_local
import graphql_reads as reads
import ledger

PATH = "tester/sample"
ACTORS = dict(owner="tester", reporter="reviewer", developer="contributor", outsider="outside")
GRANTS = dict(reporter=20, developer=30)
OPERATIONS = {
    "CanCreateProjectSnippet": "fullPath", "ProjectAutoRemediationProfileCE": "fullPath",
    "getAuthLogCount": "fullPath", "getCIJobTokenScope": "fullPath", "getCiCatalogSettings": "fullPath",
    "getCiJobTokenPermissions": "fullPath", "getGroupRunnersEnabled": "fullPath",
    "getKeepLatestArtifactProjectSetting": "fullPath", "getMRCodequalityAndSecurityReports": "fullPath",
    "getPermissions": "projectPath", "getPipelineCountByStatus": "projectPath", "getProjectInfo": "projectPath",
    "getProjectMergeRequestsEnabled": "projectFullPath", "getProjectRootRef": "projectFullPath",
    "getWritableForks": "projectPath", "inboundGetCIJobTokenScope": "fullPath",
}
ADDITIONAL = {"ProjectAutoRemediationProfileCE": "reporter", "getMRCodequalityAndSecurityReports": "developer",
              "getProjectInfo": "reporter", "getProjectRootRef": "reporter"}


def roles(name):
    return ["owner", "outsider", "anonymous"] + ([ADDITIONAL[name]] if name in ADDITIONAL else [])


def schedule():
    for phase in ("fresh", "edited", "restart", "missing"):
        for name in OPERATIONS:
            for role in (["owner"] if phase == "missing" else roles(name)):
                yield phase, name, role


def steps(name, role):
    items = [dict(id="fresh", kind="read")]
    if (name, role) == ("getProjectRootRef", "owner"):
        items.extend([dict(id="branch", kind="write"), dict(id="edit", kind="write")])
    items.extend([dict(id="edited", kind="readback"), dict(id="restart", kind="readback")])
    if role == "owner":
        items.append(dict(id="missing", kind="read"))
    return items


def documents(report):
    docs = {}
    for name, var in OPERATIONS.items():
        row = report["operations"][name]
        query = row["projected"]
        prefix = f"query {name}(${var}: ID!) {{\n  project(fullPath: ${var}) {{"
        ledger.require(row["kind"] == "query" and row["selection"] == "server"
                       and row["variables"] == [dict(name=var, type="ID!", default=None)]
                       and row["source_validation"] == "valid" and row["roots"] == ["Query.project"]
                       and query.startswith(prefix) and "@client" not in query
                       and ledger.digest(query.encode()) == row["projected_sha256"], "wrong project document")
        docs[name] = dict(name=name, query=query, variable=var)
    return docs


def payload(doc, phase):
    path = "tester/absent" if phase == "missing" else PATH
    return ledger.encode(dict(operationName=doc["name"], query=doc["query"], variables={doc["variable"]: path}))


def record(doc, role, phase, observation):
    return dict(operation_id=doc["name"], role=role, phase=phase, request_sha256=ledger.digest(payload(doc, phase)),
                observation=observation)


def response(name, role, phase, pid):
    if role in ("anonymous", "outsider") or phase == "missing":
        return None
    repo = dict(rootRef="main" if phase == "fresh" else "next")
    rights = dict(pushCode=role == "owner", forkProject=True, createMergeRequestIn=True)
    settings = {
        "getCIJobTokenScope": dict(jobTokenScopeEnabled=False),
        "getGroupRunnersEnabled": dict(groupRunnersEnabled=True),
        "getKeepLatestArtifactProjectSetting": dict(keepLatestArtifact=True),
        "getCiJobTokenPermissions": dict(pushRepositoryForJobTokenAllowed=False, crossProjectPushForJobTokenAllowed=False),
        "inboundGetCIJobTokenScope": dict(inboundJobTokenScopeEnabled=True),
    }
    fields = {
        "ProjectAutoRemediationProfileCE": {}, "getMRCodequalityAndSecurityReports": {},
        "CanCreateProjectSnippet": dict(__typename="Project", userPermissions=dict(
            __typename="ProjectPermissions", createSnippet=True)),
        "getProjectRootRef": dict(repository=repo),
        "getProjectMergeRequestsEnabled": dict(mergeRequestsEnabled=True),
        "getProjectInfo": dict(repository=repo, userPermissions=dict(rights, downloadCode=True)),
        "getPermissions": dict(__typename="Project", userPermissions=dict(rights, __typename="ProjectPermissions")),
        "getWritableForks": dict(visibleForks=dict(nodes=[])),
        "getCiCatalogSettings": dict(isCatalogResource=False, isPublished=None,
                                     description="original" if phase == "fresh" else "changed"),
        "getAuthLogCount": dict(ciJobTokenAuthLogs=dict(count=0)),
        "getPipelineCountByStatus": dict(totalPipelines=dict(count=0), successfulPipelines=dict(count=0),
                                         failedPipelines=dict(count=0)),
    }
    if name in settings:
        fields[name] = dict(ciCdSettings=settings[name])
        if name in ("getCiJobTokenPermissions", "inboundGetCIJobTokenScope"):
            fields[name]["name"] = "sample"
    return dict(id=f"gid://gitlab/Project/{pid}", **fields[name])


def actors(origin, tokens):
    ids = {}
    for role, name in ACTORS.items():
        user = reads.lab.api(origin, tokens[role], "/user")
        ledger.require(user["username"] == name and user.get("is_admin", False) is False
                       and type(user["id"]) is int and user["id"] > 0 and user["id"] not in ids.values(),
                       "unexpected project actor")
        ids[role] = user["id"]
    return ids


def create(origin, owner, ids):
    info = reads.lab.api(origin, owner, "/projects", dict(name="sample", path="sample", visibility="private",
                         default_branch="main", description="original", auto_devops_enabled=False,
                         initialize_with_readme=True))
    pid = info["id"]
    ledger.require(type(pid) is int and pid > 0 and info["path_with_namespace"] == PATH, "wrong project")
    for role, access in GRANTS.items():
        reads.lab.api(origin, owner, f"/projects/{pid}/members", dict(user_id=ids[role], access_level=access))
    return pid


def edit(origin, owner, pid):
    reads.lab.api(origin, owner, f"/projects/{pid}/repository/branches", dict(branch="next", ref="main"))
    code, _, _ = reads.client.resource_exchange(origin, owner, "PUT", f"/api/v4/projects/{pid}",
                                                dict(default_branch="next", description="changed"))
    ledger.require(code == 200, "project edit failed")


def check_refs(raw, oid, branch):
    ledger.hexadecimal(oid, 40)
    expected = [f"ref: refs/heads/{branch}\tHEAD", f"{oid}\tHEAD", f"{oid}\trefs/heads/main"]
    if branch == "next":
        expected.append(f"{oid}\trefs/heads/next")
    ledger.require(raw.splitlines() == expected, "unexpected repository refs")


def check(root, origin, owner, ids, pid, fresh):
    api = reads.lab.api
    branch = "main" if fresh else "next"
    path = f"/projects/{pid}"
    project = api(origin, owner, path)
    ledger.require(project["id"] == pid and project["path_with_namespace"] == PATH
                   and project["visibility"] == "private" and project["default_branch"] == branch
                   and project["description"] == ("original" if fresh else "changed")
                   and project["merge_requests_enabled"] is True, "wrong project state")
    for role, access in GRANTS.items():
        member = api(origin, owner, f"{path}/members/all/{ids[role]}")
        ledger.require(member["id"] == ids[role] and member["access_level"] == access, "wrong access")
    code, _, _ = reads.client.resource_exchange(origin, owner, "GET",
                                               f"/api/v4{path}/members/all/{ids['outsider']}", None)
    ledger.require(code == 404, "unexpected outsider grant")
    oid = api(origin, owner, f"{path}/repository/branches/main")["commit"]["id"]
    git = reads.lab.git_ops
    env = git._environment(root) | git._auth(ACTORS["owner"], owner)
    result = git._git(root, env, "ls-remote", "--symref", origin.base+"/"+PATH+".git", "HEAD", "refs/heads/*")
    ledger.require(result.returncode == 0, "cannot read project HEAD")
    check_refs(result.stdout.decode("ascii"), oid, branch)
    return oid


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    expected = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == expected, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid local actors")
        owner = tokens["owner"]
        rows = []
        for phases in (("fresh", "edited"), ("restart", "missing")):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == expected, "wrong server")
                reads.collect(origin, owner, {}, report)
                if phases[0] == "fresh":
                    first, ids = child.pid, actors(origin, tokens)
                    pid = create(origin, owner, ids)
                else:
                    ledger.require(child.pid != first and actors(origin, tokens) == ids, "changed identities")
                for phase in phases:
                    if phase == "edited":
                        edit(origin, owner, pid)
                    if phase == "missing":
                        status, _, _ = reads.client.resource_exchange(origin, owner, "GET",
                                                                     "/api/v4/projects/tester%2Fabsent", None)
                        ledger.require(status == 404, "missing project exists")
                    current = check(root, origin, owner, ids, pid, phase == "fresh")
                    if phase == "fresh":
                        original = current
                    else:
                        ledger.require(current == original, "changed commit")
                    for moment, name, role in schedule():
                        if moment == phase:
                            doc = docs[name]
                            reply = reads.post(origin, tokens[role] if role != "anonymous" else "", payload(doc, phase))
                            rows.append(record(doc, role, phase, reads.observe("project", *reply, ids["owner"])))
            ledger.require(child.poll() is not None, "child still running")
    return pid, rows
