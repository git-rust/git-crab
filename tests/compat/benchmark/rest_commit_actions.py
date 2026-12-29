"""Private W03 repository writes with independent Git object readbacks."""

import base64
from functools import partial
from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
import rest_branches as pages
import rest_protections as refs
import rest_snippet_notes as common
from rest_client import resource_exchange as exchange
from rest_subscriptions import MEMBERS, ROLES, USERS

MODE = "single_engine_commit_actions"
GROUP = "t02-commit-writes"
PATH = GROUP + "/sample"
FIXTURE = "private-repository-writes"
STATE = "file-history-and-diverged-branches"
PINS = ledger.unique((path, sha) for sha, path in (
    ("dc78ebedc9448e72f78c6f4869e26e202815e8dce85b0ba9347f2e922b394a95", "app/finders/repositories/changelog_commits_finder.rb"),
    ("c9519afc6b182d3885c0cc710095e27edd9b95a13227c33a1d793807c707aafd", "app/models/commit.rb"),
    ("6179774767c024bc063f92bca7fb34a8974685d8d150f6363650ae25914f5ce4", "app/models/repository.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("a9c3a1e9ea6be96ef557180643893e708be737ef78cea5a6f3c39970ecd25130", "app/services/commits/change_service.rb"),
    ("7aa0fc39bcaa679a3f651e3cb3ed54c54daa42383018e7359a4f4fe883975539", "app/services/commits/cherry_pick_service.rb"),
    ("cc44196ad12fedf57364935902530e33755ad12c55f06afbfebe3d065d238147", "app/services/commits/create_service.rb"),
    ("05094ed77fe680be0f12a7da45d6e0416d515977b919a1708d83d53161262e2b", "app/services/commits/revert_service.rb"),
    ("2d83648f2a5235782372baad1b7275470b02fc50327f81febaf47058ec635d14", "app/services/files/base_service.rb"),
    ("da9969cb3abeecde1c4bd1b07033655b000d3328ca6e57f1e4c09f3135e9eb42", "app/services/files/create_service.rb"),
    ("9d5f2d2ab99d9e92a4d6b5e82a1bcd021339f8a57238949ef7fcece60ace4a99", "app/services/files/delete_service.rb"),
    ("025940f8aaca0cc7cf7ade2b245f39f2f5c0828fdff64664917710614ae713f7", "app/services/files/multi_service.rb"),
    ("e6357060b08bfc2961516499d81553af2c75530e9de5e62c581e1681377990fe", "app/services/files/update_service.rb"),
    ("3f8859cccf8a9f6b3892ea55dfb019f7655f47137070f25380077888f29adb99", "app/services/repositories/changelog_service.rb"),
    ("afb61fe726964f3a713c52c2c3d153f10e613d810a93d58c43c94cb3ba77c93b", "app/services/submodules/update_service.rb"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("e4ca23712471509d1c73f625c79ae0acfba0085903a87a7d64a61630145a63da", "lib/api/commits.rb"),
    ("039b73bf797af168e79d41983b0f8da13693d09f9df5c02835d8fee3a53aed0b", "lib/api/entities/changelog.rb"),
    ("1437ca5bdf08d0676387a1a860f0c7ba8f679e0da62d94ca63ef6677c6634104", "lib/api/entities/commit.rb"),
    ("26fce94bcdac4a85cf4efbd69f627c7ecf35b7fd2132f5f54321ce3fa02e072b", "lib/api/entities/commit_detail.rb"),
    ("f9d875e9bcaa1a6f05550f08d3bcd7b7190fe0774d7536a99b682395bccb11a3", "lib/api/entities/commit_stats.rb"),
    ("161c950869339e7428a3ac1eb680528a10353a0eae29986ebb623103ff967718", "lib/api/files.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("2fe57b764b51257608ad27b783738e08fefbf5b177dc7af0c7e07112e6eb3f75", "lib/api/helpers/commits_body_uploader_helper.rb"),
    ("169c994223b6112f94630e4f8b680a8b289b0296618b9f2c652e87accd01a9e5", "lib/api/repositories.rb"),
    ("711bb6acbc2c2f9e5c1e15ad0f0a2b4269834c93ed83fb22c50796d0d01b33d8", "lib/api/submodules.rb"),
    ("3da32940e64bbc76ae6156dd090e014d71fb64f7615ffc17e0b2fde319d01738", "lib/gitlab/changelog/committer.rb"),
    ("205f00135d799b24ec843a708915ba1cc7f81e13b7c03ea3eeaa5282a5b92ea8", "lib/gitlab/changelog/config.rb"),
    ("d83c0e199a77119a1eda4562d9414b08ef614abdea2edc45d54713042f5d8ab9", "lib/gitlab/changelog/generator.rb"),
    ("19d840bec8261074e26e7cb8094ae5377a293ab504c2654acb7414f286e61d46", "lib/gitlab/changelog/release.rb"),
    ("7d525c027362b93fb69ff386d310e9de996415d1c69b6a8758185051520ead02", "lib/gitlab/changelog/template.tpl"),
    ("04da7d9354e905754c39fe946982455da17b5cc49d24f77565a3ffff2f986c07", "lib/gitlab/gitaly_client/operation_service.rb"),
    ("1e944d45bdf0c3eef80869f0a85902cd33f154a5a3066cc86e51a8aaa9561fbc", "lib/gitlab/url_builder.rb"),
    ("596a338a32532881d12ea0eb0171757d184503dab49fa964b3633f340f331a0a", "spec/fixtures/api/schemas/public_api/v4/commit/basic.json"),
    ("2ed802c2aac03fd602f93a1f2456d49057d82ec06651edca0760154929664cd3", "spec/fixtures/api/schemas/public_api/v4/commit/detail.json"),
    ("0e0b94acbb187d44e1d108af7e2365f19c08eb9790032ffe34c9105b24c2d236", "spec/fixtures/api/schemas/public_api/v4/commit_stats.json"),
    ("17e99ba930329b92271513629139b9b1da719c335fa9843cb25a232fc4f8aa64", "spec/requests/api/commits_spec.rb"),
    ("24b6ba2edbdf2966dcf57fdbaa07eec0859ad45f996b162d9231b8474bb9564e", "spec/requests/api/files_spec.rb"),
    ("111aa395a31d16c8b58ac32bbff1f7d93e232816f667f392ccdff8659e0280e3", "spec/requests/api/repositories_spec.rb"),
    ("a25f86bb94eba80617d305179c380c9aa5d6e8e88d4c39e678e92962be31e9c0", "spec/requests/api/submodules_spec.rb"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed repository write source")
        if path == "lib/api/api.rb":
            lines = raw.decode().splitlines()
            mounts = {274: "Commits", 297: "Files", 378: "Repositories", 386: "Submodules"}
            ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                           "missing CE write mount")


ROOT = "/projects/:id/repository/"
OPERATIONS = {
    **{name: method + " " + ROOT + "files/:file_path" for name, method in
       (("create", "POST"), ("update", "PUT"), ("delete", "DELETE"))},
    "batch": "POST " + ROOT + "commits",
    "cherry_pick": "POST " + ROOT + "commits/:sha/cherry_pick",
    "revert": "POST " + ROOT + "commits/:sha/revert",
    "module": "PUT " + ROOT + "submodules/:submodule",
    "preview": "GET " + ROOT + "changelog",
    "publish": "POST " + ROOT + "changelog",
}
ROUTES = {route: "repo_write." + name for name, route in OPERATIONS.items()}
FILE = "docs/révision + 1.txt"
MODULE = "vendor/local"
BIN = b"\0\xffrevision\n"
TEXT = "first line\nαβ\n"
MISSING = "f" * 40
BRANCHES = dict(main="base", files="base", batch="base", move="base", source="topic", clash="conflict",
                pick="base", undo="topic", dependency="module", notes="topic")
TARGET = dict(create="files", update="files", delete="files", batch="batch", module="dependency",
              cherry_pick="pick", revert="undo", preview="source", publish="notes")
MESSAGES = dict(base="Base", topic="Add feature\n\nChangelog: Added", conflict="Clashing line", module="Add local link",
                create="New UTF-8 path", update="Binary revision", delete="Remove file", batch="Atomic update",
                move="Rename and chmod", link="Retarget local link", cherry_pick="Backport feature",
                publish="Document version 1.2.3")
BASE = {"value.txt": "initial\n", "old.txt": "obsolete\n"}
TOPIC = BASE | {"value.txt": "feature\n"}
LINK = '[submodule "local"]\n\tpath = vendor/local\n\turl = ../sample.git\n'
FILES = ("create", "update", "delete")
TRANSPLANTS = ("cherry_pick", "revert")
BAD = "400 Bad request - "
DENIED = "403 Forbidden - You are not allowed to push into this branch"
RANGE_ERROR = "Failed to generate the changelog: Invalid or not found commit value in the given range"


def notes(base, handles, empty=False):
    first = "## 1.2.3 (2026-03-26)\n\n"
    if empty:
        return first + "No changes.\n"
    return first + f"### Added (1 change)\n\n- [Add feature]({base}/{PATH}/-/commit/{handles['topic']})\n"


def trees(base, handles):
    """Build the expected complete trees independently of the HTTP payloads."""
    return dict(base=BASE, topic=TOPIC, conflict=BASE | {"value.txt": "competing\n"},
                module=BASE | {".gitmodules": LINK, MODULE: ("160000", handles["base"])},
                create=BASE | {FILE: TEXT}, update=BASE | {FILE: ("100755", BIN)},
                batch={"value.txt": "changed\n", "new.txt": "new\n"},
                move={"renamed.txt": "obsolete\n", "value.txt": ("100755", b"initial\n")},
                link=BASE | {".gitmodules": LINK, MODULE: ("160000", handles["topic"])},
                publish=TOPIC | {"CHANGELOG.md": notes(base, handles)})


def item(name, role, step, status, *, message=None, **args):
    if message:
        args["error"] = {"message": message}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=status, **args)


def denied(name):
    for role in ("anonymous", "outsider", "reporter"):
        if role == "reporter":
            reason = {"delete": "403 Forbidden", "module": "403 Forbidden",
                      "publish": "403 Forbidden - You are not allowed to commit a changelog on this branch"}
            yield item(name, role, "denied", 403, message=reason.get(name, DENIED))
        elif role == "anonymous" and name in ("module", "create", "update", "batch"):
            yield item(name, role, "denied", 401, message="401 Unauthorized")
        else:
            yield item(name, role, "denied", 404, message="404 Project Not Found")


def files():
    yield from denied("create")
    yield item("create", "owner", "encoding", 400, message=BAD + "encoding must be text or base64")
    yield item("create", "owner", "write", 201, record="create")
    yield item("create", "maintainer", "duplicate", 400, message="A file with this name already exists")
    yield from denied("update")
    yield item("update", "owner", "missing", 400, message=BAD + "content is required")
    yield item("update", "maintainer", "write", 200, record="update")
    yield item("update", "owner", "stale", 400,
               message="You are attempting to update a file that has changed since you started editing it.")
    yield from denied("delete")
    yield item("delete", "maintainer", "stale", 400,
               message="You are attempting to delete a file that has been previously updated.")
    yield item("delete", "owner", "write", 204, record="delete")
    yield item("delete", "owner", "absent", 400, message="A file with this name doesn't exist")


def actions():
    yield from denied("batch")
    yield item("batch", "owner", "empty", 400, message=BAD + "Provide at least one action, or set allow_empty to true")
    yield item("batch", "owner", "rollback", 400, message="A file with this name doesn't exist")
    yield item("batch", "maintainer", "write", 201, record="batch")
    yield item("batch", "owner", "move", 201, record="move")
    yield from denied("module")
    yield item("module", "maintainer", "missing", 400, error={"error": "commit_sha is missing"})
    yield item("module", "owner", "write", 200, record="link")


def transplant(name):
    yield from denied(name)
    yield item(name, "owner", "absent", 404, message="404 Commit Not Found")
    verb = "cherry-pick" if name == "cherry_pick" else "revert"
    phrase = "into source" if name == "cherry_pick" else "in main"
    yield item(name, "maintainer", "empty", 400, error={
        "message": f"Commit {verb} failed: There is nothing to {verb} {phrase}.", "error_code": "empty", "dry_run": "error"})
    yield item(name, "owner", "conflict", 400, error={
        "message": f"Commit {verb} failed: These changes conflict with changes on clash. {verb.capitalize()} locally to resolve the conflicts.",
        "error_code": "conflict", "dry_run": "error"})
    yield item(name, "maintainer", "dry", 200)
    yield item(name, "owner", "write", 201, record=name)


def requests(reloaded):
    if not reloaded:
        yield from files()
        yield from actions()
        for name in TRANSPLANTS:
            yield from transplant(name)
        yield from denied("publish")
        yield item("publish", "owner", "missing", 422, message=RANGE_ERROR)
        yield item("publish", "maintainer", "write", 200, record="publish")
        yield item("publish", "owner", "retry", 200)
    # A readback belongs to its original write selector. It only issues GET
    # requests, including when a server rejected a required write.
    for role in ROLES:
        if role not in MEMBERS:
            yield item("preview", role, "denied", 404, message="404 Project Not Found")
            continue
        for step in ("included", "filtered"):
            yield item("preview", role, step, 200)
        for key in ("create", "update", "delete", "batch", "move", "link", *TRANSPLANTS, "publish"):
            name = {"move": "batch", "link": "module"}.get(key, key)
            yield item(name, role, "stored." + key, 200, stored=key, read=True)
    yield item("preview", "owner", "missing", 422, message=RANGE_ERROR)


def branch(req):
    if req["step"] == "conflict":
        return "clash"
    if req["step"] == "empty" and req["name"] in TRANSPLANTS:
        return "source" if req["name"] == "cherry_pick" else "main"
    if req["step"] == "move" or req.get("stored") == "move":
        return "move"
    return TARGET[req["name"]]


def payload(req, handles):
    name, step = req["name"], req["step"]
    data = {"branch": branch(req)}
    if name in TRANSPLANTS:
        data["dry_run"] = step != "write"
        if name == "cherry_pick":
            data["message"] = MESSAGES[name]
        return data
    if name in ("preview", "publish"):
        opts = {"version": "1.2.3", "date": "2026-03-26T00:00:00Z", "from": handles["base"],
                "to": MISSING if step == "missing" else handles["topic"]}
        if step == "filtered":
            opts.update(trailer="Custom")
        if name == "publish":
            opts.update(data, message=MESSAGES["publish"], file="CHANGELOG.md")
        return opts
    if name == "module":
        data["commit_message"] = MESSAGES["link"]
        if step != "missing":
            data.update(commit_sha=handles["topic"])
        return data
    data["commit_message"] = MESSAGES[req.get("record", name)]
    if name == "batch":
        changes = [dict(action="create", file_path="new.txt", content="new\n"),
                   dict(action="update", file_path="value.txt", content="changed\n"),
                   dict(action="delete", file_path="old.txt")]
        if step == "empty":
            changes = []
        if step == "rollback":
            changes[2]["file_path"] = "missing.txt"
        if step == "move":
            changes = [dict(action="move", file_path="renamed.txt", previous_path="old.txt"),
                       dict(action="chmod", file_path="value.txt", execute_filemode=True)]
        return dict(data, actions=changes)
    if name == "create":
        return dict(data, encoding="invalid" if step == "encoding" else "text", content=TEXT)
    if name == "update" and step != "missing":
        body = b"different" if step == "stale" else BIN
        data.update(encoding="base64", execute_filemode=True, content=base64.b64encode(body).decode())
    data["last_commit_id"] = handles["create" if step == "stale" or name == "update" else "update"]
    return data


def target(req, ids, handles):
    project = PATH if req["role"] in ("reporter", "maintainer") else str(ids["project"])
    root = "/api/v4/projects/" + quote(project, safe="") + "/repository/"
    if "stored" in req:
        # Keep file history readable after deletion. If the write never
        # materialized, request the actual branch and report the missing ID.
        ref = handles.get(req["stored"], branch(req)) if req["name"] in ("create", "update") else branch(req)
        return "GET", root + "commits/" + ref, None
    method, path = req["id"].split()
    path = root + path.removeprefix(ROOT)
    path = path.replace(":file_path", quote(FILE, safe="")).replace(":submodule", quote(MODULE, safe=""))
    path = path.replace(":sha", MISSING if req["step"] == "absent" else handles["topic"])
    data = payload(req, handles)
    if method == "GET":
        return method, path + "?" + urlencode(data), None
    return method, path, data


def digest():
    plan = list(requests(False))
    handles = {key: str(i) * 40 for i, key in enumerate(("base", "topic", "create", "update"), 1)}
    manifests = {k: {p: [m, base64.b64encode(b).decode() if isinstance(b, bytes) else b]
                     for p, (m, b) in entries(tree).items()} for k, tree in trees("local", handles).items()}
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, USERS, MESSAGES, BRANCHES, TARGET, manifests,
                                        [target(r, {"project": 47}, handles) for r in plan], plan, list(requests(True))]))


def entries(files):
    return {path: ("100644", content.encode()) if isinstance(content, str) else content
            for path, content in files.items()}


def oid(raw):
    value = raw.decode("ascii").strip()
    ledger.hexadecimal(value, 40)
    return value


def tree_id(git, source, manifest):
    # Build the index only in the throwaway client. A gitlink is an object
    # reference, never a request to initialize or fetch a submodule.
    git("read-tree", "--empty")
    for path, (mode, body) in entries(manifest).items():
        if mode == "160000":
            sha = body
        else:
            (source / "blob").write_bytes(body)
            sha = oid(git("hash-object", "-w", "--", "blob"))
        ledger.hexadecimal(sha, 40)
        git("update-index", "--add", "--cacheinfo", mode, sha, path)
    return oid(git("write-tree"))


def seed(origin, owner, handles, source, git_ops, remote):
    local = source.parent / "edit-git"
    local.mkdir(mode=0o700)
    env = git_ops._environment(local)
    git = partial(git_ops._local, local, env)
    git("init", "--template=", "-b", "main")
    for key, tree in (("base", BASE), ("topic", TOPIC), ("conflict", BASE | {"value.txt": "competing\n"}),
                      ("module", None)):
        if tree is None:
            tree = trees(origin.base, handles)[key]
        parent = ["-p", handles["base"]] if key != "base" else []
        handles[key] = oid(git("commit-tree", tree_id(git, local, tree), *parent, "-m", MESSAGES[key]))
    handles["trees"] = {k: tree_id(git, local, tree) for k, tree in trees(origin.base, handles).items()}
    handles["wanted"] = initial = {k: handles[v] for k, v in BRANCHES.items()}
    remote(origin, owner, local, "push", "--atomic", origin.base + "/" + PATH + ".git",
           *(sha + ":refs/heads/" + k for k, sha in initial.items()))
    matches = []
    for path in (source.parent / "repos").glob("*.git"):
        ledger.require(path.is_dir() and not path.is_symlink(), "invalid local repository")
        read = partial(git_ops._local, path, env, "--no-replace-objects")
        if oid(read("rev-parse", "--verify", "refs/heads/main")) == handles["base"]:
            matches.append(read)
    ledger.require(len(matches) == 1, "ambiguous local repository")
    handles["git"] = matches[0]
    ledger.require(all(oid(matches[0]("rev-parse", "--verify", handles[key] + "^{tree}")) == handles["trees"][key]
                       for key in ("base", "topic", "conflict", "module")), "changed seed")


def metadata(git, sha):
    ledger.hexadecimal(sha, 40)
    raw = git("show", "-s", "--format=%T%x00%P%x00%s%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B%x00", sha, "--")
    tree, parents, title, author, email, authored, committer, contact, date, message, _ = raw.decode().split("\0")
    return dict(id=sha, tree=tree, parent_ids=parents.split(), short_id=sha[:8], title=title, message=message,
                author_name=author, author_email=email, committer_name=committer, committer_email=contact,
                authored_date=authored, committed_date=date, created_at=date)


def stats(git, sha):
    ledger.hexadecimal(sha, 40)
    adds = deletes = 0
    for line in git("diff", "--no-ext-diff", "--no-textconv", "--numstat", "-M", sha + "^", sha, "--").splitlines():
        a, b, _ = line.split(b"\t", 2)
        if (a, b) != (b"-", b"-"):
            adds += int(a)
            deletes += int(b)
    return dict(additions=adds, deletions=deletes, total=adds + deletes)


def effect(key, handles):
    if key not in handles:
        return False
    data = metadata(handles["git"], handles[key])
    expected = {"delete": "base", "cherry_pick": "topic", "revert": "base"}.get(key, key)
    message = (f'Revert "Add feature"\n\nThis reverts commit {handles["topic"]}'
               if key == "revert" else MESSAGES[key])
    return (data["tree"] == handles["trees"][expected] and data["parent_ids"] == [handles["parent", key]]
            and data["message"].removesuffix("\n") == message and data["committer_name"] == handles["actor", key]
            and data["author_name"] == handles["actor", key])


def observe(req, handles, read_refs):
    ref = branch(req)
    wanted = handles["wanted"]
    # Compare every public ref to the last observed state plus this
    # operation's one permitted change. Keep the intended head separately
    # for all reads of the affected branch. An unexpected retry commit on
    # notes must remain visible there without changing file-case verdicts.
    observed = handles.setdefault("observed", dict(wanted))
    head = oid(handles["git"]("rev-parse", "--verify", "refs/heads/" + ref))
    if "record" in req:
        key = req["record"]
        if head != wanted[ref] and observed[ref] == wanted[ref]:
            handles["parent", key] = wanted[ref]
            handles["actor", key] = USERS[req["role"]]
            handles[key] = wanted[ref] = head
    key = req.get("record", req.get("stored"))
    expected = observed | {ref: wanted[ref]}
    matched, digest = refs.observe(read_refs, {"refs/heads/" + k: v for k, v in expected.items()})
    if not req.get("read") and not req["id"].startswith("GET "):
        observed[ref] = head
    return matched and head == wanted[ref] and (key is None or effect(key, handles)), digest


def commit(row, key, ids, handles, base, *, detail, include_stats):
    shape = pages.schema_valid(row, "commit/detail.json" if detail else "commit/basic.json")
    if not shape or key not in handles:
        return False, shape
    sha = handles[key]
    expected = metadata(handles["git"], sha)
    expected.pop("tree")
    expected.update(web_url=f"{base}/{PATH}/-/commit/{sha}", trailers={}, extended_trailers={})
    if detail:
        expected.update(project_id=ids["project"], status=None, last_pipeline=None)
    if include_stats:
        expected.update(stats=stats(handles["git"], sha))
    try:
        for field in ("committed_date", "created_at", "authored_date"):
            if oracle.timestamp(row.get(field), "/date")[0] != oracle.timestamp(expected.pop(field), "/date")[0]:
                return False, shape
    except oracle.Failure:
        return False, shape
    return (("stats" in row) == include_stats
            and all(k in row and ledger.encode(row[k]) == ledger.encode(v) for k, v in expected.items())), shape


def valid(req, raw, ids, handles, base):
    if req["expected"] == 204:
        return raw == b"", None
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "error" in req else False
    if "error" in req:
        return ledger.encode(row) == ledger.encode(req["error"]), None
    if "stored" in req:
        return commit(row, req["stored"], ids, handles, base, detail=True, include_stats=True)
    name = req["name"]
    if name in FILES:
        return row == {"file_path": FILE, "branch": branch(req)}, (isinstance(row, dict)
                and all(isinstance(row.get(k), str) for k in ("file_path", "branch")))
    if name == "publish":
        return type(row) is int and row == 200, type(row) is int
    if name == "preview":
        return (row == {"notes": notes(base, handles, req["step"] == "filtered")},
                isinstance(row, dict) and isinstance(row.get("notes"), str))
    if req["step"] == "dry":
        return row == {"dry_run": "success"}, isinstance(row, dict) and isinstance(row.get("dry_run"), str)
    return commit(row, req["record"], ids, handles, base, detail=name not in TRANSPLANTS,
                  include_stats=name == "batch")


def file_projection(path, at, key, handles, base):
    tree = trees(base, handles)[key]
    mode, content = entries(tree)[path]
    blob = oid(handles["git"]("rev-parse", "--verify", at + ":" + path))
    return dict(file_name=path.rsplit("/", 1)[-1], file_path=path, size=len(content), encoding="base64",
                content=base64.b64encode(content).decode(), content_sha256=ledger.digest(content), ref=at, blob_id=blob,
                commit_id=at, last_commit_id=at, execute_filemode=mode == "100755")


def alternate(req, origin, owner, ids, handles):
    key = req.get("record", req.get("stored"))
    if req["step"] == "retry":
        key = "publish"
    if key not in handles:
        return False, None
    root = f"/api/v4/projects/{ids['project']}/repository/"
    sha = handles[key]
    checks = {"create": FILE, "update": FILE, "delete": FILE, "batch": "new.txt", "move": "renamed.txt",
              "publish": "CHANGELOG.md", "cherry_pick": "value.txt", "revert": "value.txt"}
    if key == "link":
        status, headers, raw = exchange(origin, owner, "GET", root + "tree?path=vendor&ref=" + sha, None)
        try:
            rows = ledger.decode(raw)
        except (ValueError, RecursionError):
            rows = None
        ok = (status == 200 and rows == [dict(id=handles["topic"], name="local", path=MODULE, mode="160000", type="commit")])
    else:
        path = checks[key]
        ref = sha if key in ("create", "update") else branch(req)
        status, headers, raw = exchange(origin, owner, "GET", root + "files/" + quote(path, safe="") + "?ref=" + ref, None)
        tree = {"cherry_pick": "topic", "revert": "base"}.get(key, key)
        expected = ({"message": "404 File Not Found"} if key == "delete"
                    else dict(file_projection(path, sha, tree, handles, origin.base), ref=ref))
        try:
            ok = status == (404 if key == "delete" else 200) and ledger.encode(ledger.decode(raw)) == ledger.encode(expected)
        except (ValueError, RecursionError):
            ok = False
    return ok and headers.get("content-type", "").split(";")[0] == "application/json", [status, headers, ledger.digest(raw)]


def cross_check(req):
    return "stored" in req or "record" in req or req["step"] == "retry"


def release_count(req, handles):
    if req["name"] != "publish" or not cross_check(req):
        return None
    try:
        raw = handles["git"]("cat-file", "blob", "refs/heads/notes:CHANGELOG.md")
    except RuntimeError:
        return 0
    return sum(line.startswith(b"## 1.2.3 ") for line in raw.splitlines())


def project(req, status, media, headers, body, schema_ok, refs_ok, alternate_ok, sections):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(refs_ok) is bool, "missing repository ref check")
    ledger.require(type(alternate_ok) is bool if cross_check(req) else alternate_ok is None, "invalid write readback")
    for name, value in (("refs", refs_ok), ("alternate", alternate_ok)):
        if value is False:
            row["differences"].append(name)
    counted = req["name"] == "publish" and cross_check(req)
    ledger.require(type(sections) is int and sections >= 0 if counted else sections is None, "invalid release count")
    if counted and sections != 1:
        row["differences"].append("sections")
    return dict(row, refs_ok=refs_ok, alternate_ok=alternate_ok, sections=sections)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    rows, snapshots = [], []
    reloaded = "started" in handles
    handles["started"] = True
    for req in requests(reloaded):
        status, headers, raw = exchange(origin, credentials[req["role"]], *target(req, ids, handles))
        matched, observed = observe(req, handles, read_refs)
        body, shape = valid(req, raw, ids, handles, origin.base)
        other = detail = None
        if cross_check(req):
            other, detail = alternate(req, origin, credentials["owner"], ids, handles)
        media = headers.get("content-type", "").split(";")[0]
        fields = sorted(set(headers) - {"content-type"})
        sections = release_count(req, handles)
        rows.append(project(req, status, media == ("" if req["expected"] == 204 else "application/json"),
                            fields, body, shape if status == req["expected"] else None, matched, other, sections))
        snapshots.append([status, headers, ledger.digest(raw), observed, detail, sections])
    return rows, snapshots[-len(list(requests(True))):]
