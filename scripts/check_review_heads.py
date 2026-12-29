"""Check inline review tips and merge bases against one frozen target project."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def require(condition):
    if not condition:
        raise ValueError("invalid review checkpoint")


def number(value):
    require(type(value) is int and 0 < value < 2**63 - 1)
    return value


def unique(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def diff_counts(row, project, review, seen):
    # The SQL export uses null when there are no notes. An omitted inventory is unknown.
    if "notes" not in row:
        return None, None
    notes = row["notes"]
    if notes is None:
        return 0, 0
    require(isinstance(notes, list))
    count, threads = 0, set()
    for note in notes:
        key = number(note["id"])
        require(key not in seen and number(note["project_id"]) == project
                and note["noteable_type"] == "MergeRequest" and number(note["noteable_id"]) == review
                and note["system"] is False)
        seen.add(key)
        if note["type"] == "DiffNote":
            thread = note["discussion_id"]
            require(isinstance(thread, str) and thread.strip())
            threads.add(thread)
            count += 1
    return count, len(threads)


def read_versions(project, source, inventory, *, stored_externally=False):
    reviews, iids, versions, notes = {}, set(), set(), set()
    identities, checks, forks = [], [], []
    for line in source:
        row = json.loads(line, object_pairs_hook=unique)
        review, iid = number(row["id"]), number(row["iid"])
        require(number(row["target_project_id"]) == project and review not in reviews and iid not in iids)
        iids.add(iid)
        parent = dict(merge_request_id=review, iid=iid)
        origin = number(row["source_project_id"])
        if origin != project:
            forks.append(dict(parent, source_project_id=origin))
        ids = row["inline_diff_ids"]
        require(isinstance(ids, list) and ids and isinstance(row["inline_diffs"], list))
        require(ids == sorted(set(map(number, ids))) and number(row["latest_merge_request_diff_id"]) == ids[-1])
        count, threads = diff_counts(row, project, review, notes)
        reviews[review] = dict(parent, version_ids=ids, diff_notes=count, diff_threads=threads)
        for key, version in zip(ids, row["inline_diffs"], strict=True):
            require(number(version["project_id"]) == project and number(version["merge_request_id"]) == review
                    and number(version["id"]) == key and key not in versions
                    and number(version["diff_type"]) == 1 and version["stored_externally"] is stored_externally)
            versions.add(key)
            identities.append(f"{review}:{key}")
            refs = {field: version[field] for field in ("base_commit_sha", "start_commit_sha", "head_commit_sha")}
            for sha in refs.values():
                require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha) and sha != "0" * 40)
            checks.append((dict(parent, version_id=key), refs))
    # scripts/export-review-versions.sql orders identities bytewise, before the newline.
    digest = sha256("".join(f"{key}\n" for key in sorted(identities)).encode()).hexdigest()
    require(type(inventory["records"]) is int and inventory == {
        "records": len(versions), "identities_sha256": digest})
    return checks, forks, reviews


def check_commits(repo, checks):
    # Match archived_reviews::reachable. Object existence or a review-only ref is insufficient.
    env = dict(PATH=os.environ["PATH"], GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    git = ["git", "--git-dir", repo, "-c", "core.commitGraph=false"]
    for path in ("commondir", "info/grafts", "objects/info/alternates"):
        require(not os.path.lexists(repo / path))
    info = subprocess.run([*git, "rev-parse", "--is-bare-repository", "--is-shallow-repository",
                           "--show-object-format"], env=env, capture_output=True, check=True)
    require(info.stdout.splitlines() == [b"true", b"false", b"sha1"])
    # Read actual commits once. A stale commit-graph can list missing objects.
    tips = ("start_commit_sha", "head_commit_sha")
    absent = {refs[field].encode() for _, refs in checks for field in tips}
    with subprocess.Popen([*git, "rev-list", "--branches", "--tags", "--"],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        for sha in process.stdout:
            absent.discard(sha.rstrip())
        require(process.wait() == 0)
    missing, mismatches = [], []
    bases = {}
    for identity, refs in checks:
        unavailable = [field for field in tips if refs[field].encode() in absent]
        if unavailable:
            missing.extend(dict(identity, field=field, sha=refs[field]) for field in unavailable)
            continue
        pair = (refs["start_commit_sha"], refs["head_commit_sha"])
        if pair not in bases:
            # Match common_ancestor in the importer. Status 1 means unrelated histories.
            result = subprocess.run([*git, "merge-base", *pair], env=env, capture_output=True)
            require(result.returncode in (0, 1))
            bases[pair] = result.stdout.decode("ascii").strip() if result.returncode == 0 else None
        if refs["base_commit_sha"] != bases[pair]:
            mismatches.append(dict(identity, expected=refs["base_commit_sha"], actual=bases[pair]))
    return missing, mismatches


def version_reachability(total, missing):
    # Version IDs are unique within the checked project. A SHA can recur across versions.
    starts = {item["version_id"] for item in missing if item["field"] == "start_commit_sha"}
    heads = {item["version_id"] for item in missing if item["field"] == "head_commit_sha"}
    return dict(both_reachable=total - len(starts | heads), missing_start_only=len(starts - heads),
                missing_head_only=len(heads - starts), missing_both=len(starts & heads))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=int, help="Numeric target project ID on CE")
    parser.add_argument("--repository", required=True, type=Path, help="Frozen local bare copy of the target project")
    parser.add_argument("--source", required=True, type=Path, help="Merge request NDJSON with regular inline versions")
    parser.add_argument("--inventory", required=True, type=Path, help="Independent export-review-versions.sql output")
    parser.add_argument("--report", required=True, type=Path, help="New private JSON file outside the repository")
    args = parser.parse_args()
    try:
        repo = args.repository.resolve(strict=True)
        require(not args.report.resolve().is_relative_to(repo))
        inventory = json.loads(args.inventory.read_bytes(), object_pairs_hook=unique)
        with args.source.open("rb") as source:
            checks, forks, reviews = read_versions(number(args.project), source, inventory)
        missing, mismatches = check_commits(repo, checks)
        blocked = {item["merge_request_id"] for group in (missing, mismatches, forks) for item in group}
        counts = dict(reviews=len(reviews), versions=inventory["records"], unreachable=len(missing),
                      base_mismatches=len(mismatches), forks=len(forks))
        report = dict(target_project_id=args.project, inventory=inventory, counts=counts, unreachable=missing,
                      base_mismatches=mismatches, version_reachability=version_reachability(inventory["records"], missing),
                      unsupported_fork_inline_history=forks, blocked_history=[reviews[key] for key in sorted(blocked)])
        with open(args.report, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
            json.dump(report, out, indent=2)
            out.write("\n")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RuntimeError):
        print("Cannot check the inline review export, inventory, bare repository or report path.", file=sys.stderr)
        return 2
    print(json.dumps(counts))
    return int(bool(blocked))


if __name__ == "__main__":
    sys.exit(main())
