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
python3 -B scripts/compat.py run compat.benchmark.test_migration_verify --timeout 90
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

## Verify an incomplete migration

The native driver also checks the [verification contract](../../../docs/migration.md#run-the-project-imports-together)
after each of the 12 importer writes. Before invoking `--verify-only`, it
sets the fixture's stop count to -1. This allows an accidental checkpoint
insert to succeed and become visible to the test. The next normal import
re-arms the fault one stage later.

Each verification must exit unsuccessfully and identify the first missing
checkpoint by object and stage. Its private report must say `incomplete`,
keep `ready_for_rehearsal` false and leave all projects unverified. All
steps in this invocation remain pending because the coordinator checks for
missing checkpoints before marking earlier steps resumed. For example, the
last verification must report `missing checkpoint for project:42 merge_requests`
while the database already contains the merge request and 11 checkpoints.

At that last interruption the driver makes ten more attempts. Each of the
following changes is tested once with `--verify-only` and once with a normal
resume, following the [coordinator regression](../../server/run_migration.rs#L669-L694).

| Changed input | Required rejection |
| --- | --- |
| Existing account mapping | Modified file since approval |
| Label title with the same byte length | Modified file since approval |
| Additional releases file | File absent from the approved manifest |
| Another existing, empty repository directory | Different storage, no report and directory stays empty |
| Incorrect approval digest | Manifest digest mismatch before report creation |

Each source change uses a separate copy. After every refusal the driver
compares the logical PostgreSQL dump, the manifest and the directory entries
and file bytes under the original snapshot and repository root. At each
boundary it also rereads all SQL receipts and checkpoint identities before
allowing the next import. The normal resume, retry and final successful
verification still use the original inputs.

Inspect `boundaries.interrupted_verification` in the native or allocation
result. It records the 12 missing checkpoints and the last entry also lists
the ten rejection cases and modes. The digest of each available JSON report
uses canonical serialization. The comparison excludes filesystem timestamps
and permissions. The [offline controls](test_migration_verify.py) include
a changed database with a plausible refusal report and an unexpected file
in the alternate storage. Both must fail.

The separate [manifest and dry-run checks](migration_manifest.md) add a restricted
historical author, overlapping numeric identities and explicit planner refusals.

## Portable issue round trip

[Export a private project and import it on a clean receiver](migration_roundtrip.py).
This D06 case covers GitCrab's portable 0.2.4 archive and native CLI,
independently of CE, E8 and the interrupted coordinator. Use the same
short private scratch and independently approved executable as above.
The diagnostic starts two disposable PostgreSQL 17 clusters in succession.
Both GitCrab processes bind to loopback. It accepts no address, credentials,
input archive or database settings.

```bash
umask 077
python3 -B scripts/compat.py run compat.benchmark.test_migration_roundtrip --timeout 90
driver=tests/compat/benchmark/migration_roundtrip.py
args=(--binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256" --candidate "$CANDIDATE_SHA")
python3 -B "$driver" "${args[@]}"
python3 -B "$driver" "${args[@]}" --counterexample wrong_author
python3 -B "$driver" "${args[@]}" --counterexample wrong_link
```

The sender provides two Git commits on two branches. The owner and one
Developer open one issue each through REST. They comment on each other's
issues in reverse order. The driver downloads the [actual export](../../../src/v4/portable/archive.rs),
checks the project and IID counter, and bounds the archive entries. It
compares [the issue rows](../../../src/v4/portable/issues.sql) and member
record with API reads and the sender's SQL rows. It retains only the selected
files for the next import. The sender shuts down before the receiver starts.

The receiver creates the accounts in reverse order and uses the sender's
account mapping. It imports the downloaded Git bundle after a dry run,
then imports project members and issues twice from the unchanged NDJSON.
Both user IDs and both note IDs must change. The driver checks the original
project ID and issue IIDs, note parents, receipt targets, timestamps, role,
visibility and author identities. It verifies both Git tips and file bytes.
The five CI and delivery tables checked by the
[boundary audit](migration_boundaries.py) must stay empty on the receiver
at each observation.

The receiver exports the project again. The comparison converts native IDs
back to the sender's identity space and checks each issue, note and grant
separately. Each note digest covers its own author and actual parent.
A [strict audit](../../../docs/migration.md#check-that-nothing-was-lost)
with an independently built manifest must agree on every record. The
membership outcome carries only a target ID, so the two exports provide
the independent membership content check.

* Exit 0 requires five restored records, unchanged import counts and a
  passing strict audit. Keep the executable, candidate, driver, manifest,
  Git refs and both archive digest pins with the private build record.
* Each counterexample must exit 1 with `exact=false`, `unchanged_counts=true`,
  `strict_audit_passed=false` and exactly two changed notes. Both require
  a successful strict audit before the fault. The driver then swaps either
  the two commenters or the two parent links in the disposable receiver.
  In the first case, numeric author IDs can match the sender even though
  they identify different people. Check the structured result. Exit 1
  with `unverified_observation` does not confirm the intended failure.
* Exit 2 indicates invalid data or a lab failure. Raw CLI details, tokens,
  usernames, comments and archives stay private.

No project feature settings, account credentials or other relations are
re-imported here. Archive timestamps can vary across runs. The comparison
is per object within each run. This case grants zero behavioral passes
and leaves other portable formats and live CE comparison outstanding.
