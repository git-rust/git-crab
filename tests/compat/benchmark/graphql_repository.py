"""Replay CE repository queries against a two-commit private Git history."""
import base64
import os
from pathlib import Path

import admin_local
import fixtures_local
import graphql_project as project
import graphql_reads as reads
import graphql_review as review
import graphql_search as search
import ledger
import ui_bindings

FIXTURE = "t03-repository-v1"
PHASES = ("fresh", "edited", "restart", "snapshot", "revoked", "final")
FILE = "notes.txt"
TEXT = ("Delta\nBlue\n", "Delta\nCafé\n")
TITLES = ("First draft", "Revise notes")
COMMITS = ("eafda3467df1ab934a94f483baa5ec92620f8281", "0bfac3857ffeb9f685002aaa7663a8b9ed74aef4")
BLOBS = ("ed62183b0a869fde6016975c5796da66f25f6f8a", "d3076a2d45bc407800d6eed7ecfaebc6c3287863")
TAGS = ("baseline", "release")
DATE = "2024-01-01T00:00:00+00:00"
PREFIX = "/"+project.PATH+"/-/"
REFERENCES = ("CommitReferences", "CommitContainingBranches", "CommitContainingTags")
BLOB_VIEWS = ("getBlobControls", "getBlobEdit", "getBlobInfo", "getRepositoryFile")
PINS = {
    "CommitReferences": "8cd9b5f930ed81a30742dc7b8935d0983ae35775133bc3653d7f6b295be652d9",
    "CommitContainingBranches": "d47260f3ae752e64131ba8b533e29d25851bc4238e873fa907b035a71e69df9d",
    "CommitContainingTags": "92c7e3bd9b0144abf460aa2ba4982948b8b1545bc9117558d513e013c04ce2aa",
    "getBlobControls": "ca1e9058f30061f06c2f37ae1301b1b57b9e9cc17402a3f7fd014437f141ebf8",
    "getBlobEdit": "3ccd346f7a5b9dddacc1b8edf921fa4d71e0d5eca74c4f716d2a251f15112319",
    "getBlobInfo": "cc043288ab3ede834b1f3d64b3872bcafed07c1f60a3a414537be6db55ed58ed",
    "getRepositoryFile": "f998404977f0f3e59945ec3f9784151c832017326d28843444a952ce0324fd8f",
    "getPermalinkPath": "d7fb8693911dba4d44561efab8a1352e205f57aa458263ce414c1d52f50b7b63",
    "getPaginatedTree": "37d2b1a7116f293b9dd75f31becedcc52b16b0475d0d33e7972d1b036b2a5997",
    "pathLastCommit": "b83021d1918d15707a20f03d4661e13d58cb322ff0d651cb4e5474de84813fce",
    "getCommitDetails": "94cdbd0248ca0d506f30858e76dc3812a6a21345ed09bbbb0188fc4c40be07f8",
    "getBranches": "9035b174d007ad2f35d096706a0f52a8d54e483832de6cb50c5df6f722b8bd02",
    "getCommitListBranchNames": "52cb7a0042a17ea2d422ca603d75e09ac5d394f1acb7cc2bd2eacae85c4831cc",
    "getBlameData": "ba0be41884fe7ea6e4a55df30019e978075681cc77530f7bda7656e2b4753eda",
    "getCommitList": "03d12ddfeedba1aff48c0a155fcc4ab7f5236ace28f81000c4033eaa4dedd6a6",
}


def documents(report):
    docs = {}
    for name, pin in PINS.items():
        row = report["operations"][name]
        query = row["projected"]
        ledger.require(row["domain"] == "W03" and row["kind"] == "query" and row["selection"] == "server"
                       and row["source_validation"] == "valid" and row["roots"] == ["Query.project"]
                       and ledger.digest(query.encode()) == row["projected_sha256"] == pin, "changed repository query")
        docs[name] = dict(name=name, query=query)
    return docs


def reference(phase):
    return "snapshot" if phase == "snapshot" else "main"


def payload(doc, phase):
    name = doc["name"]
    ledger.require(name in PINS and phase in PHASES, "unexpected repository selection")
    ref = reference(phase)
    args = dict(projectPath=project.PATH, ref=ref)
    if name in REFERENCES:
        args = dict(fullPath=project.PATH, commitSha=COMMITS[int(phase == "snapshot")])
    elif name == "getBranches":
        args = dict(projectPath=project.PATH, searchPattern=ref)
    elif name == "getCommitListBranchNames":
        args["ref"] = "absent" if phase == "snapshot" else "snapshot"
    elif name == "getPermalinkPath":
        args = dict(fullPath=project.PATH, path="", ref=ref)
    elif name == "getPaginatedTree":
        args.update(path="")
    elif name == "getBlameData":
        args = dict(fullPath=project.PATH, filePath=FILE, ref=ref, fromLine=1, toLine=2)
    elif name == "getRepositoryFile":
        args.update(filePaths=[FILE], refType="HEADS")
    elif name == "getBlobInfo":
        args.update(filePath=[FILE], shouldFetchRawText=phase != "snapshot")
    elif name in ("getBlobEdit", "getBlobControls"):
        args.update(filePath=FILE)
        if name == "getBlobEdit":
            args.update(refType="HEADS")
    elif name == "getCommitList":
        args.update(first=3)
    elif name == "pathLastCommit":
        args.update(path=FILE)
    return ledger.encode(dict(operationName=name, query=doc["query"], variables=args))


def schedule():
    return [(phase, name, role) for phase in PHASES for name in PINS for role in project.ACTORS]


def visible(phase, role):
    return role != "outsider" and not (role == "reporter" and phase in ("revoked", "final"))


def references(name, phase):
    changed = phase not in ("fresh", "snapshot")
    branches = dict(names=["main"] if changed else [])
    tags = dict(names=["release"] if changed else [])
    if name == "CommitContainingBranches":
        return dict(containingBranches=branches)
    if name == "CommitContainingTags":
        return dict(containingTags=tags)
    tipped = ["main"] if phase == "snapshot" else (["snapshot"] if changed else ["main", "snapshot"])
    return dict(containingBranches=branches, containingTags=tags, tippingBranches=dict(names=tipped),
                tippingTags=dict(names=[TAGS[int(phase == "snapshot")]]))


def commit(index):
    oid = COMMITS[index]
    title = TITLES[index]
    return dict(id="gid://gitlab/Commit/"+oid, sha=oid, title=title, titleHtml=title,
                authorName="Swap owner", authoredDate=DATE, authorGravatar=None, author=None,
                webPath=PREFIX+"commit/"+oid)


def history_entry(index):
    item = commit(index)
    return dict(item, shortId=item["sha"][:8], description=None, hasAgentSession=False,
                webUrl=item["webPath"], tags=[TAGS[index]], committedDate=DATE, signature=None, latestPipeline=None)


def last_commit(index):
    item = commit(index)
    return dict(item, __typename="Commit", descriptionHtml="", message=item["title"]+"\n",
                committerName=item["authorName"], authorEmail="swapowner@example.invalid",
                committerEmail="swapowner@example.invalid", committedDate=DATE, signature=None,
                pipelines=dict(__typename="PipelineConnection", edges=[]))


def blame(index):
    groups = []
    for i in range(index+1):
        item = commit(i)
        item.update(message=item["title"]+"\n", shortId=item["sha"][:8], hasAgentSession=False)
        previous = PREFIX+"blob/"+COMMITS[0]+"/"+FILE+"?blame=1" if i else None
        groups.append(dict(lineno=i+1, span=1 if index else 2, commit=item,
                           commitData=dict(ageMapClass="blame-commit-age-9", previousBlamePath=previous)))
    return dict(firstLine="1", groups=groups)


def blob(name, role, index, ref):
    oid = "gid://gitlab/Blob/"+BLOBS[index]
    size = str(len(TEXT[index].encode()))
    path = ref+"/"+FILE
    edit = PREFIX+"edit/"+path
    modify = role in ("owner", "developer")
    if name == "getRepositoryFile":
        return dict(id=oid, path=FILE, size=size, rawSize=size, rawTextBlob=TEXT[index],
                    storedExternally=None, externalStorage=None)
    if name == "getBlobEdit":
        return dict(id=oid, canModifyBlob=modify, editBlobPath=edit+"?ref_type=heads")
    if name == "getBlameData":
        return dict(id=oid, blame=blame(index))
    simple = dict(fileType="text", tooLarge=False, type="simple", renderError=None)
    result = dict(__typename="RepositoryBlob", id=oid, name=FILE, path=FILE, webPath=PREFIX+"blob/"+path,
                  rawPath=PREFIX+"raw/"+path, editBlobPath=edit, archived=False, simpleViewer=simple, richViewer=None,
                  canCurrentUserPushToBranch=role == "owner" or (role == "developer" and ref == "snapshot"),
                  canModifyBlob=modify, canModifyBlobWithWebIde=modify, storedExternally=None, externalStorage=None,
                  environmentFormattedExternalUrl=None, environmentExternalUrlForRouteMap=None, replacePath=None,
                  forkAndViewPath=None, ideEditPath=None, pipelineEditorPath=None, gitpodBlobUrl=None)
    if name == "getBlobControls":
        simple.update(__typename="BlobViewer")
        result["permalinkPath"] = PREFIX+"blob/"+COMMITS[index]+"/"+FILE
    else:
        result.update(size=size, rawSize=size, fileType=None, language=None, blamePath=PREFIX+"blame/"+path,
                      forkAndEditPath=None, ideForkAndEditPath=None, codeNavigationPath=None,
                      projectBlobPathRoot=PREFIX+"blob/"+ref, externalStorageUrl=None)
    if name == "getBlobControls" or ref != "snapshot":
        result["rawTextBlob"] = TEXT[index]
    return result


def tree(index, ref):
    oid = BLOBS[index]
    node = dict(__typename="Blob", id="gid://gitlab/Gitlab::Graphql::Representation::TreeEntry/"+oid, sha=oid,
                name=FILE, flatPath=FILE, type="blob", path=FILE, mode="100644", lfsOid=None,
                webPath=PREFIX+"blob/"+ref+"/"+FILE)
    root = dict(__typename="Tree", trees=dict(__typename="TreeEntryConnection", nodes=[]),
                submodules=dict(__typename="SubmoduleConnection", nodes=[]),
                blobs=dict(__typename="BlobConnection", nodes=[node]))
    page = dict(__typename="PageInfo", startCursor=None, endCursor="", hasNextPage=False)
    return dict(__typename="TreeConnection", pageInfo=page, nodes=[root])


def expected(pid, phase, name, role):
    if not visible(phase, role):
        return None
    result = dict(id=f"gid://gitlab/Project/{pid}")
    if name in REFERENCES:
        return dict(result, commitReferences=references(name, phase))
    ref = reference(phase)
    index = int(phase not in ("fresh", "snapshot"))
    repo = result["repository"] = {}
    if name in ("getBlobControls", "getBlobInfo", "getPaginatedTree", "pathLastCommit"):
        result["__typename"] = "Project"
        repo["__typename"] = "Repository"
    if name in BLOB_VIEWS or name == "getBlameData":
        repo["blobs"] = dict(nodes=[blob(name, role, index, ref)])
        if name in ("getBlobInfo", "getBlobControls"):
            repo["empty"] = False
            repo["blobs"]["__typename"] = "RepositoryBlobConnection"
        if name == "getBlobControls":
            result["userPermissions"] = dict(__typename="ProjectPermissions", pushCode=role != "reporter",
                                             downloadCode=True, createMergeRequestIn=True, forkProject=True)
    elif name == "getBranches":
        repo["branchNames"] = [ref]
    elif name == "getCommitListBranchNames":
        repo["branchNames"] = [] if phase == "snapshot" else ["snapshot"]
    elif name == "getCommitDetails":
        repo["commit"] = dict(id="gid://gitlab/Commit/"+COMMITS[index], descriptionHtml="")
    elif name == "pathLastCommit":
        repo["lastCommit"] = last_commit(index)
    elif name == "getCommitList":
        page = dict(hasNextPage=False, hasPreviousPage=False, startCursor=None, endCursor=None)
        repo["commits"] = dict(pageInfo=page, nodes=[history_entry(i) for i in range(index, -1, -1)])
    elif name == "getPaginatedTree":
        repo["paginatedTree"] = tree(index, ref)
    elif name == "getPermalinkPath":
        root = dict(__typename="Tree", permalinkPath=PREFIX+"tree/"+COMMITS[index]+"/")
        repo["paginatedTree"] = dict(nodes=[root])
    else:
        raise ValueError("unhandled repository query")
    return result


def observe(name, base, status, media, body):
    if name == "getCommitList" and isinstance(body, dict):
        data = body.get("data")
        value = data.get("project") if isinstance(data, dict) else None
        repo = value.get("repository") if isinstance(value, dict) else None
        commits = repo.get("commits") if isinstance(repo, dict) else None
        nodes = commits.get("nodes") if isinstance(commits, dict) else None
        if isinstance(nodes, list) and all(isinstance(item, dict) and "webUrl" in item for item in nodes):
            history = dict(commits, nodes=[search.relative(item, base) for item in nodes])
            value = dict(value, repository=dict(repo, commits=history))
            body = dict(body, data=dict(data, project=value))
    return reads.observe("project", status, media, body, None)


def record(doc, phase, role, seen):
    return dict(name=doc["name"], phase=phase, role=role, request_sha256=ledger.digest(payload(doc, phase)),
                observation=seen)


def transport(root, origin, owner, *args):
    reads.client.endpoint(origin)
    git = reads.lab.git_ops
    env = git._environment(root) | git._auth(project.ACTORS["owner"], owner)
    result = git._git(root, env, *args)
    ledger.require(result.returncode == 0, "private Git request failed")
    return result.stdout


def publish(root, origin, owner, index):
    git = reads.lab.git_ops
    repo = root/"source"
    env = git._environment(root)
    if not index:
        repo.mkdir()
        git._local(repo, env, "init", "--template=", "-b", "main")
    (repo/FILE).write_bytes(TEXT[index].encode())
    git._local(repo, env, "add", FILE)
    git._local(repo, env, "commit", "-m", TITLES[index])
    oid = git._local(repo, env, "rev-parse", "HEAD").decode().strip()
    ledger.require(oid == COMMITS[index], "unexpected fixture commit")
    git._local(repo, env, "tag", TAGS[index])
    refs = ["main", TAGS[index]]
    if not index:
        git._local(repo, env, "branch", "snapshot")
        refs.append("snapshot")
    transport(repo, origin, owner, "push", "--atomic", origin.base+"/"+project.PATH+".git", *refs)


def check_git(root, origin, owner, phase):
    git = reads.lab.git_ops
    head = int(phase != "fresh")
    remote = origin.base+"/"+project.PATH+".git"
    refs = transport(root, origin, owner, "ls-remote", "--symref", remote).decode("ascii").splitlines()
    expected_refs = ["ref: refs/heads/main\tHEAD", COMMITS[head]+"\tHEAD", COMMITS[head]+"\trefs/heads/main",
                     COMMITS[0]+"\trefs/heads/snapshot", COMMITS[0]+"\trefs/tags/baseline"]
    if head:
        expected_refs.append(COMMITS[1]+"\trefs/tags/release")
    ledger.require(refs == expected_refs, "different remote refs")
    repo = root/("read-"+phase)
    repo.mkdir()
    env = git._environment(repo)
    git._local(repo, env, "init", "--template=", "-b", "check")
    transport(repo, origin, owner, "fetch", "--no-tags", remote, "main")
    history = git._local(repo, env, "rev-list", "FETCH_HEAD").decode().splitlines()
    ledger.require(history == list(reversed(COMMITS[:head+1])), "unexpected commit history")
    for i in range(head+1):
        tree = git._local(repo, env, "ls-tree", COMMITS[i])
        content = git._local(repo, env, "show", COMMITS[i]+":"+FILE)
        ledger.require(tree == f"100644 blob {BLOBS[i]}\t{FILE}\n".encode() and content == TEXT[i].encode(),
                       "changed file in Git")


def setup(origin, owner, users):
    info = reads.lab.api(origin, owner, "/projects", dict(name="sample", path="sample", visibility="private",
                         default_branch="main", auto_devops_enabled=False, builds_access_level="disabled",
                         initialize_with_readme=False))
    pid = info["id"]
    ledger.require(type(pid) is int and pid > 0 and info["path_with_namespace"] == project.PATH, "wrong project")
    for role, level in project.GRANTS.items():
        reads.lab.api(origin, owner, f"/projects/{pid}/members", dict(user_id=users[role], access_level=level))
    return pid


def check_file(raw, ref, index):
    item = ledger.decode(raw)
    content = TEXT[index].encode()
    wanted = dict(blob_id=BLOBS[index], commit_id=COMMITS[index], last_commit_id=COMMITS[index], ref=ref,
                  file_path=FILE, file_name=FILE, encoding="base64", execute_filemode=False,
                  size=len(content), content_sha256=ledger.digest(content))
    ledger.require(ledger.encode({key: item[key] for key in wanted}) == ledger.encode(wanted)
                   and base64.b64decode(item["content"], validate=True) == content, "wrong repository file")


def check_rest(origin, tokens, pid, users, phase):
    path = f"/projects/{pid}"
    owner = tokens["owner"]
    info = reads.lab.api(origin, owner, path)
    ledger.require(info["id"] == pid and info["visibility"] == "private" and info["default_branch"] == "main"
                   and info["path_with_namespace"] == project.PATH, "changed repository")
    members = reads.lab.api(origin, owner, path+"/members/all")
    levels = {m["id"]: m["access_level"] for m in members}
    ledger.require(users["outsider"] not in levels and all(levels.get(users[role]) == (
        access if visible(phase, role) else None) for role, access in project.GRANTS.items()), "changed membership")
    head = int(phase != "fresh")
    item = reads.lab.api(origin, owner, path+"/repository/commits/main")
    ledger.require(item["id"] == COMMITS[head] and item["title"] == TITLES[head]
                   and item["parent_ids"] == list(COMMITS[:head]), "different commit or ancestry")
    for role, token in tokens.items():
        for ref, index in (("main", head), ("snapshot", 0)):
            route = f"/api/v4{path}/repository/files/{FILE}?ref={ref}"
            status, _, raw = reads.client.resource_exchange(origin, token, "GET", route, None)
            if visible(phase, role):
                ledger.require(status == 200, "missing private file")
                check_file(raw, ref, index)
            else:
                ledger.require(status == 404, "unexpected file visibility")


def capture(binary, report, docs):
    ledger.require(not any(os.environ.get(k) for k in ("BASE_URL", "FORGE_REPOS", "DATABASE_URL")),
                   "use an isolated process")
    binary = binary.resolve(strict=True)
    digest = report["local"]["binary_sha256"]
    ledger.require(reads.projects.binary_digest(binary) == digest, "wrong binary")
    with fixtures_local.cluster() as (root, env):
        tokens = {role: admin_local.create(env, binary, name) for role, name in project.ACTORS.items()}
        ledger.require(len(set(tokens.values())) == len(tokens) and all(t and t.isprintable() for t in tokens.values()),
                       "invalid repository actors")
        owner, rows, pids = tokens["owner"], [], set()
        for phases in (("fresh", "edited"), ("restart", "snapshot", "revoked"), ("final",)):
            with reads.lab.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = reads.lab.Local(base, child)
                ledger.require(reads.projects.binary_digest(f"/proc/{child.pid}/exe") == digest and child.pid not in pids,
                               "wrong server or missing restart")
                reads.collect(origin, owner, {}, report)
                if not pids:
                    users = project.actors(origin, tokens)
                    pid = setup(origin, owner, users)
                else:
                    ledger.require(project.actors(origin, tokens) == users, "changed repository actors")
                pids.add(child.pid)
                for phase in phases:
                    if phase in ("fresh", "edited"):
                        publish(root, origin, owner, int(phase == "edited"))
                    if phase == "revoked":
                        route = f"/api/v4/projects/{pid}/members/{users['reporter']}"
                        status, _, _ = reads.client.resource_exchange(origin, owner, "DELETE", route, None)
                        ledger.require(status == 204, "failed to remove reporter")
                    check_git(root, origin, owner, phase)
                    check_rest(origin, tokens, pid, users, phase)
                    for name, doc in docs.items():
                        request = payload(doc, phase)
                        for role, token in tokens.items():
                            reply = reads.post(origin, token, request)
                            rows.append(record(doc, phase, role, observe(name, base, *reply)))
            ledger.require(child.poll() is not None, "child still running")
    return dict(project=pid), rows


def summarize(report, args, docs, ids, rows):
    ledger.fields(ids, ("project",))
    pid = ids["project"]
    ledger.require(type(pid) is int and pid > 0 and isinstance(rows, list), "wrong repository fixture")
    differences = []
    for (phase, name, role), row in zip(schedule(), rows, strict=True):
        seen = row["observation"]
        search.validate(seen, "project")
        ledger.require(ledger.encode(row) == ledger.encode(record(docs[name], phase, role, seen)),
                       "changed repository request, actor or order")
        wanted = ledger.digest(ledger.encode(expected(pid, phase, name, role)))
        if seen != dict(http=200, json=True, data="present", errors=[], value_sha256=wanted):
            differences.append(dict(phase=phase, name=name, role=role))
    return dict(mode="local_graphql_repository", ce_sha=ledger.CE, source_sha=args.source_sha,
                scope_receipt=args.scope_receipt, plan_sha256=report["plan_sha256"], inventory_receipt=args.inventory_receipt,
                schema_sha256=report["local"]["schema_sha256"], binary_sha256=args.binary_sha256,
                driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                project_sha256=ledger.digest(Path(project.__file__).read_bytes()),
                shared_sha256=ledger.digest(Path(search.__file__).read_bytes()),
                client_sha256=ledger.digest(Path(reads.__file__).read_bytes()), ids=ids, rows=rows,
                requests_executed=dict(ce=0, forge=len(rows)), differences=differences,
                outcome="difference" if differences else "local_match", blocked_legs=list(ledger.LEGS),
                paired=False, behavioral_passes=0)


def steps(name, role):
    result = []
    for phase in PHASES:
        if role == "owner" and name == "getRepositoryFile" and phase in ("edited", "revoked"):
            result.append(dict(id="push" if phase == "edited" else "revoke", kind="write"))
        result.append(dict(id=phase, kind="read" if phase in ("fresh", "snapshot") else "readback"))
    return result


def propose(report, rows):
    patches, cases = [], []
    for name in PINS:
        row = review.eligible(rows, (review.OPS, name))
        ref = report["operations"][name]
        ledger.require(row["domain"] == ref["domain"] == "W03" and row["ce_blob"] == ref["blob"]
                       and row["ce_source"] == f'{ref["source"]}#L{ref["line"]}', "different repository source")
        if row.get("e8_assignment"):
            required = {role.strip().lower() for role in row["e8_assignment"]["roles"].split(",")}
            ledger.require(required <= project.ACTORS.keys(), "missing repository actor")
        names = []
        for role in project.ACTORS:
            key = f"t03.repo.{name}.{role}"
            names.append(key)
            cases.append(dict(case_id=key, role=role, driver="contract", domain="W03", client="local.graphql",
                              config=FIXTURE, data_state="private_repository", legs=list(ledger.LEGS),
                              steps=steps(name, role)))
        patches.append(ui_bindings.proposal(row, fixture=FIXTURE, clients=["local.graphql"],
                                            data_states=["private_repository"], roles=list(project.ACTORS),
                                            scenario_ids=names))
    return patches, cases


def run(args):
    return search.sequence(args, queries=PINS, roots={}, prepare=documents, collect=capture, replay=summarize,
                           bind=propose, receipt_key="repository_receipt")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(search.main(__doc__, run))
