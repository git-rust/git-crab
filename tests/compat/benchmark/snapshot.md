# PostgreSQL and bare Git checkpoint exercise

Run this synthetic recovery check as a non-root user on a dedicated Linux worker. It uses
real PostgreSQL and Git tools with two generated origins named `reference` and `candidate`.
It runs no application server. It takes no database URL, production path, backup file,
access token or container ID.

Put matching PostgreSQL 17 tools and Git on `PATH`. Use a short private scratch directory
on a filesystem with room for three initialized clusters. For a relocated installation set
`PGSHAREDIR` to the PostgreSQL 17 share directory. The commands below assume `TMPDIR` is
already set outside the checkout.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_snapshot --timeout 90
GITCRAB_SNAPSHOT_TEST=1 python3 -B tests/compat/benchmark/test_snapshot_pg.py -v
umask 077
python3 -B tests/compat/benchmark/snapshot.py --synthetic > "$(mktemp "$TMPDIR/d01-XXXXXX")"
```

The first command validates receipt handling without starting services. The opt-in suite
checks two independent restores from one backup, corrupts a generated Git bundle and
interrupts capture between the database and Git layers. The final command runs both
origins and prints JSON evidence only after both restores pass. A failure exits nonzero.
Keep the report private. The three integration tests skip during ordinary discovery.

## Checkpoint protocol

1. Create a fresh private directory for each origin. Start a child postmaster with a Unix
   socket in that directory and TCP disabled. Confirm its PID and data directory. Initialize
   a bare Git repository without shared object storage. Seed an account, project, issue,
   deleted project ID, pending effect, binary blob, two commits, branches and a tag. The
   last acknowledged database operation links the origin marker and the Git head.
2. Set new database sessions read-only. Require SQLSTATE `25006` on an attempted writer
   update, disable login for the sole ordinary writer and check that reconnecting fails.
   Check for remaining client sessions. Hide all refs from receive-pack and require a
   rejected local push. The supervisor retains administrative access for the export.
3. Record the WAL position, relational evidence, sequence, owner, Git object and ref digests,
   marker and pending effect. Run `pg_dump` and `git bundle create`. Recheck both graphs.
   Stop the source, park its directory, then commit a private manifest and an in-memory
   SHA-256 receipt. An interrupted or mismatched capture cannot authorize restoration.
4. Verify the trusted receipt, origin, exact store inventory and both read-only layers.
   Reject missing, additional, altered, linked or writable files. Start a different cluster
   with a fresh system identifier. Recreate only the synthetic login role, restore database
   ACLs and data in one transaction, then unbundle Git objects into an empty repository.
   Recreate the three expected refs, run `git fsck` and verify the graph and binary bytes.
5. Check native reads as the application role. Insert a new project with ID 3 after the
   deleted ID 2 and create a receiver-only Git ref. Stop and discard the receiver, then
   verify the original backup again. The outer temporary directory removes all generated
   stores when the exercise ends. SIGINT and SIGTERM unwind ordinary CLI execution.
   A host crash or SIGKILL still needs operator review.

The output includes per-origin manifest and layer digests, counts, source and receiver
system ID digests and elapsed nanoseconds for freeze, copy and restore. Restore includes
receiver initialization and verification. These durations are diagnostics for the
synthetic fixture and supply no GitCrab or GitLab performance baseline.

## Scope of the evidence

Only PostgreSQL and bare Git exist in this profile. Disabled entries, including Gitaly,
refer exclusively to the fixture topology. An unknown required store blocks acceptance.

For a separate native GitCrab readback use the
[F04 shard restore](fixtures.md#reset-one-candidate-shard-on-a-private-lab-host). It disables connections to
the source database and parks the original repository directory throughout the
receiver's reads, writes and restart. It rejects Git object pool fallback and
hard-linked files in the copied tree. Its two roles both use GitCrab.

The census of actual application volumes, HTTP and SSH ingress, scheduler and worker
fences, credential references, durable resume, queue replay and CE readback still
require integration with [E8](../../../tools/e8/exchange.md), the
[direct exchange](../db_swap/README.md) and the [benchmark ledger](ledger.md).
This exercise cannot certify either direction of a CE and GitCrab database swap.
