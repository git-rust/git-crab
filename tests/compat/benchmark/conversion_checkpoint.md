# D05 synthetic checkpoint predicates

This diagnostic exercises two read-only E8 functions against disposable PostgreSQL data. It complements [conversion.py](conversion.md), which checks a selected executable and its D02 history. The tests here use a candidate **source** revision. They do not execute a candidate binary or import a D02 archive.

## Run

Use the [snapshot prerequisites](snapshot.md), Bash, awk, sha384sum, local Git objects and a short private scratch directory with at least 360 MiB free. Use a non-root account. No DSN, existing database, CE instance, deployment or application credentials are accepted.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_conversion_checkpoint --timeout 90
python3 -B tests/compat/benchmark/conversion_checkpoint.py --candidate "$CANDIDATE_SHA"
```

The second command owns one temporary PostgreSQL cluster on a private Unix socket. It creates separate databases for every case and checks read-only mode before invoking E8. The result on stdout includes the source revision, gate and implementation digests, controls and observed verdicts. Capture the output privately. Exit 1 indicates an unsupported candidate schema or unexpected control verdict. Exit 2 indicates bad inputs or a laboratory failure. Review the JSON to distinguish a working control from a supported candidate. The reviewed probe requires sources extending through 321, so an intact modern candidate still encounters the reverse gate.

## What is exercised

* **Forward** runs only the pinned [check_profile](../../../tools/e8/forward.sh) function against a synthetic projection of 19 relations, with four input project IDs. It checks the maximum Rails marker separately. A different marker leaves the SQL profile intact. A row in the globally empty release links table fails the profile with a matching marker.
* **Reverse** invokes the pinned [check_schema](../../../tools/e8/reverse/schema.sh) function. Each database has a synthetic read-only view over version and SHA-384 values derived from the exact candidate migration files. No migrations are installed, rewritten or deleted. Independent negative fixtures omit 310 or supply a different checksum. The official gate recomputes checksums from independently materialized files. The check compares a wiki row with a local Git commit containing `Guide.md`. A changed slug must fail despite identical counts. A named CI pipeline or persisted migration run must also fail.
* **Boundaries** exercise the full synthetic SQL gate at 311, 315, 320, 321 and the latest candidate version. The first three pass this subset. The last two exceed the reviewed support range. Versions 312–314 have no SQL files and only the version gate is exercised. A supported historical prefix cannot override the candidate verdict. Migration 321 introduces `project_daily_fetches`.

The synthetic projection covers only the queried columns and counts. It cannot establish the provenance, native SQLx history, complete table shape, access graph, repository mapping or replayability of a populated checkpoint. A positive control earns zero compatibility credit. Direct B/C, migration diagnostics, both conversions and round B remain separate and unexecuted. Recheck the gate digests and fixtures before changing their supported range.
