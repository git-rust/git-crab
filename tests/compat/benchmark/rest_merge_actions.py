"""Private merge previews, raw Git diffs, rebase and detached manual pipelines."""

import base64
import re
import time
from functools import partial
from urllib.parse import quote, urlencode

import ledger
import rest
import rest_approvals as reviews
import rest_branches as pages
import rest_issuable_awards as parents
import rest_protections as refs
import rest_snippet_notes as common
import rest_subscriptions as personal
from rest_client import resource_exchange as exchange

GROUP = parents.GROUP
PATH = parents.PATH
MODE = "single_engine_merge_actions"
FIXTURE = "private-diverged-reviews"
STATE = "rebased-and-manual-pipelines"
ROLES = personal.ROLES
MEMBERS = personal.MEMBERS
PINS = {key: reviews.PINS[key] for key in (
    "app/models/merge_request.rb", "app/policies/merge_request_policy.rb",
    "config/authz/roles/reporter.yml", "config/authz/roles/maintainer.yml", "config/authz/roles/owner.yml",
    "lib/api/api.rb", "lib/api/entities/merge_request.rb", "lib/api/entities/merge_request_basic.rb",
    "lib/api/entities/user_basic.rb", "lib/api/helpers.rb", "lib/api/helpers/merge_requests_helpers.rb",
    "lib/api/merge_requests.rb", "lib/api/pagination_params.rb", "lib/gitlab/url_builder.rb",
    "lib/gitlab/pagination/offset_header_builder.rb", "lib/gitlab/pagination/offset_pagination.rb",
    "spec/fixtures/api/schemas/public_api/v4/merge_request.json", "spec/requests/api/merge_requests_spec.rb",
)}
PINS.update(ledger.unique((path, sha) for sha, path in (
    ("61eef6762b17c96fd4504562fb183e239ce84066713f1715e51882b4e7b5b56b", "app/finders/ci/pipelines_for_merge_request_finder.rb"),
    ("43313cc9c35f855853b8aa115eceb5158ac291b2ca7dbd367c4cbedab7d33d85", "app/models/ci/pipeline.rb"),
    ("1e923818784f200fbcdc3fcb385f00a7162eff66dd31414fb663ab884790829a", "app/services/auto_merge_service.rb"),
    ("e4eef8f0ea50143fa5e1dde5e5a9738b7292660124ca64fbbbe4a1ac329b910f", "app/services/ci/create_pipeline_service.rb"),
    ("beb411a7e72333372d6d00864016846c6b33acd9bc9ef47ee2e797484371c672", "app/services/merge_requests/create_pipeline_service.rb"),
    ("d3955f7b09c446e6e8d164a3e433e8be67fc927fa5e4bfe35d4b53ef9b353295", "app/services/merge_requests/merge_to_ref_service.rb"),
    ("595ee2719862effe632bc37fb949e7e71258d62658b0102ed0c7f2783620a2d6", "app/services/merge_requests/mergeability_check_service.rb"),
    ("70fea49d1d2c585c86a7c74aedb7a6ceb9601d93c76946f08cf1b7ca58dcee6c", "app/services/merge_requests/rebase_service.rb"),
    ("a8b187bde858ba9d5e2dc39ad96022882c771f732dc9a1e81261afd2241370d2", "lib/api/entities/ci/pipeline.rb"),
    ("f109bcf28048c0bb604afd6343df6aadf81cfe60cbe5543420df16c1a6a3f7e3", "lib/api/entities/ci/pipeline_basic.rb"),
    ("a92bdb1a45eed1cdd14aed65f5c746e3c5b161b00b05fcc7260ecad90ffa477e", "lib/gitlab/ci/pipeline/chain/validate/abilities.rb"),
    ("68737d6a4ac2c572fdb358de1ff1469543affcdaffad4aaaceeae0196dde1494", "spec/fixtures/api/schemas/public_api/v4/pipeline.json"),
    ("56346b7e53e7f4038b856392752a0c604e7af9ccaaa15cc7a82d3681df36af53", "spec/fixtures/api/schemas/public_api/v4/pipeline/basic.json"),
    ("81020f22bc498e7d20d71c641108c393c9dd91958b78b85d37381613165bc7ce", "spec/fixtures/api/schemas/public_api/v4/pipeline/detail.json"),
    ("fec75234a2f1d2d8ee43894219c7391e51a18153eac302ea2f12b97d7b6fb5e9", "spec/fixtures/api/schemas/public_api/v4/pipelines.json"),
    ("f94bc40526a3a6a1b8ab00cba1f92a1557c86f9afeef53871ed768b15ee60cc7", "workhorse/internal/git/diff.go"),
    ("11858617465c63dedbda43c88824f6d1a08bf69d2a048b9eddc938d1dcf92db4", "workhorse/internal/gitaly/diff.go"),
)))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed merge action source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[333].strip() == "mount ::API::MergeRequests",
                           "missing CE merge request mount")


OPERATIONS = {
    **{name: "GET " + reviews.MR + "/" + name for name in ("raw_diffs", "merge_ref", "pipelines")},
    "rebase": "PUT " + reviews.MR + "/rebase",
    "create": "POST " + reviews.MR + "/pipelines",
}
ROUTES = {route: "mr_action." + name for name, route in OPERATIONS.items()}
CONFIG = """gate:
  script: echo example
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
      when: manual
      allow_failure: false
"""
FILES = {
    "base": {"base.txt": b"common\n"},
    "old": {"review.txt": "early\nrévision\n".encode(), "data.bin": b"\x00\x01\xff\n"},
    "conflict": {"target.txt": b"source only\n"},
    "main": {"target.txt": b"target only\n"},
    "manual": {".gitlab-ci.yml": CONFIG.encode()},
}
HEADS = {"topic": "old", "manual": "manual", "conflict": "conflict"}
REBASE_ERROR = "Rebase failed: Rebase locally, resolve all conflicts, then push the branch."
ACTOR = {"automatic": "owner", "sync": "maintainer", "async": "owner"}
ORDER = list(reversed(ACTOR))
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
        "--submodule=short", "--find-renames", "--patch", "--full-index")


def commit_input(key):
    result = dict(branch="topic" if key == "old" else "main" if key == "base" else key, commit_message=key,
                  actions=[dict(action="create", file_path=path, encoding="base64",
                                content=base64.b64encode(data).decode()) for path, data in FILES[key].items()])
    if key in ("old", "manual", "conflict"):
        result["start_branch"] = "main"
    return result


def item(name, role, step, expected=200, *, head="new", visible=None, **args):
    iid = 99999 if step == "absent" else 2 if name in ("pipelines", "create") and step != "isolated" else 1
    if step == "conflict":
        iid = 3
    if expected in (401, 403, 404):
        missing = "404 Project Not Found" if step == "denied" else "404 Not found"
        args["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden - Cannot push to source branch",
                                     404: missing}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected,
                iid=iid, head=head, visible=ORDER if visible is None else visible, **args)


def writes():
    initial = dict(head="old", visible=["automatic"])
    for name in ("rebase", "create"):
        for role, status in (("anonymous", 401), ("outsider", 404)):
            yield item(name, role, "denied", status, **initial)
        yield item(name, "owner", "absent", 404, **initial)
    yield item("rebase", "reporter", "denied", 403, **initial)
    yield item("rebase", "maintainer", "invalid", 400, error={"error": "skip_ci is invalid"}, **initial)
    yield item("create", "reporter", "denied", 400, **initial,
               error={"message": {"base": ["Insufficient permissions to create a new pipeline"]}})
    yield item("create", "owner", "invalid", 400, error={"error": "async is invalid"}, **initial)
    yield item("raw_diffs", "reporter", "diverged", **initial)
    yield item("merge_ref", "owner", "diverged", **initial)
    yield item("pipelines", "reporter", "automatic", page=1, per_page=20, **initial)
    yield item("rebase", "maintainer", "conflict", 202, **initial)
    yield item("rebase", "owner", "submit", 202, visible=["automatic"])
    yield item("create", "maintainer", "sync", visible=["sync", "automatic"])
    yield item("create", "owner", "async", 202)


def requests(reloaded):
    if not reloaded:
        yield from writes()
    for role in ROLES:
        if role not in MEMBERS:
            for name in ("raw_diffs", "merge_ref", "pipelines"):
                yield item(name, role, "denied", 404)
            continue
        yield item("merge_ref", role, "conflict", 400, error={"message": "Merge request is not mergeable"})
        yield item("merge_ref", role, "rebased")
        yield item("raw_diffs", role, "rebased")
        yield item("pipelines", role, "isolated", page=1, per_page=20, visible=[])
        yield item("pipelines", role, "all", page=1, per_page=20)
        for n in range(1, len(ORDER) + 2):
            yield item("pipelines", role, f"page.{n}", page=n, per_page=1)
    for name in ("raw_diffs", "merge_ref", "pipelines"):
        yield item(name, "owner", "absent", 404)


def target(req, ids):
    method, path = req["id"].split()
    path = path.replace(":id", quote(parents.project_key(req, ids), safe=""))
    path = path.replace(":merge_request_iid", str(req["iid"]))
    payload = None
    if "page" in req:
        path += "?" + urlencode(dict(page=req["page"], per_page=req["per_page"]))
    if req["name"] == "rebase":
        payload = dict(skip_ci="invalid" if req["step"] == "invalid" else True)
    if req["name"] == "create":
        payload = {"async": "invalid" if req["step"] == "invalid" else req["step"] == "async"}
    return method, "/api/v4" + path, payload


def digest():
    plan = list(requests(False))
    return ledger.digest(ledger.encode([PINS, ROUTES, personal.USERS, PATH, ACTOR, HEADS, REBASE_ERROR, DIFF,
                                        [commit_input(k) for k in FILES], [target(r, {"project": 47}) for r in plan],
                                        plan, list(requests(True))]))


def wait(check, timeout=12):
    until = time.monotonic() + timeout
    for _ in range(48):
        if time.monotonic() >= until:
            break
        if check():
            return time.monotonic() <= until
        time.sleep(0.25)
    return False


def object_id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) is not None


def commit(git, sha, expected_parents, *manifest):
    # Only complete OIDs in the disposable repository. Compare the entire
    # tracked tree, modes and file bytes, not just a plausible commit ID.
    if not object_id(sha) or any(not object_id(oid) for oid in expected_parents):
        return False
    expected = {path.encode(): body for group in manifest for path, body in FILES[group].items()}
    try:
        if git("show", "-s", "--format=%P", sha, "--").strip().split() != [s.encode() for s in expected_parents]:
            return False
        entries = git("ls-tree", "-r", "-z", sha).split(b"\0")
        if len(entries) != len(expected) + 1 or entries[-1] != b"":
            return False
        for line in entries[:-1]:
            header, _, path = line.partition(b"\t")
            mode, kind, oid = header.split()
            if (mode != b"100644" or kind != b"blob" or path not in expected
                    or git("cat-file", "blob", oid.decode()) != expected.pop(path)):
                return False
        return not expected
    except (RuntimeError, ValueError):
        return False


def seed(api, origin, owner, ids, handles, source, git_ops):
    root = f"/projects/{ids['project']}"
    for key in FILES:
        row = api(origin, owner, root + "/repository/commits", commit_input(key))
        ledger.hexadecimal(row["id"], 40)
        handles[key] = row["id"]
    ledger.require(len(set(handles.values())) == len(FILES), "reused commit")
    # Locate the one bare repository in this smoke instance matching the
    # newly created main commit. No credential, server endpoint or Git URL needed.
    env = git_ops._environment(source)
    matches = []
    for path in (source.parent / "repos").glob("*.git"):
        ledger.require(path.is_dir() and not path.is_symlink(), "invalid local repository")
        git = partial(git_ops._local, path, env, "--no-replace-objects")
        if git("rev-parse", "--verify", "refs/heads/main").strip() == handles["main"].encode():
            matches.append(git)
    ledger.require(len(matches) == 1, "ambiguous local repository")
    handles["git"] = git = matches[0]
    ledger.require(commit(git, handles["base"], [], "base")
                   and commit(git, handles["old"], [handles["base"]], "base", "old")
                   and commit(git, handles["conflict"], [handles["base"]], "base", "conflict")
                   and commit(git, handles["main"], [handles["base"]], "base", "main")
                   and commit(git, handles["manual"], [handles["main"]], "base", "main", "manual"),
                   "unexpected fixture tree")
    for iid, (branch, head) in enumerate(HEADS.items(), 1):
        row = api(origin, owner, root + "/merge_requests",
                  dict(source_branch=branch, target_branch="main", title=branch))
        ledger.require(common.numeric(row["id"]) and row["iid"] == iid and row["project_id"] == ids["project"]
                       and row["sha"] == handles[head] and row["source_branch"] == branch
                       and row["target_branch"] == "main" and row["state"] == "opened", "unexpected review")
        ids[branch] = row["id"]
    ledger.require(len({ids[k] for k in HEADS}) == len(HEADS), "duplicate review")
    ledger.require(wait(lambda: discover(origin, owner, ids, handles, ["automatic"])), "no automatic review pipeline")


def get(origin, token, ids, path):
    status, hdr, raw = exchange(origin, token, "GET", f"/api/v4/projects/{ids['project']}/" + path, None)
    if status == 200 and hdr.get("content-type", "").split(";")[0] == "application/json":
        try:
            return ledger.decode(raw)
        except (ValueError, RecursionError):
            return None
    return None


def discover(origin, owner, ids, handles, order):
    """Learn only a single additional id from the owner's listing.

    Never bind an ambiguous addition, a replacement or a change to an older
    handle. Verify the list body independently in the scheduled requests.
    """
    rows = get(origin, owner, ids, "merge_requests/2/pipelines?per_page=20")
    if not isinstance(rows, list) or len(rows) != len(order):
        return False
    pairs = []
    for row in rows:
        if not (isinstance(row, dict) and common.numeric(row.get("id")) and common.numeric(row.get("iid"))
                and isinstance(row.get("created_at"), str)):
            return False
        pairs.append((row["id"], row["iid"], row["created_at"]))
    if not all(a[0] > b[0] and a[1] > b[1] for a, b in zip(pairs, pairs[1:])):
        return False
    if pairs[1:] != [handles.get(k) for k in order[1:]]:
        return False
    return handles.setdefault(order[0], pairs[0]) == pairs[0]


def shape(row):
    return (isinstance(row, dict) and common.numeric(row.get("id")) and common.numeric(row.get("project_id"))
            and all(isinstance(row.get(k), str) for k in ("ref", "sha", "status", "created_at", "updated_at", "web_url")))


def pipeline(row, key, ids, handles, base, *, detail=False):
    if not (shape(row) and common.numeric(row.get("iid"))
            and (row["id"], row["iid"], row["created_at"]) == handles.get(key)
            and row["project_id"] == ids["project"] and row["ref"] == "refs/merge-requests/2/head"
            and row["sha"] == handles["manual"] and row["status"] == "manual" and personal.dates(row)
            and row.get("source") == "merge_request_event" and row["web_url"] == f"{base}/{PATH}/-/pipelines/{row['id']}"):
        return False
    return not detail or (personal.actor(row.get("user"), ACTOR[key], ids)
                          and row.get("tag") is False and row.get("archived") is False
                          and row.get("before_sha") == "0" * 40 and isinstance(row.get("detailed_status"), dict)
                          and row["detailed_status"].get("group") == "manual"
                          and all(row.get(k, "") is None for k in ("yaml_errors", "queued_duration", "duration",
                                                                  "finished_at", "started_at", "coverage", "committed_at")))


def review(row, branch, expected, ids, handles):
    return (isinstance(row, dict) and object_id(expected)
            and all(common.numeric(row.get(k)) for k in ("id", "iid", "project_id"))
            and row["id"] == ids[branch] and row["iid"] == list(HEADS).index(branch) + 1
            and row["project_id"] == ids["project"] and row.get("state") == "opened"
            and row.get("source_branch") == branch and row.get("target_branch") == "main"
            and row.get("sha") == expected
            and row.get("merge_error", "") == (REBASE_ERROR if branch == "conflict" else None)
            and row.get("rebase_in_progress") is False and row.get("merge_when_pipeline_succeeds") is False
            and row.get("diff_refs") == dict(base_sha=handles["base"] if expected in (handles["old"], handles["conflict"]) else handles["main"],
                                              start_sha=handles["main"], head_sha=expected))


def conflicted(origin, owner, ids, handles):
    row = get(origin, owner, ids, "merge_requests/3?include_rebase_in_progress=true")
    return (isinstance(row, dict) and row.get("rebase_in_progress") is False
            and row.get("sha") == handles["conflict"] and row.get("id") == ids["conflict"]
            and isinstance(row.get("merge_error"), str) and bool(row["merge_error"]))


def rebased(origin, owner, ids, handles):
    row = get(origin, owner, ids, "merge_requests/1?include_rebase_in_progress=true")
    head = row.get("sha") if isinstance(row, dict) else None
    if (head != handles["old"] and review(row, "topic", head, ids, handles)
            and commit(handles["git"], head, [handles["main"]], "base", "main", "old")):
        return handles.setdefault("new", head) == head
    return False


def valid(req, raw, ids, handles, base):
    if req["step"] == "async":
        return raw == b"", None
    name = req["name"]
    if name == "raw_diffs" and "error" not in req:
        head = handles.get(req["head"])
        anchor = handles["base"] if req["head"] == "old" else handles["main"]
        shape_ok = (raw.startswith(b"diff --git a/data.bin b/data.bin\n")
                    and b"Binary files /dev/null and b/data.bin differ\n" in raw
                    and b"diff --git a/review.txt b/review.txt\n" in raw)
        return (object_id(head) and shape_ok and raw == handles["git"](*DIFF, anchor, head, "--")), shape_ok
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if req["expected"] == 200 else None
    if "error" in req:
        return ledger.encode(row) == ledger.encode(req["error"]), None
    if name == "rebase":
        return isinstance(row, dict) and set(row) == {"rebase_in_progress"} and row["rebase_in_progress"] is True, None
    if name == "merge_ref":
        shaped = isinstance(row, dict) and set(row) == {"commit_id"} and object_id(row["commit_id"])
        return (shaped and commit(handles["git"], row["commit_id"], [handles["main"], handles.get(req["head"])],
                                  "base", "main", "old")), shaped
    if name == "create":
        return pipeline(row, "sync", ids, handles, base, detail=True), shape(row)
    start = (req["page"] - 1) * req["per_page"]
    keys = req["visible"][start:start + req["per_page"]]
    return (isinstance(row, list) and len(row) == len(keys)
            and all(pipeline(r, k, ids, handles, base) for r, k in zip(row, keys)),
            isinstance(row, list) and all(shape(r) for r in row))


def checkpoint(req):
    return (req["name"] in ("rebase", "create")
            or req["step"] in ("rebased", "diverged", "automatic", "all", "conflict"))


def alternate(origin, owner, req, ids, handles):
    if req["name"] in ("create", "pipelines"):
        order = req["visible"]
        if not discover(origin, owner, ids, handles, order):
            return False, None
        row = get(origin, owner, ids, "merge_requests/2?include_rebase_in_progress=true")
        details = [get(origin, owner, ids, f"pipelines/{handles[key][0]}") for key in order]
        return (review(row, "manual", handles["manual"], ids, handles)
                and pipeline(row.get("head_pipeline"), order[0], ids, handles, origin.base)
                and all(pipeline(r, k, ids, handles, origin.base, detail=True) for r, k in zip(details, order)),
                ledger.digest(ledger.encode([row, details])))
    if req["step"] == "conflict":
        row = get(origin, owner, ids, "merge_requests/3?include_rebase_in_progress=true")
        return (review(row, "conflict", handles["conflict"], ids, handles)
                and row.get("has_conflicts") is True, ledger.digest(ledger.encode(row)))
    row = get(origin, owner, ids, "merge_requests/1?include_rebase_in_progress=true")
    isolated = get(origin, owner, ids, "merge_requests/1/pipelines")
    return (review(row, "topic", handles.get(req["head"]), ids, handles)
            and isolated == [] and row.get("head_pipeline", "") is None,
            ledger.digest(ledger.encode([row, isolated])))


def project(req, status, media, headers, body, schema_ok, refs_ok, alternate_ok, settled_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    for name, value in (("refs", refs_ok), ("alternate", alternate_ok)):
        ledger.require(type(value) is bool if checkpoint(req) else value is None, "invalid action readback")
        if value is False:
            row["differences"].append(name)
    ledger.require(type(settled_ok) is bool if req["expected"] == 202 else settled_ok is None,
                   "invalid asynchronous result")
    if settled_ok is False:
        row["differences"].append("settled")
    return dict(row, refs_ok=refs_ok, alternate_ok=alternate_ok, settled_ok=settled_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles, read_refs):
    rows, snapshots = [], []
    reloaded = "started" in handles
    handles["started"] = True
    owner = credentials["owner"]
    for req in requests(reloaded):
        method, path, data = target(req, ids)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, data)
        settled = None
        if req["step"] == "submit":
            settled = wait(lambda: rebased(origin, owner, ids, handles))
        elif req["name"] == "rebase" and req["step"] == "conflict":
            settled = wait(lambda: conflicted(origin, owner, ids, handles))
        elif req["step"] == "async":
            settled = wait(lambda: discover(origin, owner, ids, handles, req["visible"]))
        elif req["step"] == "sync":
            discover(origin, owner, ids, handles, req["visible"])
        body, shape_ok = valid(req, raw, ids, handles, origin.base)
        matched = observed = other = detail = None
        if checkpoint(req):
            wanted = {"refs/heads/main": handles["main"], "refs/heads/topic": handles.get(req["head"]),
                      "refs/heads/manual": handles["manual"], "refs/heads/conflict": handles["conflict"]}
            matched, observed = refs.observe(read_refs, wanted)
            other, detail = alternate(origin, owner, req, ids, handles)
        params = dict(merge_request_iid=str(req["iid"]))
        fields = pages.resource_pagination(dict(req, kind="project", query=params), headers, origin.base, path,
                                           dict(project=parents.project_key(req, ids)))
        media = headers.get("content-type", "").split(";")[0]
        expected = "text/plain" if req["name"] == "raw_diffs" and req["expected"] == 200 else "application/json"
        rows.append(project(req, status, media == ("" if req["step"] == "async" else expected),
                            fields, body, shape_ok if status == req["expected"] else None, matched, other, settled))
        snapshots.append([status, headers, ledger.digest(raw), observed, detail])
    return rows, snapshots[-len(list(requests(True))):]
