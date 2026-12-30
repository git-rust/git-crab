"""D05. Probe the account and public key import subset on a disposable native cluster."""
import argparse
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import conversion
import conversion_grants as grants
import conversion_copies as copies
import conversion_issue_counter as counter
import conversion_issue_history as history
import conversion_lfs as lfs
import conversion_upload as upload
import fixtures_local as lab
import lab_driver
import ledger
import snapshot


READBACK = """
SELECT json_build_object(
    'counts', json_build_array((SELECT count(*) FROM accounts),
                               (SELECT count(*) FROM gitlab_account_imports),
                               (SELECT count(*) FROM ssh_keys),
                               (SELECT count(*) FROM gitlab_ssh_key_imports)),
    'accounts', (SELECT json_agg(json_build_array(a.source_instance,a.source_user,u.username)
                                ORDER BY a.source_user)
                 FROM gitlab_account_imports a JOIN accounts u USING (username)
                 WHERE NOT (a.restricted OR u.blocked OR u.external OR u.instance_admin OR u.resource_bot)),
    'keys', (SELECT json_agg(json_build_array(i.source_instance,i.source_key,i.source_user,
                                              k.username,k.title,k.public_key,k.fingerprint)
                             ORDER BY i.source_key)
             FROM gitlab_ssh_key_imports i JOIN ssh_keys k ON k.id=i.key_id
             WHERE k.fingerprint=i.fingerprint AND NOT k.deploy AND k.expires_at IS NULL
               AND k.usage_type='auth_and_signing'),
    'removed', (SELECT coalesce(json_agg(json_build_array(source_instance,source_key,source_user,fingerprint)
                                          ORDER BY source_key),'[]'::json)
                FROM gitlab_ssh_key_imports WHERE key_id IS NULL),
    'ids', (SELECT json_agg(key_id ORDER BY source_key) FROM gitlab_ssh_key_imports))
"""


REMOVE_ONE = """
WITH removed AS (
    DELETE FROM ssh_keys WHERE NOT deploy
      AND id=(SELECT key_id FROM gitlab_ssh_key_imports ORDER BY source_key LIMIT 1)
    RETURNING 1
)
SELECT count(*) FROM removed
"""


def expected(folder, raw):
    run = raw["run_id"]
    pins = raw["exchange"]["checkpoint"]["sha256"]

    def rows(name):
        with copies.directory(folder) as fd:
            data = copies.read(fd, name, small=True, required=True)
        ledger.require(ledger.digest(data) == pins["ce/" + name], "changed import input")
        return [ledger.decode(line) for line in data.splitlines()]

    names = {row["id"]: row["username"] for row in rows("accounts")}
    accounts = sorted([run, uid, name] for uid, name in names.items())
    keys = sorted([run, row["id"], row["user_id"], names[row["user_id"]], row["title"],
                   row["key"].rsplit(" ", 1)[0], "SHA256:" + row["fingerprint_sha256"].rstrip("=")]
                  for row in rows("keys"))
    # The fifth account is the local initializer. It has no imported identity.
    return dict(counts=[5, 4, 3, 3], accounts=accounts, keys=keys, removed=[])


def reconcile(observed, plan):
    ledger.fields(observed, ("counts", "accounts", "keys", "ids", "removed"))
    ids = observed.pop("ids")
    ledger.require(ledger.encode(observed) == ledger.encode(plan), "identity or key mismatch")
    ledger.require(isinstance(ids, list) and len(ids) == 3 and all(isinstance(k, str) and k for k in ids)
                   and len(set(ids)) == 3, "missing or duplicate target IDs")
    return ids


def imports(home, env, binary, folder, raw, plan):
    def apply(action, name):
        return snapshot.invoke(env, str(binary), action, "--source-instance", raw["run_id"], "--source", folder/name)

    mapping = apply("import-accounts", "accounts")
    first = None
    for _ in range(2):
        apply("import-ssh-keys", "keys")
        ids = reconcile(ledger.decode(lab.local.pg(env, READBACK)), plan)
        ledger.require(first is None or ids == first, "reimport replaced a key")
        first = ids

    # Simulate a local removal only in this probe's disposable cluster.
    lab.local.verify_database(home, env)
    ledger.require(lab.local.pg(env, REMOVE_ONE) == b"1", "unexpected removal count")
    key = plan["keys"][0]
    remaining = dict(plan, counts=[5, 4, 2, 3], keys=plan["keys"][1:], ids=[None, *first[1:]],
                     removed=[key[:3] + [key[-1]]])

    def check_removal():
        observed = ledger.decode(lab.local.pg(env, READBACK))
        ledger.require(ledger.encode(observed) == ledger.encode(remaining), "removed or surviving key mismatch")

    check_removal()
    ledger.require(ledger.encode(expected(folder, raw)) == ledger.encode(plan), "changed replay input")
    apply("import-ssh-keys", "keys")
    check_removal()
    return mapping


def exercise(checkpoint, executable, e8, source, binary, driver, attempt, *,
             project_grants=False, project_upload=False, project_lfs=False, upload_api=False, lfs_api=False,
             project_issues=False, issue_counter=None):
    ledger.require(issue_counter is None or (project_issues and issue_counter in counter.MODES),
                   "issue counter requires project issues")
    ledger.require(not (project_lfs and project_grants), "choose one registry history")
    ledger.require(not lfs_api or project_lfs, "LFS API requires project LFS")
    ledger.require(not upload_api or project_upload, "upload API requires project upload")
    ledger.require(not project_upload or project_grants, "project upload requires project grants")
    ledger.require(not project_issues or project_grants, "project issues require project grants")
    ledger.require(not (project_issues and upload_api), "use distinct API rehearsals for fresh accounts")
    raw, _, _ = copies.stages.read_e8(source, binary, e8)
    sqlx = lab_driver.sqlx_digest(source)
    with tempfile.TemporaryDirectory(prefix="d05-") as tmp:
        root = Path(tmp).resolve()
        ledger.require(not root.is_relative_to(ledger.ROOT), "use private scratch")
        destination = root/"copy"
        result = copies.clone(checkpoint, destination, e8, source, binary, driver, attempt)
        folder = destination/"inputs/ce"
        plan = expected(folder, raw)
        high = counter.read_source(folder, raw, history.plan(folder, raw, plan)) if issue_counter else None
        attachment = upload.plan(folder.parent, raw, plan) if project_upload else None
        registry = lfs.plan(root, folder.parent, raw, plan) if project_lfs else None
        # Only execute the operator-selected build, never a file from the checkpoint.
        path = executable.resolve(strict=True)
        ledger.require(path.is_file() and not path.is_relative_to(checkpoint.resolve()), "invalid executable")
        selected = root/"forge-server"
        shutil.copyfile(path, selected)
        conversion.verify_binary(selected, binary)
        selected.chmod(0o500)
        with lab.cluster() as (home, env):
            lab.local.create(env, selected, "initializer")
            lab.local.verify_database(home, env)
            pg = ledger.decode(lab.local.pg(env, lab_driver.runtime_probe.NATIVE_QUERY))
            ledger.require(pg["successful"] is True and pg["sqlx_sha256"] == sqlx, "different SQLx history")
            mapping = imports(home, env, selected, folder, raw, plan)
            if project_grants:
                result["project_grants"] = grants.exercise(home, env, selected, folder, raw, plan, mapping)
            if project_issues:
                result["project_issues"] = history.exercise(home, env, selected, folder, raw, plan, mapping,
                                                            high=high, mode=issue_counter)
            if registry is not None:
                result["project_lfs"] = lfs.exercise(home, env, selected, folder, raw, plan, mapping, registry,
                                                     api=lfs_api)
            if attachment is not None:
                result["project_upload"] = upload.exercise(home, env, selected, attachment, mapping, api=upload_api)
        copies.verify(destination/"inputs", e8, source, binary, driver, attempt)
        copies.verify(checkpoint, e8, source, binary, driver, attempt)
    return dict(result, diagnostic="account_ssh_import", candidate=source, binary_sha256=binary,
                sqlx_sha256=sqlx, key_imports=3, stable_ids=True,
                removed_keys=1, removal_preserved=True, paired=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("source", "binary", "driver", "attempt"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--e8", nargs=2, metavar=("FILE", "SHA256"), required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--project-grants", action="store_true", help="import grants on generated Git repositories")
    parser.add_argument("--project-issues", action="store_true", help="import and edit the UI history with --project-grants")
    parser.add_argument("--issue-counter", choices=counter.MODES, help="check the deleted IID with --project-issues")
    parser.add_argument("--project-upload", action="store_true", help="check the attachment with --project-grants")
    parser.add_argument("--upload-api", action="store_true", help="replay attachment aliases and deletion after restart")
    parser.add_argument("--project-lfs", action="store_true", help="rehearse the frozen LFS registry history")
    parser.add_argument("--lfs-api", action="store_true", help="fetch imported LFS content across a restart")
    args = parser.parse_args(argv)
    try:
        result = exercise(args.checkpoint, args.executable, copies.stages.read(args.e8),
                          args.source, args.binary, args.driver, args.attempt, project_grants=args.project_grants,
                          project_upload=args.project_upload, project_lfs=args.project_lfs,
                          upload_api=args.upload_api, lfs_api=args.lfs_api, project_issues=args.project_issues,
                          issue_counter=args.issue_counter)
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError, AttributeError, RuntimeError,
            snapshot.CheckpointError, subprocess.SubprocessError):
        print(json.dumps(dict(invalid=True, behavioral_passes=0, release=False)))
        return 2
    print(json.dumps(result))
    if args.issue_counter and not result["project_issues"]["deleted_iid_reservation_verified"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
