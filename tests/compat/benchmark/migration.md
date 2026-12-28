# Restartable project import

D06 exercises GitCrab's [migration coordinator](../../../docs/migration.md#run-the-project-imports-together).
The input is synthetic and follows the project’s
[coordinator test](../../server/run_migration.rs). The fixture declares FOSS CE
19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d` for the capture format.
No running CE or native database swap is involved.

## Run locally

Use an independently approved local GitCrab build and its recorded SHA-256.
Keep the build log and source revision with the result. Follow the
[snapshot prerequisites](snapshot.md), including a short private scratch
directory. The native run needs at least 680 MiB free and a non-root account.
A separate process starts for each coordinator step and rechecks the binary.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_migration --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_migration_boundaries --timeout 90
python3 -B tests/compat/benchmark/migration.py \
  --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256" --native
```

Omit `--native` for an offline `plan-migration` and `run-migration --plan`
check only. In this mode `database` stays `not_run`. The native mode owns one
PostgreSQL cluster on a private Unix socket and three Git bundles. It
creates one synthetic account before planning to test the existing-account
mapping. It discards the generated credential. The CLI accepts no connection
settings, target path or external snapshot.

## Evidence

- Project 42 owns a label and receives a merge request from fork 44. Project
  43 belongs to a renamed subgroup. Its original path must still resolve.
  Projects 42 and 43 both have issue IID 1 with distinct source IDs, authors
  and comments. Each issue includes one explicitly unsupported system note.
- The driver requires all 12 stages in dependency order. A second preview
  with the disposable database configured must leave its logical dump
  unchanged and create no target repository directory.
- A trigger on the disposable checkpoint table refuses the next checkpoint
  once the importer has returned successfully. Each invocation moves the
  fault one step later and restarts the coordinator process. The test
  checks report progress, committed writes and the complete checkpoint set
  at every boundary. It never removes or fabricates a checkpoint.
- After the final restart the test checks preserved project IDs, canonical
  and old paths, SQL receipts, authors, note links, issue counters, fork and
  review relationships, label, event table counts, Git HEAD, refs, object
  integrity and payload digests. A fresh approval digest for a manifest
  with an extra newline must still be refused by the existing migration run.
- A second import must resume every stage. Only a separate `--verify-only`
  may authorize rehearsal. Both invocations must leave the complete logical
  dump and repository identities stable. Dumps and raw reports stay inside
  the temporary run. The JSON summary contains only fixture results.

A zero exit covers the selected path. Exit 1 denotes a failed check or unmet
prerequisite. Exit 2 denotes invalid input or a lab failure. This is a
controlled checkpoint failure with a live database. Power loss, receiver
restart, full export round trips, deleted actors, CI artifacts and independent
HTTP reads remain separate checks.

## Verify durable writes before acknowledgement

[The boundary audit](migration_boundaries.py) reads the target through one
read-only PostgreSQL statement after each interrupted command and again after
the final resume. For each of the first twelve observations, exactly one more
stage must have committed its writes than has a checkpoint. At the final
observation all twelve stages must be acknowledged.

Each read joins source receipts to native accounts, group paths and grants,
project routes, membership levels, labels, scoped issues and notes, the fork
and its merge request. Unfiltered table counts catch extra rows. CI jobs,
pipelines and delivery tables must remain empty. A changed native identity
or replaced checkpoint timestamp on the next read fails even when all counts
agree. Replacing the project 42 issue author or granting the wrong access
level also fails before the coordinator can hide the error on a retry.

The audit checks the run's manifest, executable and canonical storage path.
It derives checkpoint inputs from the approved fixture files and results from
the expected account map and Git snapshot bytes. The offline controls also
clone each fixture bundle and recompute its result from Git's actual HEAD
and ordered refs. A missing result or an unexpected result on a relation
stage fails the check.

Both the native run and [allocation follow-up](migration_allocation.md) emit
`boundaries.observations`. Each entry includes stage counts, the number of
verified object rows and a digest of the observed projection. The run path,
timestamps and native identifiers stay in memory during the audit. Earlier
summary-only reports lack these observations and require a new run. These
checks cover committed database state at the observed boundaries. They do
not measure effects created and removed between reads.
