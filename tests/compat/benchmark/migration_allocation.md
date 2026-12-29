# First writes after a coordinated project import

D06 checks [the supported import contract](../../../docs/migration.md#run-the-project-imports-together).
Project IDs and project-local IIDs survive the import. Native global IDs
for issues, merge requests and accounts must agree with the database
receipts and the REST responses. Different record types may share a number.

| Operation | Fixture and interpretation |
| --- | --- |
| [Direct B](direct_b.md) and [direct C](direct_c.md) | The opposite application receives the other product's storage without a converter. Neither application runs against an opposite-origin database here. |
| [E8](conversion.md) | Conversion depends on the migration history and supported adapters. This test invokes no converter. |
| [D06 import](migration.md) | The native GitCrab schema receives synthetic account, project and relation data plus Git bundles through the application migration CLI. This test continues on that same native target after verification. |

## Run

Follow the [D06 prerequisites](migration.md). Use a short private scratch
directory with at least 680 MiB free, a non-root account and PostgreSQL 17.
Use an approved executable and keep its build record, full source revision
and independently obtained SHA-256. The script fingerprints selected
candidate files in local Git. It cannot prove how the executable was built.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_migration_allocation --timeout 90
python3 -B tests/compat/benchmark/migration_allocation.py \
  --candidate "$CANDIDATE_SHA" --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256"
```

The manual driver owns a fresh PostgreSQL cluster on a private Unix socket,
the repository directory and two successive GitCrab processes on loopback.
It accepts no destination or external account. The existing synthetic
account created for the importer supplies its own temporary credential
in memory. The original D06 command never starts the HTTP service.

## Required observations

1. Run the 12 checkpoint interruptions and their [verification and changed-input
   checks](migration.md#verify-an-incomplete-migration), replay checks, changed
   manifest refusal and final verification before starting the API.
2. Read the PostgreSQL account and object receipts. Match both users,
   issues in projects 42 and 43, their imported notes and the fork MR in
   project 42 by project ID, local IID, native ID, author and source.
   Check the fork's actual head against the captured Git object.
3. Reconstruct the next project ID using both `last_value` and `is_called`
   on the native project sequence. Require a value above all preserved IDs.
   Creating a private project through REST must allocate that ID.
4. Create issue IID 2 in each existing project, create a new branch by
   adding an inert file with a skip-CI message, then open MR IID 2.
   Check each successful response against SQL, including the independent
   issue and review counters. Re-read all six items, the two original
   notes and both MR heads. The second head comes from the bare repository.
5. Stop GitCrab, start a new process and repeat the reads against the same
   target. Any dropped or changed original ID, reassigned receipt, wrong
   author, stale counter, duplicate global ID within a type or changed
   branch head fails the check. For example, the offline tests substitute
   source user 20 for an existing target user and keep all counts equal.

Exit 0 covers these native import observations only. Exit 1 means a rejected
prerequisite or failed expectation. Exit 2 means invalid input or a lab
failure. Neither PostgreSQL restart nor live CE export, direct DB Swap,
E8 or a performance comparison is exercised. All paired legs remain blocked.
