"""Rehearse the two deleted-branch reviews without retaining either proposal."""
from dataclasses import dataclass
import json

from ce_lab import require
import ce_review_control as control


@dataclass(frozen=True, repr=False)
class Case:
    row: dict
    scope: str
    repository: list
    load: list
    audit: list


def fixture(directory, kind):
    """Match the independent CE and Git identities before testing a rejected import."""
    source = directory / ("blocked-" + kind)
    record = source / "review.ndjson"
    row = json.loads(record.read_text())
    project, origin = row["target_project_id"], row["source_project_id"]
    fork = kind == "fork"
    require(type(origin) is int and origin > 0 and (origin != project) == fork)
    author, reviewer = control.source_users(source, row, blocked=True)
    versions = control.version_targets(source, row)
    require(control.same_payload([v["id"] for v in row["inline_diffs"]], row["inline_diff_ids"]))
    users = source / "users.tsv"
    users.write_text(f"{author}\trollbackpeer\n{reviewer}\towner\n")
    name = "review-upstream" if fork else "review-local"
    target = ["--owner", "owner", "--name", name]
    args = [*target, "--source-project", str(project), "--users", users]
    if fork:
        mapping = source / "projects.tsv"
        mapping.write_text(f"{project}\towner/{name}\n{origin}\trollbackpeer/review-fork\n")
        args.extend(["--projects", mapping])
    tree = source / "audit"
    tree.mkdir()
    (tree / "merge_requests.ndjson").write_bytes(record.read_bytes())
    manifest = source / "manifest.json"
    relations = {"merge_requests": control.inventory([row["id"]]),
                 control.VERSIONS: control.inventory(versions),
                 "merge_request_state_events": control.inventory([row["resource_state_events"][0]["id"]]),
                 "merge_request_notes": control.inventory([n["id"] for n in row["notes"]])}
    manifest.write_text(json.dumps({"format_version": 1,
                                    "projects": [{"source_project": project, "relations": relations}]}))
    repository = ["import-repository", *target, "--default-branch", row["target_branch"],
                  "--source", source / "review.bundle"]
    load = ["import-merge-requests", *args, "--source", record, "--inline-diffs"]
    if fork:
        load.extend(["--actor", "owner"])
    audit = ["audit-project-export", *args, "--source", tree, "--manifest", manifest]
    return Case(row, f"/api/v4/projects/owner%2F{name}", repository, load, audit)


def reject(cli, case, repos):
    """The CLI stops on the first failure. The preflight records both heads separately."""
    row = case.row
    fork = row["source_project_id"] != row["target_project_id"]
    first = row["inline_diff_ids"][0]
    message = ("unsupported inline diff history for a fork" if fork else
               f"closed review diff version {first} is not reachable through project branches or tags")
    for options in (["--dry-run"], []):
        result = cli(*case.load, "--repos", repos, *options, check=False)
        require(result.returncode > 0 and message.encode() in result.stderr)
    result = cli(*case.audit, check=False)
    report = json.loads(result.stdout)["reconciliation"]
    require(result.returncode > 0 and report["passed"] is False)
    expected = {"unsupported": {"unsupported_fork_inline_history": 1}} if fork else {"absent": {"no_import_receipt": 1}}
    for key in ("merge_requests", "merge_request_state_events"):
        require(control.same_payload(report["relations"][key]["outcomes"], expected))
    if not fork:
        missing = control.inventory(f"{row['id']}:{version}" for version in row["inline_diff_ids"])
        require(control.same_payload(report["relations"][control.VERSIONS], missing | {
            "source": "present", "outcomes": {"absent": {"no_import_receipt": 2}}}))


def target(directory, env, binary):
    """Keep these empty targets separate from the retained review and the issue database."""
    from ci_migration_drain import smoke
    from ce_package_import import api, request

    env = env.copy()

    def cli(*command, check=True):
        return smoke.run(binary, *command, env=env, check=check)

    cases = [fixture(directory, kind) for kind in ("local", "fork")]
    local, fork = cases
    tagged = json.loads((directory / "review.ndjson").read_text())
    rows = (local.row, fork.row, tagged)
    require(local.row["iid"] == fork.row["iid"] and len({row["id"] for row in rows}) == 3
            and len({fork.row["source_project_id"], *(row["target_project_id"] for row in rows)}) == 4
            and len({version for row in rows for version in row["inline_diff_ids"]}) == 6)
    attempts = 0
    backup = directory / "blocked-backup"
    for phase in ("converted", "restored"):
        root = directory / ("blocked-" + phase)
        root.mkdir()
        repos = root / "repos"
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            if phase == "converted":
                owner, peer, outsider = [cli("create-user", user).stdout.decode().strip()
                                         for user in ("owner", "rollbackpeer", "outside")]
                for case in cases:
                    cli(*case.repository, "--repos", repos)
                with smoke.application(root, env, binary=binary) as base:
                    readers = control.reader_ids(base, owner, peer, outsider)
                    for case in cases:
                        api(base, owner, case.scope + "/members", "POST", {"user_id": readers[1], "access_level": 30}, 201)
                    api(base, peer, fork.scope + "/fork", "POST", {"path": "review-fork"}, 201)
            else:
                cli("restore", "--source", backup, "--repos", repos)
            for case in cases:
                reject(cli, case, repos)
                attempts += 1
            counts = smoke.run("psql", "-XAtq", "-v", "ON_ERROR_STOP=1", dsn, "-c",
                               "SELECT (SELECT count(*) FROM reviews), (SELECT count(*) FROM review_diff_versions), "
                               "(SELECT count(*) FROM gitlab_review_external_diffs), (SELECT count(*) FROM review_threads), "
                               "(SELECT count(*) FROM review_comments), (SELECT count(*) FROM gitlab_review_imports)",
                               env=env)
            require(counts.stdout.strip() == b"0|0|0|0|0|0")
            with smoke.application(root, env, binary=binary) as base:
                require(control.reader_ids(base, owner, peer, outsider) == readers)
                child = api(base, peer, "/api/v4/projects/rollbackpeer%2Freview-fork")
                require(child["visibility"] == "private"
                        and child["forked_from_project"]["id"] == api(base, peer, fork.scope)["id"])
                for case in cases:
                    path = case.scope + "/merge_requests"
                    for token in (owner, peer):
                        require(api(base, token, case.scope)["visibility"] == "private")
                        require(api(base, token, path) == [])
                        require(request(base, token, path + f"/{case.row['iid']}")[0] == 404)
                    require(request(base, outsider, path)[0] == 404)
            if phase == "converted":
                cli("backup", "--repos", repos, "--destination", backup)
    return {"local_missing_heads": len(local.row["inline_diff_ids"]),
            "fork_missing_heads": len(fork.row["inline_diff_ids"]), "rejected_previews": attempts,
            "rejected_writes": attempts, "failed_strict_audits": attempts}
