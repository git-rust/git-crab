"""Import one closed same-project CE review whose two revisions remain tagged."""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import tempfile

from ce_lab import require

TAGS = ("review-first", "review-last")
PROJECT = "source-tagged"
VERSIONS = "merge_request_diff_versions"


def check_tags(tags, heads):
    require(len(tags) == len(heads) == len(set(heads)) == 2
            and {tag["name"]: tag["commit"]["id"] for tag in tags} == dict(zip(TAGS, heads, strict=True)))


def prepare(row, event, thread, *, fork_source=None):
    """Use verified CE metrics and positions. Only the negative fork control has a separate source."""
    require(fork_source is None or (type(fork_source) is int and fork_source > 0
                                    and fork_source != row["target_project_id"]))
    source = row["target_project_id"] if fork_source is None else fork_source
    require(row["source_project_id"] == source and row["state_id"] == 2
            and event["merge_request_id"] == row["id"] and event["state"] == "closed"
            and event["id"] > 0 and event["latest_closed_by_id"] == event["user_id"] > 0
            and event["latest_closed_at"] and event["merged_at"] is None
            and len(row["inline_diffs"]) == len(row["notes"]) == 2
            and row["inline_diff_ids"] == [v["id"] for v in row["inline_diffs"]])
    refs = {key: row["inline_diffs"][-1][key] for key in ("base_commit_sha", "start_commit_sha", "head_commit_sha")}
    notes = []
    for raw, actual in zip(row["notes"], thread["notes"], strict=True):
        # CE stores YAML. Use the REST object for both positions only if the
        # two original SQL columns match. No YAML deserialization here.
        require(raw["id"] == actual["id"] and raw["position"] and raw["position"] == raw["original_position"])
        observed = actual["position"]
        require(observed.get("line_range") is None)
        position = {key: observed[key] for key in ("base_sha", "start_sha", "head_sha", "position_type",
                                                   "old_path", "new_path", "new_line")}
        position["old_line"] = observed.get("old_line")
        require(all(position[key + "_sha"] == refs[key + "_commit_sha"] for key in ("base", "start", "head")))
        resolved = datetime.fromisoformat(raw["resolved_at"])
        if resolved.tzinfo is None:
            resolved = resolved.replace(tzinfo=timezone.utc)
        notes.append(raw | dict(position=position, original_position=position, resolved_at=resolved.isoformat()))
    metrics = {key: event[key] for key in ("latest_closed_at", "latest_closed_by_id", "merged_at")}
    closure = {key: event[key] for key in ("id", "merge_request_id", "issue_id", "user_id", "created_at", "state",
                                          "source_commit", "source_merge_request_id",
                                          "close_after_error_tracking_resolve", "close_auto_resolve_prometheus_alert")}
    return row | dict(state="closed", merge_request_diff=refs, metrics=metrics, notes=notes,
                      resource_state_events=[closure])


def inventory(ids):
    keys = sorted(map(str, ids))
    lines = "".join(f"{key}\n" for key in keys)
    return {"records": len(keys), "identities_sha256": sha256(lines.encode()).hexdigest()}


def save_versions(directory, listing):
    """Keep the REST identities checked against SQL before preparing the import."""
    pairs = [[item["merge_request_id"], item["id"]] for item in reversed(listing)]
    (directory / "review-versions.json").write_text(json.dumps(pairs))


def version_targets(directory, row):
    pairs = json.loads((directory / "review-versions.json").read_text())
    require(len(pairs) == 2 and type(row["id"]) is int and row["id"] > 0)
    for review, version in pairs:
        require(type(review) is int and review == row["id"] and type(version) is int)
    ids = [version for _, version in pairs]
    require(0 < ids[0] < ids[1] and row["inline_diff_ids"] == ids)
    return {f"{review}:{version}": {"id": str(version)} for review, version in pairs}


def check_receipts(row, observed, receipts, versions):
    """Bind the REST IDs to the original CE identities, including the vote's parent."""
    review, notes, event = observed
    require(all(type(identifier) is int and identifier > 0 for identifier in (review, *notes, event)))
    parent = {"id": str(review), "iid": row["iid"]}
    vote = f"{row['id']}:user:{row['approvals'][0]['user_id']}"
    expected = {("merge_requests", str(row["id"])): parent, ("merge_request_approvals", vote): parent}
    for saved, actual in zip(row["notes"], notes, strict=True):
        expected["merge_request_notes", str(saved["id"])] = {"id": str(actual)}
    expected["merge_request_state_events", str(row["resource_state_events"][0]["id"])] = {"id": str(event)}
    for identity, target in versions.items():
        expected[VERSIONS, identity] = target
    require(len(receipts) == len(expected) == 7)
    for receipt in receipts:
        target = expected.pop((receipt.get("object"), receipt.get("source_id")), None)
        require(target is not None and receipt.get("action") == "verified" and receipt.get("target") == target)


def reader_ids(base, owner, peer, outsider):
    """Distinguish a real non-member denial from a rejected credential."""
    from ce_package_import import api

    ids = []
    for token, name in ((owner, "owner"), (peer, "rollbackpeer"), (outsider, "outside")):
        user = api(base, token, "/api/v4/user")
        require(user["username"] == name and type(user["id"]) is int and user["id"] > 0)
        ids.append(user["id"])
    require(len(set(ids)) == 3)
    return tuple(ids)


def version_commits(version):
    keys = ("id", "parent_ids", "title", "author_name", "authored_date", "committed_date")
    return [{key: commit[key] for key in keys} for commit in version["commits"]]


def check_commits(version, expected):
    for commit, saved in zip(version_commits(version), expected, strict=True):
        for key in ("id", "parent_ids", "title", "author_name"):
            require(commit[key] == saved[key])
        for key in ("authored_date", "committed_date"):
            require(datetime.fromisoformat(commit[key]) == datetime.fromisoformat(saved[key]))


def matches_id(value, expected):
    return type(value) is int and value == expected


def same_payload(left, right):
    # JSON booleans and floats can compare equal to integer IDs in Python.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def thread_note_paths(endpoint, ids):
    # CE and GitCrab assign different note IDs. Use each server's own pair.
    require(len(ids) == 2 and all(type(n) is int and n > 0 for n in ids) and ids[0] != ids[1])
    notes = endpoint + "/notes"
    return [notes, f"{notes}/{ids[0]}", f"{notes}/{ids[1]}"]


def check_thread_notes(read, paths, notes):
    require(same_payload(read(paths[0]), notes))
    for path, note in zip(paths[1:], notes, strict=True):
        require(same_payload(read(path), note))


def observe(base, token, scope, row, readers, commits, *, reviewer):
    from ce_package_import import api

    reviewer_id, author_id, _ = readers
    path = scope + f"/merge_requests/{row['iid']}"
    review = api(base, token, path)
    project_id = int(scope.rsplit("/", 1)[-1])
    for key in ("project_id", "source_project_id", "target_project_id"):
        require(matches_id(review[key], project_id))
    for ref in ("base", "start", "head"):
        require(review["diff_refs"][ref + "_sha"] == row["merge_request_diff"][ref + "_commit_sha"])
    require(review["state"] == "closed" and review["author"]["username"] == "rollbackpeer"
            and matches_id(review["author"]["id"], author_id)
            and review["title"] == row["title"] and matches_id(review["iid"], row["iid"])
            and review["sha"] == row["merge_request_diff"]["head_commit_sha"]
            and datetime.fromisoformat(review["closed_at"])
            == datetime.fromisoformat(row["metrics"]["latest_closed_at"]))
    for key in ("created_at", "updated_at"):
        require(datetime.fromisoformat(review[key]) == datetime.fromisoformat(row[key]))
    versions = path + "/versions"
    listing = api(base, token, versions)
    require(same_payload([v["id"] for v in listing], row["inline_diff_ids"][::-1]))
    paths = [path, versions]
    for page in (1, 2, 3):
        paths.append(f"{versions}?per_page=1&page={page}")
        require(same_payload(api(base, token, paths[-1]), listing[page - 1:page]))
    for version, summary, expected in zip(row["inline_diffs"], reversed(listing), commits, strict=True):
        paths.append(versions + f"/{version['id']}")
        actual = api(base, token, paths[-1])
        require(same_payload({k: v for k, v in actual.items() if k not in ("diffs", "commits")}, summary)
                and matches_id(actual["merge_request_id"], review["id"])
                and same_payload(actual["diffs"], version["files"])
                and [item["id"] for item in actual["commits"]] == version["commits"]
                and datetime.fromisoformat(actual["created_at"]) == datetime.fromisoformat(version["created_at"]))
        for key in ("id", "state", "real_size", "base_commit_sha", "start_commit_sha",
                    "head_commit_sha", "patch_id_sha"):
            require(actual[key] == version[key])
        check_commits(actual, expected)
    address = row["notes"][0]["discussion_id"]
    endpoint = path + "/discussions/" + address
    paths.append(endpoint)
    thread = api(base, token, paths[-1])
    require(thread["id"] == address and thread["individual_note"] is False
            and thread["resolvable"] is True and thread["resolved"] is True)
    paths.append(path + "/discussions")
    require(same_payload(api(base, token, paths[-1]), [thread]))
    authors = (("owner", reviewer_id), ("rollbackpeer", author_id))
    for note, saved, (name, identity) in zip(thread["notes"], row["notes"], authors, strict=True):
        require(note["author"]["username"] == name and matches_id(note["author"]["id"], identity)
                and note["body"] == saved["note"] and note["resolved"] is True
                and note["resolved_by"]["username"] == "owner" and matches_id(note["resolved_by"]["id"], reviewer_id))
        require(matches_id(note["project_id"], project_id) and matches_id(note["noteable_id"], review["id"])
                and matches_id(note["noteable_iid"], row["iid"]) and note["noteable_type"] == "MergeRequest"
                and note["type"] == "DiffNote" and note["resolvable"] is True and note["system"] is False
                and note["internal"] is False and note["confidential"] is False
                and same_payload(note["position"], saved["position"]))
        for key in ("created_at", "updated_at", "resolved_at"):
            require(datetime.fromisoformat(note[key]) == datetime.fromisoformat(saved[key]))
    ids = [note["id"] for note in thread["notes"]]
    note_paths = thread_note_paths(endpoint, ids)
    paths.extend([path + "/imported_approvals", path + "/approvals"])
    history = api(base, token, paths[-2])
    status = api(base, token, paths[-1])
    vote, = history
    require(review["has_imported_approvals"] is True and status["approved"] is True
            and status["user_can_approve"] is False and status["user_has_approved"] is reviewer
            and same_payload(status["approved_by"], history) and matches_id(vote["user"]["id"], reviewer_id)
            and vote["user"]["username"] == "owner"
            and datetime.fromisoformat(vote["approved_at"]) == datetime.fromisoformat(row["approvals"][0]["created_at"]))
    events = path + "/resource_state_events"
    closure, = api(base, token, events)
    source, = row["resource_state_events"]
    require(closure["state"] == "closed" and closure["resource_type"] == "MergeRequest"
            and matches_id(closure["resource_id"], review["id"])
            and matches_id(closure["user"]["id"], reviewer_id)
            and matches_id(review["closed_by"]["id"], reviewer_id)
            and closure["source_commit"] is None and closure["source_merge_request_id"] is None
            and datetime.fromisoformat(closure["created_at"]) == datetime.fromisoformat(source["created_at"]))
    paths.extend([events, events + f"/{closure['id']}"])
    require(same_payload(api(base, token, paths[-1]), closure))
    check_thread_notes(lambda url: api(base, token, url), note_paths, thread["notes"])
    return (review["id"], ids, closure["id"]), paths + note_paths


def source_users(directory, row, *, blocked=False):
    """Check the original CE identities before the import file can supply its own mappings."""
    ids = json.loads((directory / "review-identities.json").read_text())
    author, reviewer = ids["author"], ids["reviewer"]
    first, reply = ids["notes"]
    event, = row["resource_state_events"]
    require(all(type(n) is int and n > 0 for n in (ids["project"], ids["review"], ids["iid"], author,
                                                   reviewer, first, reply, ids["event"]))
            and author != reviewer and first < reply)
    require(same_payload([row["source_project_id"], row["target_project_id"], row["id"], row["iid"], row["author_id"]],
                         [ids["source"] if blocked else ids["project"], ids["project"], ids["review"], ids["iid"], author]))
    require(same_payload([event["id"], event["user_id"], row["metrics"]["latest_closed_by_id"]],
                         [ids["event"], reviewer, reviewer]))
    if blocked:
        require(not row.get("approvals"))
        require(same_payload(ids["missing"], [
            dict(merge_request_id=row["id"], iid=row["iid"], version_id=v["id"],
                 field="head_commit_sha", sha=v["head_commit_sha"]) for v in row["inline_diffs"]]))
    else:
        vote, = row["approvals"]
        require(matches_id(vote["user_id"], reviewer))
    for note, key, user in zip(row["notes"], (first, reply), (reviewer, author), strict=True):
        require(same_payload([note["id"], note["discussion_id"], note["author_id"], note["resolved_by_id"]],
                             [key, ids["discussion"], user, reviewer]))
    return author, reviewer


def reject_external(manifest, row, audit, cli, load):
    """Keep the MR and latest version throughout the older-blob controls."""
    data = manifest.read_bytes()
    first, last = data.splitlines(keepends=True)
    require([json.loads(item)["version_id"] for item in (first, last)] == row["inline_diff_ids"])
    older = manifest.parent / f"external-diff-{row['inline_diff_ids'][0]}.bin"
    original = older.read_bytes()
    changed = original.replace(b"First change", b"Other change")
    require(original != changed and len(changed) == len(original))

    def rejected_blob(message):
        audit(row, "missing_or_invalid_external_diff_blob")
        result = cli(*load, check=False)
        require(result.returncode > 0 and message in result.stderr)

    try:
        manifest.write_bytes(last)
        audit(row, "diff_version_set_differs")
        manifest.write_bytes(data)
        older.unlink()
        rejected_blob(b"open external diff blob")
        older.write_bytes(changed)
        rejected_blob(b"external diff blob checksum mismatch")
        supplied = json.loads(first) | {"sha256": sha256(changed).hexdigest()}
        manifest.write_bytes(json.dumps(supplied).encode() + b"\n" + last)
        audit(row, "diff_version_content_differs")
    finally:
        manifest.write_bytes(data)
        older.write_bytes(original)


def target(directory, env, binary, *, external=None):
    """Restore a private project independently of the issue rehearsal."""
    from ci_migration_drain import smoke
    from ce_package_import import api, request

    env = env.copy()
    source = directory / "review.ndjson"
    row = json.loads(source.read_text())
    commits = json.loads((directory / "review-commits.json").read_text())

    def payload(data):
        if external is not None:
            data = {key: value for key, value in data.items() if key not in ("inline_diffs", "inline_diff_ids")}
        return json.dumps(data) + "\n"

    history = ["--inline-diffs"]
    if external is not None:
        history = ["--external-diffs", external]
        source = directory / "external-review.ndjson"
        source.write_text(payload(row))
    project = row["target_project_id"]
    author, reviewer = source_users(directory, row)
    users = directory / "review-users.tsv"
    users.write_text(f"{author}\trollbackpeer\n{reviewer}\towner\n")
    name = ["--owner", "owner", "--name", "review-control"]
    args = [*name, "--source-project", str(project), "--users", users]
    tree = directory / "review-audit"
    tree.mkdir()
    manifest = directory / "review-manifest.json"
    versions = version_targets(directory, row)
    relations = {"merge_requests": inventory([row["id"]]),
                 VERSIONS: inventory(versions),
                 "merge_request_state_events": inventory([row["resource_state_events"][0]["id"]]),
                 "merge_request_notes": inventory([n["id"] for n in row["notes"]]),
                 "merge_request_approvals": inventory([f"{row['id']}:user:{row['approvals'][0]['user_id']}"])}
    manifest.write_text(json.dumps({"format_version": 1,
                                    "projects": [{"source_project": project, "relations": relations}]}))

    def cli(*command, check=True):
        return smoke.run(binary, *command, env=env, check=check)

    def audit(data, rejected=None):
        (tree / "merge_requests.ndjson").write_text(payload(data))
        with tempfile.TemporaryDirectory(dir=directory) as work:
            details = Path(work) / "details.ndjson"
            result = cli("audit-project-export", *args, "--source", tree, "--manifest", manifest,
                         "--details", details, *(history if external is not None else []), check=False)
            report = json.loads(result.stdout)["reconciliation"]
            passed = rejected is None
            require((result.returncode == 0) == passed and report["passed"] is passed)
            if rejected in ("ambiguous_manual_closure", "unmapped_user"):
                key = "merge_requests" if rejected == "unmapped_user" else "merge_request_state_events"
                require(report["relations"][key]["source"] == "unreadable"
                        and any(problem["relation"] == key and problem["problem"] == "source_unreadable"
                                and problem.get("reason") == rejected for problem in report["problems"]))
                return []
            if not passed:
                require(report["relations"]["merge_requests"]["outcomes"]["changed"].get(rejected) == 1)
                if rejected in ("diff_version_content_differs", "missing_or_invalid_external_diff_blob"):
                    require(same_payload(report["relations"].get(VERSIONS), relations[VERSIONS] | {
                        "source": "present", "outcomes": {"changed": {rejected: 2}}}))
                if rejected == "diff_version_set_differs":
                    # save_versions stores the CE pairs oldest first. Only the newer version remains.
                    remaining = inventory([next(reversed(versions))])
                    require(same_payload(report["relations"].get(VERSIONS), remaining | {
                        "source": "present", "outcomes": {"changed": {rejected: 1}}}))
                    require({"relation": VERSIONS, "problem": "record_count_differs",
                             "expected": 2, "actual": 1} in report["problems"])
                return []
            require(report["relations"].get(VERSIONS) == relations[VERSIONS] | {
                "source": "present", "outcomes": {"verified": {"matched": 2}}})
            return [json.loads(line) for line in details.read_text().splitlines()]

    expected = None
    backup = directory / "review-backup"
    omitted = row | {"inline_diffs": row["inline_diffs"][1:]}
    modified = deepcopy(row)
    older, = modified["inline_diffs"][0]["files"]
    patch = older["diff"]
    older["diff"] = patch.replace("First change", "Other change")
    require(older["diff"] != patch and len(older["diff"].encode()) == len(patch.encode()))
    event, = row["resource_state_events"]
    ambiguous = row | {"resource_state_events": [event, event | {"id": event["id"] + 1}]}
    unknown = max(author, reviewer) + 1
    unmapped = row | {"resource_state_events": [event | {"user_id": unknown}],
                      "metrics": row["metrics"] | {"latest_closed_by_id": unknown}}
    for phase in ("converted", "restored"):
        root = directory / ("review-" + phase)
        root.mkdir()
        repos = root / "repos"
        load = ["import-merge-requests", *args, "--source", source, "--repos", repos, *history]
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            if phase == "converted":
                owner, peer, outsider = [cli("create-user", user).stdout.decode().strip()
                                         for user in ("owner", "rollbackpeer", "outside")]
                cli("import-repository", *name, "--default-branch", "main",
                    "--source", directory / "review.bundle", "--repos", repos)
                with smoke.application(root, env, binary=binary) as base:
                    project_row = api(base, owner, "/api/v4/projects/owner%2Freview-control")
                    require(project_row["visibility"] == "private")
                    scope = f"/api/v4/projects/{project_row['id']}"
                    readers = reader_ids(base, owner, peer, outsider)
                    api(base, owner, scope + "/members", "POST", {"user_id": readers[1], "access_level": 30}, 201)
                cli(*load, "--dry-run")
                initial = cli(*load)
                if external is None:
                    audit(omitted, "invalid_inline_diff_history")
                else:
                    require(b"2 external diff versions imported" in initial.stdout.splitlines())
            else:
                cli("restore", "--source", backup, "--repos", repos)
            if external is None:
                audit(omitted | {"inline_diff_ids": row["inline_diff_ids"][1:]}, "diff_version_set_differs")
                audit(modified, "diff_version_content_differs")
            else:
                reject_external(external, row, audit, cli, load)
            audit(ambiguous, "ambiguous_manual_closure")
            audit(unmapped, "unmapped_user")
            for replay in (False, True):
                if replay:
                    result = cli(*load)
                    if external is not None:
                        require(b"0 external diff versions imported" in result.stdout.splitlines())
                receipts = audit(row)
                with smoke.application(root, env, binary=binary) as base:
                    require(reader_ids(base, owner, peer, outsider) == readers)
                    for token in (owner, peer):
                        ids, paths = observe(base, token, scope, row, readers, commits, reviewer=token == owner)
                        check_receipts(row, ids, receipts, versions)
                        if expected is None:
                            expected = ids
                        require(ids == expected)
                    for path in paths:
                        require(request(base, outsider, path)[0] == 404)
                    require(request(base, owner, scope + "/repository/branches/review-source")[0] == 404)
                    check_tags(api(base, owner, scope + "/repository/tags"),
                               [v["head_commit_sha"] for v in row["inline_diffs"]])
            if phase == "converted":
                cli("backup", "--repos", repos, "--destination", backup)
    return {"projects": 1, "closed_reviews": 1, "retained_tags": 2, "versions": 2, "resolved_diff_threads": 1,
            "diff_notes": 2, "historical_approvals": 1, "replays": 2, "restored_before_replay_verified": True,
            "manual_closure_events": 1, "missing_version_rejected": True, "changed_older_patch_rejected": True,
            "ambiguous_closure_rejected": True, "unmapped_actor_rejected": True}
