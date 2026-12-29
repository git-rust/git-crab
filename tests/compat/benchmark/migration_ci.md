# D06 imported CI history after restart

The [native probe](migration_ci.py) exercises the [CI history import
contract](../../../docs/migration.md#import-ci-history) with a disposable
private project on PostgreSQL 17. It follows the
[server fixture](../../server/ci_history_import.rs) and builds synthetic
NDJSON in the [export format](../../../scripts/export-project-ci-history.sql).
It runs GitCrab locally and makes no CE, DB Swap or Runner claim.

## Run

Follow the [D06 prerequisites](migration.md#run-locally). Provide an
approved executable, its independently recorded digest and full commit.
Use a short private temporary directory outside the checkout. The driver
creates the database, repositories, credentials and both loopback servers.
The servers run one at a time. No external URL or database is accepted.

```bash
umask 077
python3 -B scripts/compat.py run compat.benchmark.test_migration_ci --timeout 120
driver=tests/compat/benchmark/migration_ci.py
args=(--candidate "$CANDIDATE_SHA" --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256")
python3 -B "$driver" "${args[@]}"
python3 -B "$driver" "${args[@]}" --counterexample archive
python3 -B "$driver" "${args[@]}" --counterexample trace
python3 -B "$driver" "${args[@]}" --counterexample junit
```

## Verification

The fixture imports two completed pipelines on the same Git commit. They
have different actors and triggers, identical job names and two equally
sized but distinct payloads of each kind. Job 71 has an archived log.
Job 72 has a separate pending log. Each JUnit report contains two gzip
members. Original pipeline IIDs 17 and 18 survive. The receiver reissues
global pipeline and job IDs.

Both preflight and import must reject a pending trace linked to the wrong
pipeline. After a successful import they must also reject a substituted
ZIP, its replacement with a refreshed source hash, and a substituted
pending log. Each refusal must identify the specific source record.
The probe compares native rows and sequence state around the attempts.

Two unchanged replays must return the expected pipeline and job mappings.
After each replay, wait for the CI and schedule workers to complete a
cycle. Check zero queue depths, terminal states, empty scripts, no runner
or job token, no new pipeline or job IDs and no recorded deliveries.
Check delivery sequences too, since an empty table alone can miss consumed
events. The test samples this isolated database without an external
webhook receiver.

Read the branch tips and Git objects. Compare the import receipt fingerprint,
pipeline actor, timestamps, parent IDs, stored job tags, sorted REST tags,
and report cases and build IDs. Across the two starts, require 16 successful
Reporter downloads covering archives, their individual files, logs and
JUnit reports. Check 32 denials for an outsider and an anonymous reader.
The owner must receive 16 history-specific refusals for pipeline retry
and cancellation and job retry and play.

## Counterexamples and limits

A replay can match its original source receipt while local bytes differ.
Each counterexample swaps one pair of stored payloads between the jobs
before the second replay. For ZIP and JUnit, swap the stored digest with
the bytes. All row counts, sizes and stored digest checks still agree.
Check the original per-job hashes against SQL and the actual downloads.

* Exit 0 requires `exact=true` and six restored records.
* Each counterexample must exit 1 with `exact=false` and exactly two
  changed records of the requested kind. An error without these records
  does not demonstrate the intended mismatch.
* Exit 2 indicates invalid data or a lab error. Retain the build record,
  Git refs digest, file pins and redacted per-job outcomes with the run.

This probe covers two completed branch pipelines. It leaves tag and
schedule imports, child pipelines, live CE export and paired replay open.
No case grants behavioral passes.
