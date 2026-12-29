"""D06. Read inline review history after replay against both original and imported Git."""
import argparse
from copy import deepcopy
from datetime import datetime
import http.client
import os
from pathlib import Path
import signal
import subprocess
from uuid import UUID

import fixtures_local as lab
import ledger
import migration
import migration_ci
from migration_allocation import fields, exact, number
import rest_client as client
import rest_local
import schema
import snapshot

OWNER = ("--owner", "owner", "--name", "archive")
REVIEW = "/api/v4/projects/8/merge_requests/3"
OPEN = "2026-01-02T03:04:01.123456Z"
DATE = "2026-01-02T03:04:05.123456Z"
THREAD = "d"*40

SWAPS = {"title": ("title", "message"), "author": ("author_name", "author_email"), "parent": ("parent_ids",)}
SUMMARY = ("id", "created_at", "base_commit_sha", "start_commit_sha", "head_commit_sha", "patch_id_sha",
           "real_size", "state")
COUNTS = """
SELECT json_build_array(
  (SELECT count(*) FROM reviews), (SELECT count(*) FROM review_comments),
  (SELECT count(*) FROM review_threads), (SELECT count(*) FROM gitlab_review_imports),
  (SELECT count(*) FROM gitlab_review_note_imports), (SELECT count(*) FROM gitlab_review_approvals),
  (SELECT count(*) FROM review_diff_versions), (SELECT count(*) FROM gitlab_review_external_diffs),
  (SELECT count(*) FROM review_approvals), (SELECT last_iid FROM review_counters),
  (SELECT json_build_array(last_value,is_called) FROM reviews_api_id_seq),
  (SELECT json_build_array(last_value,is_called) FROM issue_notes_id_seq),
  (SELECT json_build_array(last_value,is_called) FROM review_diff_versions_id_seq))
"""
HISTORY = """
SELECT json_build_object(
   'id',r.api_id,'note',c.id,'actors',(SELECT json_object_agg(username,api_id) FROM accounts),
   'source',json_build_array(p.api_id,x.source_project,x.source_review,r.iid,r.author,n.source_note,c.author,c.body,
                              t.id,t.imported,t.resolved_by,t.resolved_at,c.position,c.original_position,
                              a.source_user,a.username,a.approved_at),
   'versions',(SELECT json_agg(json_build_object(
     'id',v.id,'base_commit_sha',v.base_commit_sha,'start_commit_sha',v.start_commit_sha,
     'head_commit_sha',v.head_commit_sha,'created_at',v.created_at,'digest',encode(d.sha256,'hex'),
     'blob',encode(sha256(d.blob),'hex'),'fingerprint',encode(d.fingerprint,'hex'),'metadata',d.metadata)
     ORDER BY v.id) FROM review_diff_versions v JOIN gitlab_review_external_diffs d ON d.version_id=v.id
     WHERE v.review_id=r.id))
FROM reviews r JOIN projects p ON p.id=r.project_id
JOIN gitlab_review_imports x ON x.target_project=p.id AND x.review_id=r.id
JOIN gitlab_review_note_imports n USING (target_project,source_project,source_review)
JOIN review_comments c ON c.review_id=r.id AND c.id=n.comment_id
JOIN review_threads t ON t.id=c.thread_id AND t.review_id=r.id
JOIN gitlab_review_approvals a ON a.review_id=r.id
"""


def git(env, path, *args):
    return snapshot.invoke(env, "git", "--no-replace-objects", "--no-lazy-fetch", "-c", "core.hooksPath=/dev/null",
                           "-c", "protocol.allow=never", "-C", path, *args).decode()


def source(home, env):
    repo = home/"source"
    repo.mkdir()
    git(env, repo, "init", "--template=", "-q", "-b", "main")

    def commit(title, text, actor="Editor"):
        if text:
            (repo/"story").write_text(text+"\n")
            git(env, repo, "add", "story")
        instant = "2026-01-01T04:05:06Z"
        identity = dict(env, GIT_AUTHOR_DATE=instant, GIT_COMMITTER_DATE=instant,
                        GIT_AUTHOR_NAME=actor, GIT_AUTHOR_EMAIL=actor.lower()+"@example.invalid",
                        GIT_COMMITTER_NAME="Broker", GIT_COMMITTER_EMAIL="broker@example.invalid")
        git(identity, repo, "commit", "-q", "--allow-empty", "-m", title, "-m", "Review text")
        return git(env, repo, "rev-parse", "HEAD").strip()

    base = commit("Common", "before")
    git(env, repo, "switch", "-q", "-c", "feature")
    first = commit("First!", "during", "Writer")
    git(env, repo, "switch", "-q", "main")
    start = commit("Target", None)
    git(env, repo, "switch", "-q", "feature")
    head = commit("Second", "finish")
    git(env, repo, "bundle", "create", home/"source.bundle", "--branches")
    return fixture(base, first, start, head)


def fixture(base, first, start, head):
    def version(identity, target, commits, line, stamp):
        diff = "@@ -1 +1 @@\n-before\n+" + line + "\n"
        patch = "diff --git a/story b/story\n--- a/story\n+++ b/story\n-before\n+" + line + "\n"
        file = dict(old_path="story", new_path="story", a_mode="100644", b_mode="100644",
                    new_file=False, deleted_file=False, renamed_file=False, generated_file=False,
                    collapsed=False, too_large=False, diff=diff)
        return dict(id=identity, project_id=8, merge_request_id=61, diff_type=1, stored_externally=False,
                    created_at=stamp, state="collected", real_size="1", base_commit_sha=base,
                    start_commit_sha=target, head_commit_sha=commits[0], patch_id_sha=ledger.digest(patch.encode()),
                    files_count=1, files=[file], commits_count=len(commits), commits=commits)

    position = dict(base_sha=base, start_sha=base, head_sha=first, position_type="text",
                    old_path="story", new_path="story", old_line=None, new_line=1)
    note = dict(id=91, noteable_id=61, noteable_type="MergeRequest", project_id=8,
                author_id=2, system=False, type="DiffNote", discussion_id=THREAD, note="First patch",
                created_at=OPEN, updated_at=DATE, resolved_at=DATE, resolved_by_id=1,
                position=position, original_position=position)
    return dict(id=61, iid=3, target_project_id=8, source_project_id=8, state="opened",
                title="Review story", author_id=1, created_at=OPEN, updated_at=DATE,
                source_branch="feature", target_branch="main", source_branch_sha=head,
                target_branch_sha=start, latest_merge_request_diff_id=87, inline_diff_ids=[84, 87],
                inline_diffs=[version(84, base, [first], "during", OPEN),
                              version(87, start, [head, first], "finish", DATE)],
                approvals=[dict(user_id=2, created_at=DATE)], notes=[note])


def stage(home, env, binary, row):
    tokens = {"operator": lab.operator(env, binary)}
    tokens.update({name: lab.local.create(env, binary, name) for name in ("owner", "reviewer", "outsider")})
    users, tree, manifest = home/"users.tsv", home/"export", home/"manifest.json"
    users.write_text("1\towner\n2\treviewer\n")
    tree.mkdir()
    reviews = tree/"merge_requests.ndjson"
    migration.rows(reviews, [row])
    relations = dict(project_members=migration.relation(200), merge_requests=migration.relation(61),
                     merge_request_notes=migration.relation(91),
                     merge_request_approvals=migration.relation("61:user:2"),
                     merge_request_diff_versions=migration.relation("61:84", "61:87"))
    manifest.write_bytes(ledger.encode(dict(format_version=1, projects=[dict(source_project=8, relations=relations)])))
    repo = ["import-repository", *OWNER, "--repos", home/"repos", "--source", home/"source.bundle",
            "--default-branch", "main", "--preserve-source-instance", "d06", "--preserve-source-project-id", "8"]
    pin = ledger.decode(migration.cli(env, binary, *repo, "--dry-run"))["snapshot_sha256"]
    ledger.hexadecimal(pin)
    migration.cli(env, binary, *repo, "--expect-snapshot", pin)
    common = [*OWNER, "--source-project", "8", "--users", users]
    members = tree/"project_members.ndjson"
    migration.rows(members, [dict(id=200, source_id=8, user_id=2, source_type="Project",
                                  access_level=30, created_at=OPEN)])
    migration.cli(env, binary, "import-project-members", *common, "--source", members)
    job = ["import-merge-requests", *common, "--repos", home/"repos", "--inline-diffs", "--source", reviews]
    audit = ["audit-project-export", *common, "--source", tree, "--manifest", manifest]
    return tokens, job, audit, relations, [reviews, manifest, members, users, home/"source.bundle"]


def metadata(env, repo, sha):
    fmt = "format:%H%x00%P%x00%s%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B"
    data = git(env, repo, "show", "-s", "--format="+fmt, sha)
    identity, parents, title, author, email, authored, committer, contact, committed, message = data.split("\0")
    authored = datetime.fromisoformat(authored).isoformat(timespec="milliseconds")
    created = datetime.fromisoformat(committed).isoformat(timespec="milliseconds")
    return dict(id=identity, short_id=identity[:8], parent_ids=parents.split(), title=title, message=message,
                author_name=author, author_email=email, authored_date=authored,
                committer_name=committer, committer_email=contact,
                committed_date=created, created_at=created, trailers={}, extended_trailers={})


def inspect(env, repo, row):
    git(env, repo, "fsck", "--strict", "--no-dangling")
    refs = git(env, repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    exact(refs.splitlines(), ["feature "+row["source_branch_sha"], "main "+row["target_branch_sha"]], "wrong tips")
    result = []
    for version in row["inline_diffs"]:
        base, start, head = (version[k+"_commit_sha"] for k in ("base", "start", "head"))
        exact(git(env, repo, "merge-base", start, head).strip(), base, "wrong base")
        commits = git(env, repo, "rev-list", base+".."+head).splitlines()
        exact(commits, version["commits"], "wrong commit chain")
        diff = git(env, repo, "diff", "--no-ext-diff", "--no-textconv", base, head)
        patch = "".join(line for line in diff.splitlines(True) if not line.startswith(("index ", "@@ -")))
        exact(ledger.digest(patch.encode()), version["patch_id_sha"], "wrong patch")
        exact(diff[diff.index("@@ -"):], version["files"][0]["diff"], "wrong hunk")
        result.append([metadata(env, repo, sha) for sha in commits])
    return result


def read(env, imported=True):
    migration_ci.read(env)
    counts = ledger.decode(lab.local.pg(env, COUNTS))
    if not imported:
        exact(counts[:9], [0]*9, "unexpected imported history")
        return counts
    exact(counts, [1]*6+[2, 2, 0, 3, [1, True], [1, True], [88, False]], "wrong totals or sequence")
    return ledger.decode(lab.local.pg(env, HISTORY))


def receipt(output, *, replay=False, preview=False):
    n = int(not replay)
    summary = (f"{n} merge requests imported, {1-n} previously imported, {n} comments imported; "
               "0 foreign requests, 0 unsupported requests, 0 notes and 0 external relations skipped; "
               "0 historical requests with unavailable patch or commits; 0 historical snapshots supplemented; "
               f"{n} exported approvals recorded, 0 unmapped approval identities skipped\n"
               f"{2*n} inline diff versions imported\n")
    exact(output.decode(), ("dry run: " if preview else "") + summary, "unexpected import or skip")


def verify_audit(check, relations):
    fields(check, dict(passed=True, problems=[]), "unsuccessful audit")
    for kind, expected in relations.items():
        matched = dict(verified={"matched": expected["records"]})
        exact(check["relations"][kind], dict(expected, outcomes=matched, source="present"), "missing coverage")


def sql_history(row, state):
    review, note = number(state["id"]), number(state["note"])
    record, = row["notes"]
    snapshot.require(review != row["id"] and note != record["id"], "expected reissued IDs")
    date = DATE.replace("Z", "+00:00")
    exact(state["source"], [8, 8, 61, 3, "owner", 91, "reviewer", record["note"], THREAD, True, "owner", date,
                            record["position"], record["original_position"], 2, "reviewer", date], "broken review link")
    for version, stored in zip(row["inline_diffs"], state["versions"], strict=True):
        file, = version["files"]
        raw = file["diff"].encode()
        digest = ledger.digest(raw)
        fields(stored, dict(id=version["id"], base_commit_sha=version["base_commit_sha"],
                            start_commit_sha=version["start_commit_sha"], head_commit_sha=version["head_commit_sha"],
                            created_at=version["created_at"].replace("Z", "+00:00"), blob=digest, digest=digest),
               "incorrect version or hunk")
        ledger.hexadecimal(stored["fingerprint"])
        segment = {k: v for k, v in file.items() if k != "diff"}
        fields(stored["metadata"], dict(files=[dict(segment, binary=False, offset=0, size=len(raw))],
                                        patch_id_sha=version["patch_id_sha"], real_size="1", state="collected"),
               "incorrect diff metadata")


def substitute(env, fault):
    # Reuse the earlier commit's fields, keeping the Git IDs and stored patch untouched.
    expression = "metadata"
    for field in SWAPS[fault]:
        expression = f"jsonb_set({expression},'{{commits,0,{field}}}',metadata #> '{{commits,1,{field}}}')"
    query = ("WITH control AS (UPDATE gitlab_review_external_diffs SET metadata="+expression+
             " WHERE version_id=87 RETURNING 1) SELECT count(*) FROM control")
    snapshot.require(lab.local.pg(env, query) == b"1", "missed control")


def reconcile(row, expected, state, details):
    records = []
    for version, commits, stored, detail in zip(row["inline_diffs"], expected, state["versions"], details, strict=True):
        actual = stored["metadata"]["commits"]
        exact([c["id"] for c in actual], version["commits"], "different SQL commit IDs")
        for index, (before, sql, api) in enumerate(zip(commits, actual, detail["commits"], strict=True)):
            exact(sorted(sql), sorted(before), "unexpected commit metadata")
            fields(api, sql, "SQL and API disagree")
            changes = sorted(k for k in before if ledger.encode(before[k]) != ledger.encode(sql[k]))
            records.append(dict(version=version["id"], index=index,
                                expected_sha256=ledger.digest(ledger.encode(before)),
                                observed_sha256=ledger.digest(ledger.encode(sql)), changed=changes,
                                disposition="changed" if changes else "restored"))
    return records


def check_api(fetch, row, state):
    def actor(user, name):
        fields(user, dict(id=number(state["actors"][name]), username=name), "wrong actor")

    review = fetch("")
    actor(review["author"], "owner")
    latest = row["inline_diffs"][-1]
    refs = {k+"_sha": latest[k+"_commit_sha"] for k in ("base", "start", "head")}
    fields(review, dict(id=state["id"], project_id=8, source_project_id=8, target_project_id=8, iid=3,
                        state="opened", title=row["title"], source_branch="feature", target_branch="main",
                        diff_refs=refs, sha=refs["head_sha"], user_notes_count=1, has_imported_approvals=True,
                        blocking_discussions_resolved=True, created_at=OPEN, updated_at=DATE), "incorrect review")
    thread = fetch("/discussions/"+THREAD)
    fields(thread, dict(id=THREAD, resolvable=True, resolved=True), "unresolved thread")
    note, = thread["notes"]
    actor(note["author"], "reviewer")
    actor(note["resolved_by"], "owner")
    fields(note, dict(id=state["note"], noteable_id=state["id"], noteable_iid=3, noteable_type="MergeRequest",
                      project_id=8, type="DiffNote", body=row["notes"][0]["note"], resolved=True,
                      position=row["notes"][0]["position"], resolved_at=DATE.replace("Z", "+00:00"),
                      created_at=OPEN, updated_at=DATE), "wrong note or diff position")
    vote, = fetch("/imported_approvals")
    actor(vote["user"], "reviewer")
    exact(vote["approved_at"], DATE, "wrong historical vote")
    fields(fetch("/approvals"), dict(approved=False, user_has_approved=False, approved_by=[]), "vote became active")
    details = []
    for summary, version in zip(fetch("/versions"), reversed(row["inline_diffs"]), strict=True):
        expected = dict(merge_request_id=state["id"], **{k: version[k] for k in SUMMARY})
        fields(summary, expected, "wrong version order or data")
        detail = fetch("/versions/"+str(version["id"]))
        fields(detail, dict(expected, diffs=version["files"]), "incorrect version content")
        details.append(detail)
    return details[::-1]


def observe(home, env, binary, tokens, row, expected, state):
    lab.local.verify_database(home, env)
    with rest_local.smoke.application(home, env, binary=binary, with_process=True) as (base, child):
        app = rest_local.Local(base, child)
        migration_ci.wait_workers(app, tokens["operator"])

        for name in ("owner", "reviewer", "outsider"):
            actor = rest_local.api(app, tokens[name], "/user")
            fields(actor, dict(username=name, id=number(state["actors"][name])), "unexpected API identity")
        member = "/projects/8/members/" + str(state["actors"]["reviewer"])
        fields(rest_local.api(app, tokens["owner"], member), dict(access_level=30), "wrong reviewer role")

        def fetch(path):
            result = client.exchange(app, tokens["reviewer"], REVIEW+path)
            exact(result["status"], 200, "review read denied")
            for token, status in ((tokens["outsider"], 404), (None, 401 if path else 404)):
                exact(client.exchange(app, token, REVIEW+path)["status"], status, "unexpected access")
            return result["body"]

        details = check_api(fetch, row, state)
        records = reconcile(row, expected, state, details)
        migration_ci.wait_workers(app, tokens["operator"])
    exact(read(env), state, "changed on restart")
    return records


def expected_state(clean, fault):
    if not fault:
        return clean
    changed = deepcopy(clean)
    current, previous = changed["versions"][1]["metadata"]["commits"]
    for field in SWAPS[fault]:
        snapshot.require(current[field] != previous[field], "ineffective control")
        current[field] = previous[field]
    exact(len(ledger.encode(changed)), len(ledger.encode(clean)), "unequal control sizes")
    return changed


def exercise(home, env, binary, digest, row, fault):
    expected = inspect(env, home/"source", row)
    tokens, job, audit, relations, files = stage(home, env, binary, row)
    pins = {path.name: ledger.digest(path.read_bytes()) for path in files}
    target = lab.local.pg(env, "SELECT target_project FROM gitlab_repository_import_projects "
                              "WHERE source_id=8 AND source_instance='d06'").decode()
    repo = home/"repos"/(str(UUID(target))+".git")
    before = read(env, imported=False)
    receipt(migration.cli(env, binary, *job, "--dry-run"), preview=True)
    exact(read(env, imported=False), before, "dry run changed destination")
    exact(inspect(env, repo, row), expected, "imported Git history differs")
    receipt(migration.cli(env, binary, *job))
    clean = read(env)
    sql_history(row, clean)
    # A self-consistent shortened source drops the version with the discussion.
    shorter = dict(row, inline_diff_ids=[87], inline_diffs=row["inline_diffs"][1:])
    migration.rows(home/"short.ndjson", [shorter])
    migration.cli(env, binary, *job[:-1], home/"short.ndjson", refusal=b"the imported inline diff version set changed")
    exact(read(env), clean, "changed on rejection")

    for phase in (None, fault):
        migration.verify_binary(binary, digest)
        lab.local.verify_database(home, env)
        if phase:
            substitute(env, phase)
        state = read(env)
        exact(state, expected_state(clean, phase), "unexpected state change")
        receipt(migration.cli(env, binary, *job), replay=True)
        verify_audit(ledger.decode(migration.cli(env, binary, *audit))["reconciliation"], relations)
        exact(read(env), state, "replay changed history")
        records = observe(home, env, binary, tokens, row, expected, state)
        changes = [r["changed"] for r in records]
        exact(changes, [[], sorted(SWAPS[phase]) if phase else [], []], "incorrect change set")
        exact(inspect(env, repo, row), expected, "imported Git objects changed")
        exact({p.name: ledger.digest(p.read_bytes()) for p in files}, pins, "changed source files")
    return records, pins, ledger.digest(ledger.encode(expected))


def run(binary, digest, candidate, fault=None):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(digest)
    migration.verify_binary(binary, digest)
    sources = {path: ledger.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
               for path in ("src/import_reviews.rs", "src/import_reviews/external_diffs.rs",
                            "src/import_reviews/external_diffs/inline.rs", "src/v4/review_versions.rs")}
    with lab.cluster() as (home, env):
        database = lab.local.verify_database(home, env)
        row = source(home, env)
        records, pins, history = exercise(home, env, binary, digest, row, fault)
    migration.verify_binary(binary, digest)
    return dict(kind="migration_review_versions", synthetic=True, candidate=candidate, candidate_files=sources,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), database=database,
                binary_sha256=digest, git_history_sha256=history, files=pins,
                records=records, exact=not any(r["changed"] for r in records), counterexample=fault, matched_retries=2,
                api_starts=2, verified_audits=2, paired=False, live_ce="not_run", blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, release=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--counterexample", choices=SWAPS)
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate, args.counterexample)
    except snapshot.CheckpointError:
        print('{"kind":"migration_review_versions","error":"unverified_observation","paired":false}')
        return 1
    except (OSError, http.client.HTTPException, KeyError, TypeError, IndexError, ValueError, RuntimeError,
            subprocess.SubprocessError):
        print('{"kind":"migration_review_versions","error":"invalid_input_or_lab_failure","paired":false}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(not result["exact"])


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
