# D06 multi-project manifest and dry run

Exercise the [migration coordinator](../../../docs/migration.md#run-the-project-imports-together)
with an extension of the [restart fixture](migration.md). The three projects
include a renamed subgroup, a fork with an incoming review and shared users.
Two projects both have issue IID 1. Source number 400 identifies three
different objects across ID spaces.

| Object | Independent expectation |
| --- | --- |
| Account | The CE [ghost user](../../server/restricted_accounts.rs) has type 5 and source state active. The target must restrict and block it, omit the supplied email and profile, and grant no group or project membership. |
| Issue | Project 42, original issue 400, authored by the ghost. The comment is by the existing user. |
| Note | Project 43, original note 400 on issue 401, authored by the same ghost. |

The shared ghost preserves the attribution left by CE. The original deleted
user's identity cannot be recovered from it. The fixture accepts the loss of
one unsupported system note in each of the two projects. A successful preview
cannot establish that any record was imported.

## Reproduce

From the repository root, use a reviewed source commit and independently
retained SHA-256 for the corresponding executable. The client verifies the
digest before and after the exercise and reads selected candidate files from
local Git objects. Keep the build record separately.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_migration_manifest --timeout 90
python3 -B tests/compat/benchmark/migration_manifest.py \
  --candidate "$CANDIDATE_SHA" --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256"
```

The default run builds three disposable Git bundles and runs the actual
planner. It compares all manifest fields, including refs, subject mappings,
support classifications and permitted losses. Both previews must reproduce
the twelve stages, their target paths and exact dependencies. The input
tree, inventory, manifest and repository storage must remain unchanged.
The output identifies this mode with `database="not_run"`.

Five modified inventories must be blocked before a manifest is written.
The top-level name `api` is reserved. Project and namespace IDs cannot
repeat within their own types. A fork cycle must identify both projects.
An unsupported nonempty epics inventory must block the plan. The driver
compares the public counts to the subjects of the private findings.

The separate `--plan --check-namespace-ids` command must refuse an existing
account map, a ghost or missing personal namespace owner, and duplicate
account IDs. Removing the existing account map on another copy models three
fresh accounts. It reports two group collisions, two changed personal IDs
and one unlisted account. That copy never proceeds to import.

## Check the destination

Append `--native` to the second command for a private PostgreSQL 17 cluster
on a short Unix socket. Use a non-root account and a short private scratch
directory with at least 680 MiB free, as in the [snapshot guide](snapshot.md).
The driver accepts no database URL, service address or existing destination.

1. Provision the existing target user and repeat the preview. Check the
   logical database dump and file fingerprints before and after.
2. Run the actual import. Verify all twelve checkpoints, source identities,
   active memberships, paths, fork relationships, labels, scoped issues,
   comments, counters, Git refs and payloads. Independently inspect the
   restricted account and require empty CI and delivery tables.
3. Repeat the preview against the populated destination. A second import
   and a separate verification must resume every stage and leave the
   logical dump and files stable. Comparisons cover directory entries and
   file bytes. They exclude timestamps, modes and transient writes.

Exit 0 confirms the selected controls. Exit 1 indicates a failed check or
prerequisite. Exit 2 indicates invalid data or a lab failure. For a negative
control supply an incorrect 64-digit executable digest and expect exit 1
before fixture creation. The offline tests also replace an issue author,
a checkpoint result and a fork parent while keeping row counts equal.
All inputs are synthetic. No live CE, cross-engine parity or export round
trip is claimed.
