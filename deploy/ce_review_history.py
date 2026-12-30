"""Compare rewritten same-project and fork merge requests on disposable CE."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import quote

from ce_lab import require, run
import ce_review_control as control

VERSION_INVENTORY = Path(__file__).resolve().parents[1] / "scripts/export-review-versions.sql"
VERSIONS = Path(__file__).resolve().parents[1] / "scripts/export-review-diffs.sql"
SOURCE = "review-source"
FILE = "review.txt"
MESSAGES = ("First change", "Rewritten change")
COMMENTS = ("Check the rewritten line", "Checked the rewritten line")
CLOSURE = b"""
SELECT json_build_object(
    'id',e.id,'merge_request_id',e.merge_request_id,'issue_id',e.issue_id,'user_id',e.user_id,
    'created_at',e.created_at::timestamptz,'state',CASE WHEN e.state=2 THEN 'closed' END,
    'metrics_project_id',m.target_project_id,'latest_closed_by_id',m.latest_closed_by_id,
    'latest_closed_at',m.latest_closed_at::timestamptz,'merged_at',m.merged_at::timestamptz,
    'source_commit',e.source_commit,'source_merge_request_id',e.source_merge_request_id,
    'close_after_error_tracking_resolve',e.close_after_error_tracking_resolve,
    'close_auto_resolve_prometheus_alert',e.close_auto_resolve_prometheus_alert)
FROM resource_state_events e
LEFT JOIN merge_request_metrics m ON m.merge_request_id=e.merge_request_id
WHERE e.merge_request_id=:'review_id'::bigint ORDER BY e.id;
"""
APPROVAL = b"""
SELECT json_build_object(
    'project_id',a.project_id,'merge_request_id',a.merge_request_id,'user_id',a.user_id,
    'created_at',a.created_at::timestamptz,'patch_id_sha',encode(a.patch_id_sha,'hex'))
FROM approvals a WHERE a.merge_request_id=:'review_id'::bigint;
"""


def milliseconds(value, *, sql_utc=False):
    require(isinstance(value, str))
    date = datetime.fromisoformat(value)
    if sql_utc and date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    require(date.tzinfo is not None)
    # Match CE REST precision while retaining the SQL timestamps for import.
    return date.replace(microsecond=date.microsecond // 1000 * 1000)


def check_denied(paths, status):
    # The tagged case also checks the thread's note list, both notes and approval.
    require(len(set(paths)) == len(paths) and (len(paths) == 6 or
            (len(paths) == 10 and paths[6] == paths[5] + "/notes" and paths[-1] == paths[0] + "/approvals")))
    for path in paths:
        require(status(path) in (401, 403, 404))


def check_approval(row, vote, status, admin, reviewer):
    latest = row["inline_diffs"][-1]
    approved, = status["approved_by"]
    require(vote["project_id"] == row["target_project_id"] and vote["merge_request_id"] == row["id"]
            and vote["user_id"] == approved["user"]["id"] == admin
            and vote["patch_id_sha"] and vote["patch_id_sha"] == latest["patch_id_sha"]
            and status["approved"] is True and status["user_has_approved"] is reviewer)
    require(milliseconds(latest["created_at"]) <= milliseconds(vote["created_at"])
            == milliseconds(approved["approved_at"]))


def push(git, checkout, base, index, previous="", *, stacked=False):
    """Both proposals start at the initial target. Only replace our own first push."""
    git("switch", "-C", SOURCE, base)
    messages = ["Prepare rewrite", MESSAGES[index]] if stacked else [MESSAGES[index]]
    for message in messages:
        (checkout / FILE).write_text(message + "\n")
        git("add", FILE)
        git("commit", "-m", message)
    head = git("rev-parse", "HEAD")
    ref = "refs/heads/" + SOURCE
    git("push", f"--force-with-lease={ref}:{previous}", "origin", f"HEAD:{ref}")
    return head


def pushed_commits(git, base, head, author, *, stacked=False):
    """Read this linear proposal in the same newest-first order as CE."""
    ids = git("rev-list", f"{base}..{head}").splitlines()
    require(len(ids) == (2 if stacked else 1) and ids[0] == head)
    commits = []
    for sha, parent in zip(ids, ids[1:] + [base], strict=True):
        actual, title, name, authored, committed = git("show", "-s", "--format=%P%n%s%n%an%n%aI%n%cI", sha).splitlines()
        require(actual == parent and name == author)
        commits.append({"id": sha, "parent_ids": [parent], "title": title, "author_name": name,
                        "authored_date": authored, "committed_date": committed})
    return commits


def verify_target(directory, run_git, origin, target, base, heads, *, source, retained, review_line, inventory,
                  stored_externally=False):
    """Check the upstream after deletion, even when the proposal came from a fork."""
    sys.path.insert(0, str(VERSION_INVENTORY.parent))
    try:
        import check_review_heads
    finally:
        sys.path.pop(0)

    # Compare the original SQL row with the approved refs, before export.
    expected_versions = json.loads(inventory, object_pairs_hook=check_review_heads.unique)
    project = target["id"]
    checks, forks, reviews = check_review_heads.read_versions(
        project, [review_line], expected_versions, stored_externally=stored_externally)
    review, = reviews.values()
    require(review["diff_notes"] == 2 and review["diff_threads"] == 1
            and len(checks) == 2 and not (retained and forks))
    require([item["source_project_id"] for item in forks] == ([] if source == project else [source]))
    remote = origin + "/" + target["path_with_namespace"] + ".git"
    branch = target["default_branch"]
    refs = {"refs/heads/" + branch: base}
    if retained:
        refs.update({"refs/tags/" + tag: head for tag, head in zip(control.TAGS, heads, strict=True)})
        refspecs = [f"{ref}:{ref}" for ref in refs]
    else:
        # Reject any extra branch or tag, including ones added since the REST read.
        refspecs = ["refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
    expected = sorted(f"{sha} {ref}" for ref, sha in refs.items())
    with tempfile.TemporaryDirectory(dir=directory) as repo:
        run_git(repo, "init", "--bare", "--initial-branch=" + branch)
        run_git(repo, "fetch", "--no-tags", "--no-write-fetch-head", remote, *refspecs)
        require(sorted(run_git(repo, "show-ref").splitlines()) == expected)
        run_git(repo, "fsck", "--strict", "--full")
        missing, mismatches = check_review_heads.check_commits(Path(repo), checks)
        require(not mismatches)
        expected_missing = [] if retained else [
            dict(identity, field="head_commit_sha", sha=head)
            for (identity, _), head in zip(checks, heads, strict=True)]
        require(missing == expected_missing)
        bundle = directory / "review.bundle"
        run_git(repo, "bundle", "create", bundle, *refs)
        require(sorted(run_git(repo, "bundle", "list-heads", bundle).splitlines()) == expected)
        return missing


def check_remaining_refs(branches, tags, target, base, *, retained=None):
    """Only the separate positive control may have tags after branch deletion."""
    require(isinstance(branches, list) and len(branches) == 1)
    if retained is None:
        require(tags == [])
    else:
        control.check_tags(tags, retained)
    require(branches[0]["name"] == target and branches[0]["commit"]["id"] == base)


def check_versions(row, versions, details, base, heads, pushed, *, stored_externally=False):
    """Match the two CE version endpoints to the regular SQL versions and the Git pushes."""
    first, last = row["inline_diff_ids"]
    require(0 < first < last == row["latest_merge_request_diff_id"])
    require([item["id"] for item in row["inline_diffs"]] == [first, last]
            and [item["id"] for item in versions] == [last, first])
    require(len(heads) == 2 and len({base, *heads}) == 3 and row["source_branch_sha"] == heads[1]
            and row["target_branch_sha"] == base and all(re.fullmatch("[a-f0-9]{40}", sha) for sha in [base, *heads]))
    previous = milliseconds(row["created_at"])
    for saved, summary, detail, head, message, commits in zip(
            row["inline_diffs"], reversed(versions), reversed(details), heads, MESSAGES, pushed, strict=True):
        require(saved["project_id"] == row["target_project_id"] and saved["merge_request_id"] == row["id"]
                and control.matches_id(saved["diff_type"], 1) and saved["stored_externally"] is stored_externally
                and saved["state"] == "collected" and saved["real_size"] == "1"
                and control.matches_id(saved["files_count"], 1)
                and control.matches_id(saved["commits_count"], len(commits))
                and saved["base_commit_sha"] == saved["start_commit_sha"] == base
                and saved["head_commit_sha"] == head == commits[0]["id"]
                and saved["commits"] == [commit["id"] for commit in commits]
                and re.fullmatch("[a-f0-9]{64}", saved["patch_id_sha"]))
        for key in ("id", "merge_request_id", "state", "real_size", "base_commit_sha",
                    "start_commit_sha", "head_commit_sha", "patch_id_sha"):
            require(summary[key] == saved[key])
        require(previous <= milliseconds(saved["created_at"]) == milliseconds(summary["created_at"]))
        previous = milliseconds(saved["created_at"])
        require({k: v for k, v in detail.items() if k not in ("diffs", "commits")} == summary
                and control.same_payload(detail["diffs"], saved["files"]))
        file, = saved["files"]
        require(file["new_file"] is True and file["new_path"] == FILE
                and file["diff"] == f"@@ -0,0 +1 @@\n+{message}\n" and commits[0]["title"] == message)
        control.check_commits(detail, commits)
    require(versions[0]["patch_id_sha"] != versions[1]["patch_id_sha"])


def check_closure(row, review, created, events, saved_events, project, actor, admin, *, source=None):
    """The diff export only labels open merge requests. Verify a manual close separately."""
    for key in ("id", "iid", "source_project_id", "target_project_id", "source_branch", "target_branch", "title"):
        require(row[key] == review[key] == created[key])
    require(created["state"] == "opened" and review["state"] == "closed" and row["state_id"] == 2
            and created["project_id"] == review["project_id"] == row["target_project_id"] == project
            and row["source_project_id"] == (project if source is None else source)
            and row["source_branch"] == SOURCE and row["source_branch"] != row["target_branch"]
            and created["author"]["id"] == review["author"]["id"] == row["author_id"] == actor
            and actor != admin and review["closed_by"]["id"] == admin)
    for key in ("created_at", "updated_at"):
        require(milliseconds(row[key]) == milliseconds(review[key]))
    latest = row["inline_diffs"][-1]
    version_time = milliseconds(latest["created_at"])
    require(milliseconds(created["created_at"]) == milliseconds(row["created_at"])
            <= version_time <= milliseconds(review["closed_at"]))
    require(review["sha"] == latest["head_commit_sha"])
    for ref in ("base", "head", "start"):
        require(review["diff_refs"][ref + "_sha"] == latest[ref + "_commit_sha"])
    event, = events
    saved, = saved_events
    # MergeRequestBasic reads the latest closure from metrics, not the state event.
    require(saved["metrics_project_id"] == project and saved["merged_at"] is None
            and saved["latest_closed_by_id"] == admin
            and milliseconds(saved["latest_closed_at"]) == milliseconds(review["closed_at"]))
    require(saved["merge_request_id"] == event["resource_id"] == row["id"] and saved["issue_id"] is None
            and event["resource_type"] == "MergeRequest" and saved["state"] == event["state"] == "closed"
            and saved["user_id"] == event["user"]["id"] == admin and saved["id"] == event["id"] > 0
            and version_time <= milliseconds(saved["created_at"]) == milliseconds(event["created_at"])
            and saved["close_after_error_tracking_resolve"] is False
            and saved["close_auto_resolve_prometheus_alert"] is False)
    for key in ("source_commit", "source_merge_request_id"):
        require(saved[key] is None and event[key] is None)


def line_position(base, head):
    return dict(base_sha=base, start_sha=base, head_sha=head, position_type="text",
                old_path=FILE, new_path=FILE, new_line=1)


def resolve_line(owner, peer, path, base, head):
    proposal = {"body": COMMENTS[0], "position": line_position(base, head)}
    discussion = owner(path + "/discussions", "POST", proposal, 201)
    require(re.fullmatch("[a-f0-9]{40}", discussion["id"]) and discussion["resolved"] is False)
    first, = discussion["notes"]
    endpoint = path + "/discussions/" + discussion["id"]
    reply = peer(endpoint + "/notes", "POST", {"body": COMMENTS[1]}, 201)
    require(type(first["id"]) is int and type(reply["id"]) is int and 0 < first["id"] < reply["id"])
    resolved = owner(endpoint, "PUT", {"resolved": True})
    require(resolved["id"] == discussion["id"] and resolved["resolved"] is True)
    return endpoint, [first["id"], reply["id"]]


def check_thread(row, thread, created, actor, admin):
    """Match the two CE readers against the original thread and the SQL version."""
    endpoint, ids = created
    require(thread["id"] == endpoint.rsplit("/", 1)[1] and thread["individual_note"] is False
            and thread["resolvable"] is True and thread["resolved"] is True)
    latest = row["inline_diffs"][-1]
    expected = line_position(latest["base_commit_sha"], latest["head_commit_sha"])
    require(latest["start_commit_sha"] == expected["start_sha"])
    previous = milliseconds(latest["created_at"])
    for saved, note, number, author, body in zip(row["notes"], thread["notes"], ids,
                                                 (admin, actor), COMMENTS, strict=True):
        require(control.matches_id(saved["id"], number) and control.matches_id(note["id"], number)
                and saved["discussion_id"] == thread["id"]
                and saved["project_id"] == note["project_id"] == row["target_project_id"]
                and saved["noteable_id"] == note["noteable_id"] == row["id"] and note["noteable_iid"] == row["iid"]
                and saved["noteable_type"] == note["noteable_type"] == "MergeRequest"
                and saved["type"] == note["type"] == "DiffNote" and saved["system"] is note["system"] is False
                and saved["author_id"] == note["author"]["id"] == author and saved["note"] == note["body"] == body
                and note["resolvable"] is True and note["resolved"] is True
                and saved["resolved_by_id"] == note["resolved_by"]["id"] == admin)
        # CE leaves these two SQL flags nullable on ordinary, manually resolved notes.
        require(saved["resolved_by_push"] is None or saved["resolved_by_push"] is False)
        require((saved["confidential"] is None or saved["confidential"] is False)
                and saved["internal"] is note["internal"] is note["confidential"] is False)
        # Compare opaque CE position columns without loading Ruby YAML. REST
        # supplies the structured coordinates checked against the rewritten diff.
        position = saved.get("position")
        require(isinstance(position, str) and position.strip() and position == saved.get("original_position"))
        require(control.same_payload({key: note["position"].get(key) for key in expected}, expected)
                and note["position"].get("old_line") is None and note["position"].get("line_range") is None)
        require(previous <= milliseconds(saved["created_at"]) == milliseconds(note["created_at"]))
        previous = milliseconds(saved["created_at"])
        # to_jsonb preserves the zone-less resolution timestamp. The SQL snapshot runs in UTC.
        require(previous <= milliseconds(saved["resolved_at"], sql_utc=True) == milliseconds(note["resolved_at"])
                <= milliseconds(saved["updated_at"]) == milliseconds(note["updated_at"]))


def fork_source(peer, parent, base, wait_for):
    """Fork only once. Wait for CE to copy the default branch before cloning it."""
    created = peer(f"/projects/{parent['id']}/fork", "POST", {"visibility": "private"}, 201)
    require(type(created["id"]) is int and created["id"] > 0 and created["id"] != parent["id"])
    scope = f"/projects/{created['id']}"

    def ready():
        project = peer(scope)
        require(project["id"] == created["id"] and project["visibility"] == "private"
                and project["path_with_namespace"] == "rollbackpeer/source-second")
        if project["import_status"] in ("scheduled", "started", "created", "deferred"):
            return None
        require(project["import_status"] in ("finished", "none"))
        if project["empty_repo"]:
            return None
        require(project["forked_from_project"]["id"] == parent["id"]
                and project["default_branch"] == parent["default_branch"])
        branch = peer(scope + "/repository/branches/" + quote(project["default_branch"], safe=""))
        require(branch["commit"]["id"] == base)
        return project

    return wait_for(ready, "private fork of the second project")


def create_review(peer, source_path, head, proposal, wait_for, *, retained):
    """CE checks branch existence separately from looking up the pushed commit."""
    require(proposal["source_branch"] == SOURCE and isinstance(head, str)
            and re.fullmatch("[a-f0-9]{40}", head) and head != "0" * 40)
    branch = source_path + "/repository/branches/" + SOURCE

    def visible():
        try:
            peer(branch, "HEAD", expected=204)
        except AssertionError as error:
            # wire reports HTTP failures as (method, path, status, expected).
            if error.args != (("HEAD", branch, 404, 204),):
                raise
            return False
        return True

    wait_for(visible, "CE review source branch", timeout=30)
    current = peer(branch)
    require(current["name"] == SOURCE and current["commit"]["id"] == head)
    path = source_path + "/merge_requests"
    try:
        return peer(path, "POST", proposal, 201)
    except AssertionError as error:
        match error.args:
            case (("POST", endpoint, status, 201),) if endpoint == path and type(status) is int and 100 <= status <= 599:
                role = "retained" if retained else "fork" if "target_project_id" in proposal else "local"
                print(json.dumps({"stage": "ce.review_create", "role": role, "status": status}), flush=True)
        raise


def capture(directory, private, owner, peer, sql, project, actor, admin, *, fork=False, retained=False,
            read_external=None):
    from ci_migration_drain import smoke, wait_for

    origin = private["FORGE_TEST_CE_URL"]
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", origin))
    scope = f"/projects/{project}"
    require(not (fork and retained) and (read_external is None or retained))
    name = control.PROJECT if retained else ("source-second" if fork else "source-first")
    project_info = owner(scope)
    require(project_info["id"] == project and project_info["visibility"] == "private"
            and project_info["path_with_namespace"] == "root/" + name)
    target = project_info["default_branch"]
    require(not retained or target == "main")
    branches = scope + "/repository/branches/"
    base = owner(branches + quote(target, safe=""))["commit"]["id"]
    require(re.fullmatch("[a-f0-9]{40}", base) and owner(scope + f"/members/{actor}")["access_level"] == 30)
    user = peer("/user")
    require(user["id"] == actor and user["username"] == "rollbackpeer")
    author = user["name"]
    source = fork_source(peer, project_info, base, wait_for) if fork else project_info
    source_path = f"/projects/{source['id']}"
    source_branch = source_path + "/repository/branches/" + SOURCE

    remote = origin + "/" + source["path_with_namespace"] + ".git"

    def run_git(cwd, *args):
        env = dict(PATH=private["PATH"], HOME=str(cwd), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_TERMINAL_PROMPT="0", NO_PROXY="*", no_proxy="*", GIT_AUTHOR_NAME=author,
                   GIT_COMMITTER_NAME=author, GIT_AUTHOR_EMAIL="rollbackpeer@example.invalid",
                   GIT_COMMITTER_EMAIL="rollbackpeer@example.invalid")
        auth = smoke.auth("rollbackpeer", private["QA_PEER_TOKEN"]) if args[0] in ("clone", "push", "fetch") else None
        return smoke.git(env, "-c", "http.followRedirects=false", *args, credentials=auth,
                         cwd=cwd).stdout.decode().strip()

    with tempfile.TemporaryDirectory(dir=directory) as work:
        checkout = Path(work) / "clone"
        run_git(work, "clone", remote, checkout)

        def git(*args):
            return run_git(checkout, *args)

        require(git("rev-parse", "HEAD") == base)
        first = push(git, checkout, base, 0)
        proposal = {"title": "Rewritten proposal", "source_branch": SOURCE, "target_branch": target}
        if fork:
            proposal["target_project_id"] = project
        created = create_review(peer, source_path, first, proposal, wait_for, retained=retained)
        require(created["source_project_id"] == source["id"] and created["target_project_id"] == project
                and created["project_id"] == project)
        path = scope + f"/merge_requests/{created['iid']}"
        versions = path + "/versions"

        def collected(count, head):
            items = owner(versions)
            require(len(items) <= count)
            if (len(items) == count and items[0]["state"] == "collected"
                    and items[0]["head_commit_sha"] == head and items[0]["patch_id_sha"]):
                return items
            return None

        initial, = wait_for(lambda: collected(1, first), "first CE version")
        initial_detail = owner(versions + f"/{initial['id']}")
        if retained:
            owner(scope + "/repository/tags", "POST", {"tag_name": control.TAGS[0], "ref": first}, 201)
        last = push(git, checkout, base, 1, first, stacked=retained)
        listing = wait_for(lambda: collected(2, last), "rewritten CE version")
        require(listing[1] == initial and peer(source_branch)["commit"]["id"] == last)
        heads = [first, last]
        if retained:
            owner(scope + "/repository/tags", "POST", {"tag_name": control.TAGS[1], "ref": last}, 201)
        details = [owner(versions + f"/{item['id']}") for item in listing]
        require(details[1] == initial_detail)
        pushed = [pushed_commits(git, base, first, author),
                  pushed_commits(git, base, last, author, stacked=retained)]

    thread = resolve_line(owner, peer, path, base, last)
    if retained:
        owner(path + "/approve", "POST", {"sha": last}, 201)
    require(owner(path, "PUT", {"state_event": "close"})["state"] == "closed")
    remove = peer if fork else owner
    remove(source_branch, "DELETE", expected=204)
    remove(source_branch, expected=404, raw=True)
    if fork:
        check_remaining_refs(peer(source_path + "/repository/branches?per_page=100"),
                             peer(source_path + "/repository/tags?per_page=100"), target, base)
    require(owner(branches + quote(target, safe=""))["commit"]["id"] == base)
    check_remaining_refs(owner(scope + "/repository/branches?per_page=100"),
                         owner(scope + "/repository/tags?per_page=100"), target, base,
                         retained=heads if retained else None)
    events = path + "/resource_state_events"
    closure, = wait_for(lambda: owner(events), "manual CE review closure")
    # Each fixture project has one incoming review. Check its complete source
    # inventory separately from the export used to populate the target.
    inventory = run(*sql, "-v", f"project_id={project}", data=VERSION_INVENTORY.read_bytes())
    require(json.loads(inventory) == control.inventory(f"{created['id']}:{entry['id']}" for entry in listing))
    snapshot = run(*sql, "-v", f"project_id={project}", "-v", f"review_id={created['id']}",
                   data=b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL TIME ZONE 'UTC';\n"
                        + VERSIONS.read_bytes() + b"\n" + CLOSURE + (APPROVAL if retained else b"") + b"COMMIT;\n")
    lines = snapshot.removesuffix("\n").split("\n")
    row, event, *approvals = map(json.loads, lines)
    require(row["target_branch"] == target and len(approvals) == int(retained))
    endpoints = [versions + f"/{item['id']}" for item in listing]
    paths = [path, events, versions, *endpoints, thread[0]]
    if retained:
        note_paths = control.thread_note_paths(*thread)
        paths.extend(note_paths)
        paths.append(path + "/approvals")
        require(milliseconds(approvals[0]["created_at"]) <= milliseconds(event["latest_closed_at"]))
    for api in (owner, peer):
        check_closure(row, api(path), created, api(events), [event], project, actor, admin, source=source["id"])
        discussion = api(thread[0])
        check_thread(row, discussion, thread, actor, admin)
        if retained:
            control.check_thread_notes(api, note_paths, discussion["notes"])
            check_approval(row, approvals[0], api(paths[-1]), admin, api is owner)
        require(api(versions) == listing and [api(endpoint) for endpoint in endpoints] == details)
    if read_external is not None:
        read_external(row, details)
    check_versions(row, listing, details, base, heads, pushed, stored_externally=read_external is not None)
    if not retained:
        directory /= "blocked-fork" if fork else "blocked-local"
        directory.mkdir(mode=0o700)
    missing = verify_target(directory, run_git, origin, project_info, base, heads, source=source["id"],
                            retained=retained, review_line=lines[0], inventory=inventory,
                            stored_externally=read_external is not None)
    control.save_versions(directory, listing)
    # Pin authenticated CE users and REST creation IDs independently of the prepared import.
    captured = dict(project=project, review=created["id"], iid=created["iid"], author=actor, reviewer=admin,
                    event=closure["id"], discussion=thread[0].rsplit("/", 1)[1], notes=thread[1])
    record = control.prepare(row, event, discussion, fork_source=source["id"] if fork else None)
    if retained:
        record["approvals"] = approvals
        commits = [control.version_commits(version) for version in reversed(details)]
        (directory / "review-commits.json").write_text(json.dumps(commits))
    else:
        captured.update(source=source["id"], missing=missing)
    (directory / "review-identities.json").write_text(json.dumps(captured))
    (directory / "review.ndjson").write_text(json.dumps(record) + "\n")
    return row["id"], row["iid"], paths
