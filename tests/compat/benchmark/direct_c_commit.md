# D04 native transaction control

The [Phase C archive](direct_c.md) contains masked response IDs and an
ActiveRecord update that intentionally rolls back. This control uses
synthetic GitCrab data to check what fresh PostgreSQL sessions and REST
clients can establish about a commit. It never sets `phase_c_verified`
or supplies a behavioral pass.

## Reproduce

Use the [local PostgreSQL prerequisites](snapshot.md), a short private
`TMPDIR` with room for two clusters and a dump, Git and an approved GitCrab
binary. Record its full source revision and independent SHA-256. The
driver compares the installed SQLx histories with migration files at the
selected revision. It cannot attest to the build process.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_direct_c_commit --timeout 90
driver=tests/compat/benchmark/direct_c_commit.py
args=(--candidate "$CANDIDATE_SHA" --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256")
python3 -B "$driver" "${args[@]}"
python3 -B "$driver" "${args[@]}" --counterexample counter
python3 -B "$driver" "${args[@]}" --counterexample note
```

All three invocations use fresh storage, private Unix sockets and loopback
HTTP. The command accepts no target address or credentials. The summary
omits account details, record IDs, response bodies and transaction numbers.

## Required observations

1. Create a private project with a main branch, a Reporter grant, two
   issues and a comment by the Reporter. Check the original API responses
   and native records. Stop the application and use the F04 cold checkpoint
   helpers to copy the repository tree and dump the database. Keep the
   original database closed to clients and its repositories parked through
   the receiver restart.
2. Restore onto an independent empty PostgreSQL 17 cluster. Compare the
   project UUID, public ID, issue and note IDs, authors, parent links,
   counters and sequences. Restored rows acquire new transaction IDs.
   Observe a fresh baseline on this cluster.
3. Insert an issue and deliberately roll it back. A separate connection
   must see the returned transaction as `aborted`. The insertion consumes
   global ID 3. No new issue or local IID remains.
4. Start GitCrab on the copy, reread the inherited objects and branch tip,
   then add a second Reporter comment to the original issue and create
   `Retest permissions`. Its global ID is 4 and its project IID is 3.
   Require both successful HTTP responses and committed row versions in
   an independent read-only session. The new issue and IID counter must
   share one transaction following the comment transaction.
5. Repeat the reads after a fresh GitCrab process starts. Every observed
   row version must survive. Check the original rows and repositories once
   the receiver has stopped. Comparing `xmin` with `pg_xact_status` assumes
   fresh clusters in their first transaction epoch. These checks do not
   generalize to old, frozen or wrapped transaction IDs.

Exit 0 means the native control passed. Each counterexample rewrites one
row with identical field values between processes. The API still returns
the expected data. Exit 1 and `changed_versions` containing only
`counter.1` or `notes.2` identify the replacement version. This reports
a later write, without implying data loss. Other observation failures
also exit 1. Invalid inputs and lab errors exit 2.

There is no Rails receiver, browser replay, PostgreSQL restart or crash
durability test. A real Phase C run still needs independent evidence on
the CE receiver.
