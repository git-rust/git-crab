"""W03 deterministic Git content, clone evidence and pinned CE REST projections."""

import base64
import subprocess
from urllib.parse import quote, urlencode

import ce_sources
import clients_git as t05
import ledger
import oracle

git = t05.git_ops
BRANCH = "feature/content"
LIGHT, TAG = "v1.0", "v2.0"
ANNOTATION = "Content fixture"
CLOCK = "2024-01-01T00:00:00Z"
STAGES = ("seed", "restarted", "advanced")
BINARY, TOOL, LINK = "docs/data.bin", "docs/tool.txt", "docs/link"
CASES = {
    "branch": ("branches/:branch", "branches", 714),
    "light": ("tags/:tag_name", "tags", 595),
    "annotated": ("tags/:tag_name", "tags", 595),
    "ancestor": ("merge_base", "repositories", 1702),
    "tree.one": ("tree", "repositories", 45),
    "tree.two": ("tree", "repositories", 45),
    "executable": ("files/:file_path", "files", 526),
    "binary": ("files/:file_path", "files", 505),
    "pinned": ("files/:file_path", "files", 570),
    "raw": ("files/:file_path/raw", "files", 1264),
    "blob": ("blobs/:sha/raw", "repositories", 344),
    "object.binary": ("blobs/:sha", "repositories", 262),
    "object.link": ("blobs/:sha", "repositories", 262),
    "blame": ("files/:file_path/blame", "files", 879),
    "blame.range": ("files/:file_path/blame", "files", 904),
    "contributors.main": ("contributors", "repositories", 1474),
    "contributors.branch": ("contributors", "repositories", 1503),
    "compare.tags": ("compare", "repositories", 1003),
    "compare.branch": ("compare", "repositories", 964),
}


def catalog(checkout):
    specs, result = {}, {}
    for case, (route, family, line) in CASES.items():
        path = f"spec/requests/api/{family}_spec.rb"
        if path not in specs:
            specs[path] = subprocess.check_output([*ce_sources.git(checkout), "show", ledger.CE + ":" + path])
        content = specs[path]
        if not content.splitlines()[line - 1].strip().startswith((b"it '", b'it "', b"specify do")):
            raise ValueError("unavailable CE selector")
        result[case] = dict(route="GET /projects/:id/repository/" + route, selector=f"{path}#L{line}",
                            source_sha256=ledger.digest(content))
    return result


def profile():
    return [dict(case_id="w03." + case, role="reporter", data_state="private-content", config="git-http-ssh",
                 domain="W03", driver="git", client="rest-v4", legs=list(ledger.LEGS),
                 steps=[dict(id=s, kind="read" if s == "seed" else "readback") for s in STAGES])
            for case in CASES]


def reviews():
    for route in sorted({r[0] for r in CASES.values()}):
        yield dict(kind="rest", id="GET /projects/:id/repository/" + route, domain="W03",
                   fixture="private-content", clients=["rest-v4"], roles=["reporter"], data_states=["private-content"],
                   scenario_ids=["w03." + name for name, row in CASES.items() if row[0] == route])


def files(advanced):
    return {
        BINARY: ("100644", b"\x00\xff\r\n" + (b"\x03" if advanced else b"\x02")),
        git.GUIDE: ("100644", git.MAIN + (b"After restart\n" if advanced else b"Before restart\n")),
        LINK: ("120000", b"tool.txt"),
        TOOL: ("100644" if advanced else "100755", b"Plain fixture. Never executed.\n"),
    }


def commit(source, env, advanced):
    if not advanced:
        git._local(source, env, "switch", "-c", BRANCH, "main")
        (source / LINK).symlink_to("tool.txt")
    for path, (mode, content) in files(advanced).items():
        if mode != "120000":
            (source / path).write_bytes(content)
            (source / path).chmod(int(mode[-3:], 8))
    git._local(source, env, "add", "docs")
    git._local(source, env, "commit", "-m", "Update content [skip ci]")
    if not advanced:
        git._local(source, env, "tag", "-a", TAG, "-m", ANNOTATION)


def graph(repo, env, *, advanced=False, clone=False):
    """Project independent Git bytes and modes, including the previous revision after fast-forward."""
    def read(*args):
        return git._local(repo, env, *args)

    def oid(ref):
        return read("rev-parse", "--verify", ref).decode().strip()

    prefix = "refs/remotes/origin/" if clone else "refs/heads/"
    main, topic, tip = [oid(prefix + name) for name in ("main", "topic", BRANCH)]
    seed = oid(TAG + "^{commit}")
    t05.check(oid(LIGHT) == main and oid(seed + "^") == main and oid(topic + "^") == main, "parents")
    t05.check((oid(tip + "^") == seed if advanced else tip == seed), "stale_branch")
    if clone:
        t05.check(oid("HEAD") == main, "default_branch")
    read("fsck", "--strict", "--no-dangling")
    refs = {"refs/heads/" + name: oid(prefix + name) for name in ("main", "topic", BRANCH)}
    refs.update({"refs/tags/" + name: oid(name) for name in (LIGHT, TAG)})
    blobs = {}
    for commit_id, newer in {seed: False, tip: advanced}.items():
        entries = {}
        for path, (mode, raw) in files(newer).items():
            blob = oid(commit_id + ":" + path)
            t05.check(read("ls-tree", commit_id, "--", path) == f"{mode} blob {blob}\t{path}\n".encode(), "mode")
            t05.check(read("cat-file", "blob", blob) == raw, "blob")
            entries[path] = dict(oid=blob, mode=mode, sha256=ledger.digest(raw))
        blobs[commit_id] = entries
    return dict(refs=refs, main=main, topic=topic, tip=tip, seed=seed, tag=oid(TAG), blobs=blobs)


def plan(snapshot):
    """Case paths are relative to the project repository. Expectations use only local fixture objects."""
    tip, seed, main = (snapshot[k] for k in ("tip", "seed", "main"))
    advanced = tip != seed
    parent = seed if advanced else main
    yield "branch", "branches/" + quote(BRANCH, safe=""), dict(
        name=BRANCH, default=False, can_push=False, commit=dict(id=tip, parent_ids=[parent]))
    # GET reads a Gitaly message string, even without an annotation (#250).
    yield "light", "tags/" + LIGHT, dict(name=LIGHT, target=main, message="", created_at=None, commit=dict(id=main))
    yield "annotated", "tags/" + TAG, dict(name=TAG, target=snapshot["tag"], message=ANNOTATION,
                                           created_at=CLOCK, commit=dict(id=seed, parent_ids=[main]))
    yield "ancestor", "merge_base?" + urlencode({"refs[]": ["topic", BRANCH]}, doseq=True), dict(id=main)
    tree = [dict(path=p, name=p.split("/")[-1], type="blob", mode=e["mode"], id=e["oid"])
            for p, e in sorted(snapshot["blobs"][tip].items())]
    for i, name in enumerate(("tree.one", "tree.two")):
        query = urlencode(dict(path="docs", ref=BRANCH, per_page=2, page=i + 1))
        yield name, "tree?" + query, tree[2 * i:2 * i + 2]
    for name, path, ref in [("executable", TOOL, BRANCH), ("binary", BINARY, BRANCH), ("pinned", TOOL, seed)]:
        revision = seed if ref == seed else tip
        entry = snapshot["blobs"][revision][path]
        mode, content = files(revision != seed)[path]
        yield name, "files/" + quote(path, safe="") + "?" + urlencode(dict(ref=ref)), dict(
            file_path=path, file_name=path.split("/")[-1], blob_id=entry["oid"], size=len(content),
            commit_id=revision, last_commit_id=revision, encoding="base64", content_sha256=entry["sha256"],
            content=base64.b64encode(content).decode(), execute_filemode=mode == "100755")
    raw = files(advanced)[BINARY][1]
    yield "raw", "files/" + quote(BINARY, safe="") + "/raw?" + urlencode(dict(ref=BRANCH)), raw
    yield "blob", "blobs/" + snapshot["blobs"][tip][BINARY]["oid"] + "/raw", raw
    for name, path in (("object.binary", BINARY), ("object.link", LINK)):
        oid = snapshot["blobs"][tip][path]["oid"]
        data = files(advanced)[path][1]
        yield name, "blobs/" + oid, dict(sha=oid, size=len(data), encoding="base64",
                                         content=base64.b64encode(data).decode())
    # Guide line one survives both changes. Only the second line belongs to the branch tip.
    blame_path = "files/" + quote(git.GUIDE, safe="") + "/blame?"
    lines = files(advanced)[git.GUIDE][1].decode().splitlines()
    groups = [dict(commit=dict(id=revision), lines=[line]) for revision, line in zip((main, tip), lines, strict=True)]
    yield "blame", blame_path + urlencode(dict(ref=BRANCH)), groups
    span = urlencode({"ref": BRANCH, "range[start]": 2, "range[end]": 2})
    yield "blame.range", blame_path + span, groups[1:]
    # CE's contributor projection keeps line counters at zero even on a newly populated branch.
    for name, ref, count in (("contributors.main", "main", 1), ("contributors.branch", BRANCH, 3 if advanced else 2)):
        yield name, "contributors?" + urlencode(dict(ref=ref)), [
            dict(name="Swap owner", email="swapowner@example.invalid", commits=count, additions=0, deletions=0)]
    for name, start, end, updated in (("compare.tags", LIGHT, TAG, False),
                                      ("compare.branch", TAG if advanced else "main", BRANCH, advanced)):
        changes = []
        for path, (mode, _) in sorted(files(updated).items()):
            if path == LINK and updated:
                continue
            change = dict(old_path=path, new_path=path, b_mode=mode, deleted_file=False, renamed_file=False,
                          new_file=not updated and path != git.GUIDE)
            if not change["new_file"]:
                change["a_mode"] = files(False)[path][0]
            changes.append(change)
        yield name, "compare?" + urlencode({"from": start, "to": end}), dict(
            commits=[dict(id=tip if updated else seed, parent_ids=[seed if updated else main])], diffs=changes)


def errors(actual, expected, path=""):
    """Never use response keys or data for diagnostics. Compare only the declared fields."""
    if type(actual) is not type(expected):
        return [path + ":type"]
    if isinstance(expected, dict):
        result = []
        for key, value in expected.items():
            field = path + "/" + key
            if key not in actual:
                result.append(field + ":missing")
            else:
                result.extend(errors(actual[key], value, field))
        return result
    if isinstance(expected, list):
        if len(actual) != len(expected):
            return [path + ":length"]
        if path == "/diffs" and all(isinstance(d, dict) and isinstance(d.get("new_path"), str) for d in actual):
            actual = sorted(actual, key=lambda x: x["new_path"])
        return [err for i, value in enumerate(expected) for err in errors(actual[i], value, f"{path}/{i}")]
    if path == "/created_at" and expected is not None:
        try:
            actual = oracle.timestamp(actual, path)[0]
            expected = oracle.timestamp(expected, path)[0]
        except oracle.Failure:
            return [path + ":timestamp"]
    if path == "/content" and isinstance(actual, str):
        actual = "".join(actual.split())
    return [] if expected == actual else [path + ":value"]


def assess(name, expected, status, headers, body):
    if status != 200:
        return ["status"]
    if not isinstance(expected, bytes) and headers.get("content-type") != "application/json":
        return ["media_type"]
    result = errors(body, expected)
    if name.startswith("tree."):
        first = name == "tree.one"
        required = {"x-page": "1" if first else "2", "x-per-page": "2", "x-total": "4", "x-total-pages": "2",
                    "x-next-page": "2" if first else "", "x-prev-page": "" if first else "1"}
        if not headers.get("link") or any(headers.get(k) != v for k, v in required.items()):
            result.append("pagination")
    if name.startswith("contributors."):
        required = {"x-page": "1", "x-per-page": "20", "x-total": "1", "x-total-pages": "1",
                    "x-next-page": "", "x-prev-page": ""}
        if not headers.get("link") or any(headers.get(k) != v for k, v in required.items()):
            result.append("pagination")
    if name.startswith("compare.") and isinstance(body, dict):
        if "..." not in str(body.get("web_url", "")):
            result.append("web_url")
        if isinstance(body.get("diffs"), list):
            changed = [d for d in body["diffs"] if isinstance(d, dict) and d.get("new_path") == git.GUIDE]
            updated = any(d["new_path"] == TOOL and not d["new_file"] for d in expected["diffs"])
            line = "+After restart" if updated else "+Before restart"
            if len(changed) != 1 or line not in str(changed[0].get("diff", "")).splitlines():
                result.append("guide_patch")
    return result
