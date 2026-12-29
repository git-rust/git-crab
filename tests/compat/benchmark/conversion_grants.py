"""D05. Rehearse project identities, policies and grants on four synthetic Git histories."""
from datetime import datetime, timezone
import re

import conversion_copies as copies
import fixtures_local as lab
import ledger
import snapshot

READBACK = """
SELECT json_build_object(
    'projects', (SELECT json_agg(json_build_array(p.api_id,i.source_instance,i.source_id,p.owner,p.name)
                                 ORDER BY p.api_id)
                 FROM projects p FULL JOIN gitlab_repository_import_projects i ON p.id=i.target_project
                 WHERE p.ready OR p.id IS NULL),
    'receipts', (SELECT json_agg(json_build_array(p.api_id,m.source_container,m.source_member,m.source_user,
                                               m.username,m.access_level,
                                               to_char(m.source_created_at AT TIME ZONE 'UTC',
                                                       'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
                                 ORDER BY p.api_id,m.source_member)
                 FROM gitlab_member_imports m LEFT JOIN projects p ON p.id=m.project_id
                 WHERE m.expires_at IS NULL),
    'grants', (SELECT json_agg(json_build_array(api_id,actor,greatest(direct_level,group_level))
                               ORDER BY api_id,actor COLLATE "C") FROM project_membership),
    'counts', json_build_array((SELECT count(*) FROM projects),
                               (SELECT count(*) FROM gitlab_repository_import_projects),
                               (SELECT count(*) FROM gitlab_member_imports),
                               (SELECT count(*) FROM members)))
"""


def instant(value):
    ledger.require(isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[-+]\d{2}:\d{2})", value),
        "unverified grant time")
    return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def expected(folder, raw, plan, mapping):
    """The verified clone already enforces the owner, role and protection matrix."""
    pins = raw["exchange"]["checkpoint"]["sha256"]
    names = {uid: user for _, uid, user in plan["accounts"]}
    ledger.require(mapping == "".join(f"{uid}\t{names[uid]}\n" for uid in sorted(names)).encode(),
                   "unexpected account mapping")
    with copies.directory(folder) as parent:
        def read(name):
            content = copies.read(parent, name, small=True, required=True)
            ledger.require(ledger.digest(content) == pins["ce/" + name], "changed project input")
            return content

        files = copies.project_exports(read("repositories"))
        _, profiles = copies.protected_branches(parent, files, pins)
        rows = [ledger.decode(line) for line in read("members").splitlines()]
        grants = sorted([row["source_id"], names[row["user_id"]], row["access_level"]] for row in rows)
        ledger.require(read("grants") == "".join(f"{pid}\t{user}\t{level}\n" for pid, user, level in grants).encode(),
                       "different effective project grants")
    owners = {user for _, user, level in grants if level == 50}
    ledger.require(len(owners) == 1 and len(grants) == 8 and {pid for pid, _, _ in grants} == profiles.keys(),
                   "unexpected project set")
    owner, = owners
    projects = [[pid, raw["run_id"], pid, owner, f"d05-{pid}"] for pid in sorted(profiles)]
    # Personal owners have effective access through the namespace. Only non-owner grants have receipts.
    receipts = sorted([r["source_id"], r["source_id"], r["id"], r["user_id"], names[r["user_id"]],
                       r["access_level"], instant(r["created_at"])] for r in rows if r["access_level"] != 50)
    ledger.require(len(receipts) == 4, "wrong membership count")
    return dict(projects=projects, receipts=receipts, grants=grants, counts=[4, 4, 4, 4])


def reconcile(observed, plan):
    ledger.require(ledger.encode(observed) == ledger.encode(plan), "project identity or grant mismatch")


def repository(binary, folder, project):
    pid, run, _, owner, name = project
    return [str(binary), "import-repository", "--owner", owner, "--name", name, "--source-project", str(pid),
            "--protected-branches", folder/f"branches-{pid}", "--preserve-source-instance", run,
            "--preserve-source-project-id", str(pid)]


def stage(home, env, binary, folder, project):
    """Use only generated Git objects. Never unpack a captured repository into the operator's Git."""
    pid = project[0]
    repo = home/f"source-{pid}.git"
    snapshot.invoke(env, "git", "init", "--quiet", "--bare", "--initial-branch=main", repo)

    def git(*args, data=b""):
        options = ["-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture"]
        return snapshot.invoke(env, "git", "-C", repo, *options, *args, data=data).strip().decode("ascii")

    blob = git("hash-object", "-w", "--stdin", data=f"synthetic project {pid}\n".encode())
    tree = git("mktree", data=f"100644 blob {blob}\tREADME\n".encode())
    commit = git("commit-tree", tree, "-m", "Synthetic import control")
    git("update-ref", "refs/heads/main", commit)
    git("update-ref", "refs/heads/feature-02", commit)
    cmd = repository(binary, folder, project)
    receipt = ledger.decode(snapshot.invoke(env, *cmd, "--source", repo, "--dry-run"))["snapshot_sha256"]
    ledger.hexadecimal(receipt)
    snapshot.invoke(env, *cmd, "--source", repo, "--expect-snapshot", receipt)
    return receipt


def exercise(home, env, binary, folder, raw, accounts, mapping):
    lab.local.verify_database(home, env)
    plan = expected(folder, raw, accounts, mapping)
    users = home/"mapped-users.tsv"
    with users.open("xb") as stream:
        stream.write(mapping)
    staged = [(project, stage(home, env, binary, folder, project)) for project in plan["projects"]]
    for _ in range(2):
        lab.local.verify_database(home, env)
        reconcile(expected(folder, raw, accounts, users.read_bytes()), plan)
        for (pid, _, _, owner, name), _digest in staged:
            snapshot.invoke(env, str(binary), "import-project-members", "--owner", owner, "--name", name,
                            "--source-project", str(pid), "--source", folder/"members", "--users", users)
        reconcile(ledger.decode(lab.local.pg(env, READBACK)), plan)
    for project, digest in staged:
        snapshot.invoke(env, *repository(binary, folder, project), "--verify-target", "--expect-snapshot", digest)
    return dict(synthetic_repositories=4, checked_project_ids=4, member_receipts=4, effective_grants=8,
                import_rounds=2, archive_history_verified=False)
