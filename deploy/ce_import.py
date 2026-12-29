"""Capture only a disposable CE fixture and replay it on a fresh native cluster."""
from datetime import datetime
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import traceback
from urllib.parse import quote

from ce_lab import VERSION, disposable, require, run
from ce_review_history import capture as capture_review, check_denied, milliseconds
import ce_review_control as control
import ce_review_blockers as blockers

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "target/debug/forge-server"
CASE = "import_accounts::imports_account_snapshot_membership_and_restored_git_access"
MARKERS = ("package-negative", "active", "active-restored", "blocked", "stale-replay", "restored",
           "issue-planning", "issue-discussions", "commit-closure", "restored-replay")
ACCOUNT_PASS = {
    "PASS: CE profile import, collision rollback, concurrent replay, explicit identity claim, membership and restored Git",
    "PASS: Account import, username and email collision rollback, concurrent replay, explicit identity claim, membership and restored Git",
}

# Only two synthetic issue histories are selected. SQL also carries the
# automatic closure flags absent from the REST state event response.
HISTORY = b"""
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SELECT json_build_object(
    'id',i.id,'iid',i.iid,'project_id',i.project_id,'author_id',i.author_id,'title',i.title,
    'created_at',i.created_at::timestamptz,'updated_at',i.updated_at::timestamptz,
    'confidential',i.confidential,'state',CASE WHEN i.state_id=2 THEN 'closed' END,
    'closed_at',i.closed_at::timestamptz,'closed_by_id',to_jsonb(i)->'closed_by_id',
    'milestone_id',i.milestone_id,'milestone',(SELECT json_build_object(
        'id',m.id,'iid',m.iid,'project_id',m.project_id,'group_id',m.group_id,
        'title',m.title,'description',m.description,'state',m.state,'start_date',m.start_date,'due_date',m.due_date,
        'created_at',m.created_at::timestamptz,'updated_at',m.updated_at::timestamptz)
        FROM milestones m WHERE m.id=i.milestone_id),
    'label_links',coalesce((SELECT json_agg(json_build_object(
        'label_id',x.label_id,'target_id',x.target_id,'target_type',x.target_type,
        'label',json_build_object('id',l.id,'project_id',l.project_id,'group_id',l.group_id,'type',l.type,
            'title',l.title,'color',l.color,'description',l.description,'archived',l.archived)) ORDER BY x.id)
        FROM label_links x LEFT JOIN labels l ON l.id=x.label_id
        WHERE x.target_type='Issue' AND x.target_id=i.id),'[]'::json),
    'notes',(SELECT json_agg(json_build_object(
        'id',n.id,'project_id',n.project_id,'noteable_id',n.noteable_id,'noteable_type',n.noteable_type,
        'author_id',n.author_id,'note',n.note,'system',n.system,'internal',n.internal,'discussion_id',n.discussion_id,
        'created_at',n.created_at::timestamptz,'updated_at',n.updated_at::timestamptz) ORDER BY n.id)
        FROM notes n WHERE n.project_id=i.project_id AND n.noteable_type='Issue'
        AND n.noteable_id=i.id AND NOT n.system),
    'resource_state_events',(SELECT json_agg(to_jsonb(e) || jsonb_build_object(
        'created_at',e.created_at::timestamptz,'state',CASE WHEN e.state=2 THEN 'closed' END) ORDER BY e.id)
        FROM resource_state_events e WHERE e.issue_id=i.id))
FROM issues i WHERE i.project_id IN (:'first'::bigint, :'second'::bigint) ORDER BY i.project_id,i.id;
COMMIT;
"""


def stage(name, count):
    print(json.dumps({"stage": name, "confirmed": count}), flush=True)


def identities(active, blocked, actor):
    for row, state in ((active, "active"), (blocked, "blocked")):
        require(row["id"] == actor and row["username"] == "rollbackpeer" and row["state"] == state
                and row["external"] is False and row["user_type"] == 0 and row["verified_primary_email"] is None)


def issue_pair(rows, actor, admin, closing_commit):
    require(len(rows) == 2 and rows[0]["iid"] == rows[1]["iid"] > 0)
    require(actor != admin and isinstance(closing_commit, str)
            and re.fullmatch("[a-f0-9]{40}", closing_commit) and closing_commit != "0" * 40)
    for key in ("project_id", "id", "title"):
        require(rows[0][key] != rows[1][key])
    for row, closer, origin in ((rows[0], actor, None), (rows[1], admin, closing_commit)):
        require(row["confidential"] is True and row["author_id"] == actor
                and row["closed_by_id"] == closer and row["state"] == "closed")
        note, = row["notes"]
        event, = row["resource_state_events"]
        require(note["author_id"] == closer and note["internal"] is True and note["system"] is False
                and note["noteable_id"] == row["id"] and note["project_id"] == row["project_id"])
        if origin is not None:
            require(datetime.fromisoformat(note["created_at"]) == datetime.fromisoformat(event["created_at"]))
        require(event["user_id"] == closer and event["state"] == "closed" and event["issue_id"] == row["id"]
                and event["source_commit"] == origin and event["source_merge_request_id"] is None
                and event["close_after_error_tracking_resolve"] is False
                and event["close_auto_resolve_prometheus_alert"] is False)
    require(rows[0]["notes"][0]["discussion_id"] != rows[1]["notes"][0]["discussion_id"])
    for relation in ("notes", "resource_state_events"):
        require(rows[0][relation][0]["id"] != rows[1][relation][0]["id"])


def check_planning(row, issue, label):
    link, = row["label_links"]
    saved = link["label"]
    require(link["target_type"] == "Issue" and link["target_id"] == row["id"]
            and link["label_id"] == saved["id"] == label["id"] and saved["type"] == "ProjectLabel"
            and saved["project_id"] == row["project_id"] and saved["group_id"] is None
            and saved["title"] == label["name"] and issue["labels"] == [label["name"]])
    for key in ("color", "description", "archived"):
        require(saved[key] == label[key])
    milestone = row["milestone"]
    require(milestone["project_id"] == row["project_id"] and milestone["group_id"] is None
            and row["milestone_id"] == milestone["id"])
    for key in ("id", "iid", "project_id", "title", "description", "state", "start_date", "due_date"):
        require(milestone[key] == issue["milestone"][key])
    for key in ("created_at", "updated_at"):
        require(milliseconds(milestone[key]) == milliseconds(issue["milestone"][key]))


def check_history(row, issue, note, events):
    """Bind the CE snapshot to independently read REST records before import."""
    for key in ("project_id", "id", "iid", "title", "state"):
        require(row[key] == issue[key])
    require(issue["confidential"] is row["confidential"] and issue["author"]["id"] == row["author_id"]
            and issue["closed_by"]["id"] == row["closed_by_id"])
    saved_note, = row["notes"]
    for key in ("project_id", "id", "noteable_id", "noteable_type"):
        require(saved_note[key] == note[key])
    require(note["noteable_type"] == "Issue" and note["noteable_iid"] == row["iid"]
            and note["author"]["id"] == saved_note["author_id"] and note["body"] == saved_note["note"]
            and note["internal"] is saved_note["internal"] and note["system"] is saved_note["system"])
    saved_event, = row["resource_state_events"]
    event, = events
    require(event["resource_type"] == "Issue" and event["resource_id"] == saved_event["issue_id"]
            and event["user"]["id"] == saved_event["user_id"])
    for key in ("id", "state", "source_commit", "source_merge_request_id"):
        require(event[key] == saved_event[key])
    for saved, observed, dates in (
        (row, issue, ("created_at", "updated_at", "closed_at")),
        (saved_note, note, ("created_at", "updated_at")),
        (saved_event, event, ("created_at",)),
    ):
        for key in dates:
            require(milliseconds(saved[key]) == milliseconds(observed[key]))


def check_note(item, note):
    require(item["author"]["id"] == note["author"]["id"])
    for key in ("id", "project_id", "noteable_id", "noteable_type", "noteable_iid", "body",
                "internal", "system", "created_at", "updated_at"):
        require(item[key] == note[key])


def read_note(path, created, owner, peer):
    note = owner(path)
    require(created["internal"] is True and created["system"] is False)
    check_note(note, created)
    check_note(peer(path), note)
    return note


def read_discussion(path, note, owner, peer):
    # A plain note's REST representation omits the discussion ID. Find it
    # independently of the SQL snapshot and ignore unrelated system activity.
    entry, = [item for item in owner(path) if any(n["id"] == note["id"] for n in item["notes"])]
    address = entry["id"]
    require(isinstance(address, str) and re.fullmatch("[a-f0-9]{40}", address))
    endpoint = f"{path}/{address}"
    for discussion in (entry, owner(endpoint), peer(endpoint)):
        require(discussion["id"] == address and discussion["individual_note"] is True)
        item, = discussion["notes"]
        check_note(item, note)
    return address


def check_note_pages(read, endpoint, expected, discussions=None):
    observed = []
    # Allow up to four unrelated system discussions before the required empty page.
    for page in range(1, 9):
        rows = read(f"{endpoint}per_page=1&page={page}")
        if rows == []:
            for item, original in zip(observed, expected, strict=True):
                check_note(item, original)
            return page
        item, = rows
        if discussions is not None:
            note, = item["notes"]
            if note["system"] is True:
                continue
            require(item["individual_note"] is True and re.fullmatch("[a-f0-9]{40}", item["id"]))
            require(discussions.setdefault(note["id"], item["id"]) == item["id"])
            item = note
        observed.append(item)
    raise ValueError("Missing end of CE note pages")


def check_note_order(owner, peer, project, actor, admin):
    """Match the backdated beta case in internal_issue_notes before the local comment."""
    scope = f"/projects/{project}/issues"
    issue = peer(scope, "POST", {"title": "Note order"}, 201)
    require(issue["project_id"] == project and issue["author"]["id"] == actor and issue["iid"] > 0)
    path = scope + f"/{issue['iid']}"
    notes = path + "/notes"
    stamp = issue["created_at"]
    before = peer(notes, "POST", {"body": "Before"}, 201)
    internal = owner(notes, "POST", {"body": "Internal", "internal": True, "created_at": stamp}, 201)
    after = owner(notes, "POST", {"body": "After", "created_at": stamp}, 201)
    require(0 < before["id"] < internal["id"] < after["id"])
    for item, author, body, hidden in ((before, actor, "Before", False), (internal, admin, "Internal", True),
                                       (after, admin, "After", False)):
        require(item["project_id"] == project and item["noteable_type"] == "Issue"
                and item["noteable_id"] == issue["id"] and item["noteable_iid"] == issue["iid"]
                and item["author"]["id"] == author and item["body"] == body
                and item["internal"] is hidden and item["system"] is False)
    for field in ("created_at", "updated_at"):
        require(milliseconds(internal[field]) == milliseconds(after[field]) == milliseconds(stamp)
                < milliseconds(before[field]))

    # CE replaces created_at with the note ID. Edits and discussions use the ID only for ties.
    by_id = (before, internal, after)
    by_time = (internal, after, before)
    pages = 0
    discussions = {}
    comments = notes + "?activity_filter=only_comments&"
    for read in (owner, peer):
        for query, expected in (("", by_id[::-1]), ("sort=asc&", by_id),
                                ("order_by=created_at&sort=asc&", by_id),
                                ("order_by=created_at&sort=desc&", by_id[::-1]),
                                ("order_by=updated_at&sort=asc&", by_time),
                                ("order_by=updated_at&sort=desc&", by_time[::-1])):
            pages += check_note_pages(read, comments + query, expected)
        pages += check_note_pages(read, path + "/discussions?", by_time, discussions)
    require(len(set(discussions.values())) == 3)
    return pages


def close_by_commit(owner, issue, admin, wait_for):
    scope = f"/projects/{issue['project_id']}"
    project = owner(scope)
    require(project["id"] == issue["project_id"] and project["visibility"] == "private"
            and project["path_with_namespace"] == "root/source-second" and issue["state"] == "opened")
    branch = project["default_branch"]
    tip = scope + "/repository/branches/" + quote(branch, safe="")
    parent = owner(tip)["commit"]["id"]
    message = f"Closes #{issue['iid']}"
    commit = owner(scope + "/repository/commits", "POST", {
        "branch": branch, "commit_message": message,
        "actions": [{"action": "create", "file_path": "closure.txt", "content": "Done\n"}],
    }, 201)
    sha = commit["id"]
    require(commit["parent_ids"] == [parent] and sha != parent and commit["title"] == message)
    path = scope + f"/issues/{issue['iid']}"

    def recorded():
        # A successful write or a closed issue alone cannot attest to the
        # asynchronous push handler's provenance record.
        saved = owner(path)
        events = owner(path + "/resource_state_events")
        if saved["state"] == "opened" or not events:
            return None
        event, = events
        require(saved["id"] == issue["id"] == event["resource_id"] and event["resource_type"] == "Issue"
                and saved["state"] == event["state"] == "closed"
                and saved["closed_by"]["id"] == event["user"]["id"] == admin
                and event["source_commit"] == sha and event["source_merge_request_id"] is None
                and owner(tip)["commit"]["id"] == sha)
        return saved, events, sha

    return wait_for(recorded, "CE commit closure event")


def note_at_close(sql, owner, peer, path, events, body):
    """Use the owner's note timestamp permission. Never modify the closure event."""
    event, = events
    stamp = json.loads(run(*sql, "-v", f"issue={event['resource_id']}", "-v", f"event={event['id']}", data=b"""
BEGIN READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SELECT to_json(created_at::timestamptz) FROM resource_state_events
WHERE issue_id=:'issue'::bigint AND id=:'event'::bigint AND state=2;
COMMIT;
"""))
    require(milliseconds(stamp) == milliseconds(event["created_at"]))
    note = owner(path + "/notes", "POST", {"internal": True, "body": body, "created_at": stamp}, 201)
    require(datetime.fromisoformat(note["created_at"]) == datetime.fromisoformat(event["created_at"]))
    for read in (owner, peer):
        current, = read(path + "/resource_state_events")
        require(current["id"] == event["id"] and current["created_at"] == event["created_at"]
                and current["user"]["id"] == note["author"]["id"] and current["source_commit"] == event["source_commit"])
    return note


def check_outsider(base, owner, admin, actor, paths, *, tagged_only=False):
    """Use a separate read-only identity after the account snapshots are complete."""
    from ce_package_import import api, request

    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base))
    # Three endpoints per issue, six per unretained MR and ten on the tagged control.
    require(len(paths) == len(set(paths)) == (10 if tagged_only else 28)
            and all(p.startswith("/projects/") for p in paths))
    name = "reviewoutside"
    user = api(base, owner, "/api/v4/users", "POST", {
        "username": name, "name": "Review outsider", "email": name + "@example.invalid",
        "skip_confirmation": True, "force_random_password": True,
    }, 201)
    uid = user["id"]
    require(type(uid) is int and uid > 0 and uid not in (admin, actor)
            and user["username"] == name and user["is_admin"] is False)
    issued = api(base, owner, f"/api/v4/users/{uid}/personal_access_tokens", "POST", {
        "name": "Private review checks", "scopes": ["read_api"],
    }, 201)
    require(issued["user_id"] == uid and issued["scopes"] == ["read_api"] and issued["active"] is True)
    token = issued["token"]
    require(isinstance(token, str) and token)

    def verify():
        current = api(base, token, "/api/v4/user")
        require(current["id"] == uid and current["username"] == name and current["state"] == "active")
        require(api(base, token, "/api/v4/projects?membership=true&per_page=1") == [])

    verify()
    for path in paths:
        require(request(base, token, "/api/v4" + path)[0] in (403, 404))
    verify()
    return len(paths)


def capture(directory, private, cid):
    sys.path.insert(0, str(ROOT / "tests/compat"))
    from ci_migration_drain import PACKAGE, PAYLOAD, capture_package, smoke, wait_for, wire

    base = private["FORGE_TEST_CE_URL"]
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and re.fullmatch("[a-f0-9]{64}", cid))
    sql = ["docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
           "-d", "gitlabhq_production"]

    def account():
        source = (ROOT / "scripts/export-accounts.sql").read_bytes()
        return json.loads(run(*sql, "-v", "username=rollbackpeer", data=source))

    def owner(*args, **kwargs):
        return wire(base, private["QA_TOKEN"], *args, **kwargs)

    def peer(*args, **kwargs):
        return wire(base, private["QA_PEER_TOKEN"], *args, **kwargs)

    actor, admin = peer("/user")["id"], owner("/user")["id"]
    active = account()
    require(active["id"] == actor and active["state"] == "active" and actor != admin)
    projects, controls, private_paths = [], [], []
    closing_commit = None
    for label in ("first", "second"):
        project = owner("/projects", "POST", {"name": "source-" + label, "visibility": "private",
                                             "initialize_with_readme": True,
                                             "auto_devops_enabled": False}, 201)
        projects.append(project["id"])
        scope = f"/projects/{project['id']}"
        owner(scope + "/members", "POST", {"user_id": actor, "access_level": 30}, 201)
        tag = owner(scope + "/labels", "POST", {
            "name": "import-" + label, "color": "#248f81", "description": "Private label " + label,
        }, 201)
        milestone = owner(scope + "/milestones", "POST", {
            "title": "Release " + label, "description": "Planned " + label,
            "start_date": "2030-01-02", "due_date": "2030-02-01",
        }, 201)
        issue = peer(scope + "/issues", "POST", {
            "title": "Report " + label, "confidential": True,
            "labels": tag["name"], "milestone_id": milestone["id"],
        }, 201)
        path = scope + f"/issues/{issue['iid']}"
        if label == "first":
            note = peer(path + "/notes", "POST", {"internal": True, "body": "Private " + label}, 201)
            peer(path, "PUT", {"state_event": "close"})
            saved, events = owner(path), owner(path + "/resource_state_events")
        else:
            _, events, closing_commit = close_by_commit(owner, issue, admin, wait_for)
            note = note_at_close(sql, owner, peer, path, events, "Private " + label)
            saved = owner(path)
        detail = path + f"/notes/{note['id']}"
        internal = read_note(detail, note, owner, peer)
        require(saved["id"] == issue["id"])
        require(saved["milestone"]["id"] == milestone["id"])
        address = read_discussion(path + "/discussions", internal, owner, peer)
        for endpoint in (path, detail, f"{path}/discussions/{address}"):
            require(smoke.api(base, "/api/v4" + endpoint)[0] in (401, 403, 404))
            private_paths.append(endpoint)
        controls.append((address, saved, internal, events, tag))
    package = f"/projects/{projects[0]}" + PACKAGE
    owner(package, "PUT", PAYLOAD, 201)
    require(peer(package, raw=True) == PAYLOAD)
    capture_package(owner, directory, projects[0], admin)
    stage("ce.active", 2)
    local_id, local_iid, local_paths = capture_review(directory, private, owner, peer, sql, projects[0], actor, admin)
    fork_id, fork_iid, fork_paths = capture_review(directory, private, owner, peer, sql, projects[1],
                                                   actor, admin, fork=True)
    require(local_id != fork_id and local_iid == fork_iid > 0)

    # A different project has real tags for both revisions. The two
    # unretained histories above must still have no branch or tag for either head.
    tagged = owner("/projects", "POST", {"name": control.PROJECT, "visibility": "private",
                                        "initialize_with_readme": True, "auto_devops_enabled": False}, 201)["id"]
    require(tagged not in projects)
    owner(f"/projects/{tagged}/members", "POST", {"user_id": actor, "access_level": 30}, 201)
    tagged_id, _, tagged_paths = capture_review(directory, private, owner, peer, sql, tagged, actor, admin, retained=True)
    require(tagged_id not in (local_id, fork_id))
    stage("ce.note_order_pages", check_note_order(owner, peer, tagged, actor, admin))
    for paths in (local_paths, fork_paths, tagged_paths):
        check_denied(paths, lambda path: smoke.api(base, "/api/v4" + path)[0])
    require(smoke.api(base, f"/api/v4/users/{actor}/block", "Bearer " + private["QA_TOKEN"], "POST")[0]
            in (200, 201))
    blocked = account()
    identities(active, blocked, actor)
    for path in ("/user", package, *private_paths):
        require(smoke.api(base, "/api/v4" + path, "Bearer " + private["QA_PEER_TOKEN"])[0] in (401, 403, 404))
    for paths in (local_paths, fork_paths, tagged_paths):
        check_denied(paths, lambda path: smoke.api(base, "/api/v4" + path, "Bearer " + private["QA_PEER_TOKEN"])[0])
    stage("ce.tagged_review", 1)
    # Neither rewritten head survives in the first two projects or their fork.
    print(json.dumps({"stage": "ce.review_unretained", "versions": 4, "force_pushes": 2, "forks": 1,
                      "manual_closures": 2, "deleted_branches": 2, "resolved_diff_threads": 2, "diff_notes": 4,
                      "denied_reads": 2 * (len(local_paths) + len(fork_paths)),
                      "not_imported": {"closed_mr_inline_history": 2, "resolved_diff_threads": 2, "diff_notes": 4}}), flush=True)
    source = run(*sql, "-v", f"first={projects[0]}", "-v", f"second={projects[1]}", data=HISTORY)
    rows = [json.loads(line) for line in source.splitlines()]
    issue_pair(rows, actor, admin, closing_commit)
    for row, project, (address, issue, note, events, tag) in zip(rows, projects, controls, strict=True):
        require(row["project_id"] == project and row["notes"][0]["discussion_id"] == address)
        check_history(row, issue, note, events)
        check_planning(row, issue, tag)
    require(rows[0]["milestone"]["iid"] == rows[1]["milestone"]["iid"] > 0
            and rows[0]["milestone_id"] != rows[1]["milestone_id"]
            and rows[0]["label_links"][0]["label_id"] != rows[1]["label_links"][0]["label_id"])
    stage("ce.issue_history", len(rows))
    for name, row in (("active", active), ("blocked", blocked), ("first", rows[0]), ("second", rows[1])):
        (directory / (name + ".ndjson")).write_text(json.dumps(row) + "\n")
    (directory / "owner.tsv").write_text(f"{admin}\towner\n")
    stage("ce.blocked", 2 + len(private_paths))
    denied = check_outsider(base, private["QA_TOKEN"], admin, actor,
                            [*private_paths, *local_paths, *fork_paths, *tagged_paths])
    stage("ce.outsider", denied)
    return denied


def evidence(output):
    lines = [line for line in output.splitlines() if line.startswith(("CE_IMPORT", "test result:"))]
    require(lines and lines[-1].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    markers = tuple(line.removeprefix("CE_IMPORT ") for line in lines[:-1])
    require(markers == MARKERS)
    return {"confirmed": len(markers), "expected": len(MARKERS), "skipped": 0,
            "active_restored": "active-restored" in markers}


TAGGED = {"projects": 1, "closed_reviews": 1, "retained_tags": 2, "versions": 2, "resolved_diff_threads": 1,
          "diff_notes": 2, "historical_approvals": 1, "replays": 2, "restored_before_replay_verified": True,
          "manual_closure_events": 1, "missing_version_rejected": True, "changed_older_patch_rejected": True,
          "ambiguous_closure_rejected": True, "unmapped_actor_rejected": True}


def check_report(result, denied):
    """Require the issue rehearsal, two restored versions and four classified blockers."""
    require(type(denied) is int and denied == 28)
    require(isinstance(result, dict) and {"tagged_control", "blocked_control"} <= result.keys())
    totals = {key: value for key, value in result.items() if key not in ("tagged_control", "blocked_control")}
    expected = {"confirmed": 10, "expected": 10, "skipped": 0, "active_restored": True}
    blocked = {"local_missing_heads": 2, "fork_missing_heads": 2, "rejected_previews": 4,
               "rejected_writes": 4, "failed_strict_audits": 4}
    for actual, required in ((totals, expected), (result["tagged_control"], TAGGED),
                             (result["blocked_control"], blocked)):
        # Python considers True, 1 and 1.0 equal. Keep counters and flags distinct.
        require(actual == required and all(type(actual[k]) is type(v) for k, v in required.items()))


def target_env(directory, private):
    keys = ("PATH", "USER", "HOME", "LANG", "CARGO_HOME", "RUSTUP_HOME", "CARGO_PROFILE_DEV_DEBUG",
            "CARGO_TARGET_DIR", "CARGO_INCREMENTAL")
    env = {key: private[key] for key in keys if key in private}
    env.update(FORGE_BIN=str(BINARY), NO_PROXY="*", no_proxy="*", TMPDIR=str(directory),
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return env


def target(directory, private):
    env = target_env(directory, private)
    result = run(sys.executable, "-B", "tests/import_accounts.py", "--ce-snapshot", directory / "active.ndjson",
                 env=env, timeout=300)
    require(result.strip() in ACCOUNT_PASS)
    stage("gitcrab.accounts", 1)
    env["FORGE_TEST_CE_IMPORT"] = str(directory)
    result = run("cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server",
                 "--", "--ignored", "--exact", CASE, "--nocapture", env=env, timeout=600)
    report = evidence(result)
    report["tagged_control"] = control.target(directory, env, BINARY)
    report["blocked_control"] = blockers.target(directory, env, BINARY)
    return report


def digest():
    require(BINARY.resolve() == BINARY and BINARY.is_file() and os.access(BINARY, os.X_OK))
    with BINARY.open("rb") as binary:
        return file_digest(binary, "sha256").hexdigest()


def candidate():
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(__debug__ and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_SHA") == revision and re.fullmatch("[a-f0-9]{40}", revision)
            and Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT and not run("git", "status", "--porcelain"))
    return revision, digest()


def exercise():
    revision, binary = candidate()
    with tempfile.TemporaryDirectory(prefix="ci-", dir="/tmp") as work:
        directory = Path(work)
        with disposable(peer=True, with_container=True) as (private, cid):
            denied = capture(directory, private, cid)
        result = target(directory, private)
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    check_report(result, denied)
    print(json.dumps(dict(result, candidate=revision, binary_sha256=binary, ce=VERSION[0], revision=VERSION[1],
                          ce_outsider_denied_reads=denied,
                          review_versions={"total": 6, "restored": 2, "blocked": 4, "source_only": 0},
                          projects=2, issues=2, internal_notes=2, tied_issue_notes=1, manual_closures=1, commit_closures=1,
                          issue_discussions=2, issue_label_links=2, issue_milestone_links=2, generic_files=1)))


def failure_sites(error):
    """Keep one call site per driver, without paths, source text or exception data."""
    drivers = {str(ROOT / "deploy" / name): name
               for name in ("ce_import.py", "ce_review_history.py", "ce_review_control.py", "ce_review_blockers.py",
                            "ce_external_review.py")}
    sites = {}
    for frame, line in traceback.walk_tb(error.__traceback__):
        name = drivers.get(frame.f_code.co_filename)
        if name and line:
            sites[name] = line
    return " -> ".join(f"{name}:{line}" for name, line in sites.items())


if __name__ == "__main__":
    try:
        exercise()
    except Exception as error:
        if sites := failure_sites(error):
            print("Import check failed at", sites, file=sys.stderr)
        sys.exit("Isolated import failed. Missing evidence, changed inputs or unverified cleanup blocks completion.")
