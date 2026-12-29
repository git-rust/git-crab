# Phase B startup diagnostic on an empty CE schema

This check launches the real GitCrab `serve` command three times. It uses a native empty
database as a control, then two separate writable copies of PostgreSQL initialized from
the pinned CE 19.6.2 DDL. The original repository directory is empty. This diagnostic can
reproduce a startup failure before a populated [direct exchange](../db_swap/README.md).
It grants no credit for Phase B data replay and makes no decision about Phase C.

## Run

Follow the [D02 prerequisites](schema.md) and supply the reviewed revision, matching
executable and approved SHA-256. The GitLab FOSS checkout needs the pinned
`db/structure.sql` object. Reserve at least 1 GiB of free scratch space for the local
cluster, copies, WAL and checkpoints. Use a short private `TMPDIR` outside the checkout.
The script accepts no database or repository destination.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_direct_b --timeout 90
umask 077
report="$(mktemp "$TMPDIR/d03-XXXXXX")"
python3 -B tests/compat/benchmark/direct_b.py \
  --ce-source "$CE_CHECKOUT" --candidate "$CANDIDATE_SHA" \
  --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256" > "$report"
```

Exit 1 records a repeated refusal. Exit 2 indicates an inconclusive observation or
invalid control. Exit 0 means both empty copies reached the readiness probes.
Setup errors may abort before a JSON document is available. Require a complete report
before interpreting any exit code.

## Evidence

* An isolated postmaster accepts only local Unix socket connections. Its own connection
  log confirms the selected database and an independent per-attempt application name.
  Raw logs stay in disposable scratch space.
* The native control begins without a SQLx ledger. Require a populated successful ledger,
  a loopback listener, HTTP 200 with both database and storage ready on `/health/ready`,
  and a fresh anonymous `GET /api/v4/projects` returning HTTP 200 with an empty list.
* New connections to the native control and original CE schema are disabled during the
  two copy attempts. Each attempt creates a database from the CE template and a distinct
  empty repository directory. The first receiver database is dropped before creating
  the second. No identifiers are translated and no migration or table is injected.
* Each receiver's structural digest, SQLx presence and history, repository emptiness
  and physical data are compared before and after startup. Repeat the same checks
  on the original. The `ce-ddl-empty-git-v2` profile uses every ordinary and
  partitioned table and sequence in the pinned CE catalog. Read-only statements
  count rows with `ONLY` so a partition contributes its rows once. Each sequence
  observation covers both `last_value` and `is_called`. An uncalled sequence can
  change even when no insert succeeds and the catalog definition stays identical.
* Require an empty origin with every sequence at its own uncalled start. Compare
  the two input copies to that baseline. `data_before` and `data_after` include
  coverage counts, a digest of the complete projection and sparse changes. Table
  changes contain counts. Sequence changes contain digests. A missing or replaced
  relation has a null observation. Read the changes separately for each attempt.
  The [D02 cross-check](schema_receiver.md) reconstructs the baseline and verifies
  the recorded changes.
* A refusal requires two nonzero exits before the listener, matching diagnostic classes,
  a valid native control and proof of the selected target on each attempt. The first
  recognized diagnostic is classified using the [exchange log parser](../db_swap/exchange.py).
  The SQLSTATE remains null when the application rejects the schema itself. Never infer
  an error code from a column name.
* The regression for [#249](https://github.com/git-rust/git-crab/issues/249) requires
  both previously absent SQLx ledgers to appear empty after failed startup. A guard
  refusal without ledger creation still blocks application compatibility.

The recorded durations include polling and local startup. The first verified read
refers only to the empty project list. No application write, SSH operation, old project,
populated repository, object store, queue or restart is exercised. All downstream steps
stay blocked until a populated matching checkpoint is available.
This detects persistent differences in the original relations. Transient changes
that are reversed before shutdown, writes to newly created tables and same-count
substitutions on populated databases need other controls.
