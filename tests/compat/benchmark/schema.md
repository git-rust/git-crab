# Physical catalog comparison before replay

This D02 diagnostic has three independent sources of evidence.

| Source | Measurement | Boundary |
| --- | --- | --- |
| Local Git objects | Pinned FOSS release, DDL digest, Rails file hashes and version markers, SQLx sources | Static history |
| Disposable PostgreSQL | Two separate databases, one loaded from CE DDL and one initialized by the candidate binary | Catalogs and actual SQLx history |
| Read-only checks | Selected query shapes, project sequence and issue relationships | No application replay or parity score |

## Reproduce

Use the [snapshot prerequisites](snapshot.md), including a short private `TMPDIR` outside
both checkouts. PostgreSQL needs the `btree_gist` and `pg_trgm` extensions. Supply an
approved local GitCrab binary built from the candidate revision. Keep its independent
build log and SHA-256. No Git objects or packages are fetched by the diagnostic.
The CE repository needs the blobs for `VERSION`, `db/structure.sql`, `db/migrate`,
`db/post_migrate`, `db/schema_migrations` and both Ruby models
`lib/gitlab/database/background_migration/{batched_migration,batched_job}.rb` at
`1d622aeef067af01274e9569ac3760c8c15c7e1d` (FOSS 19.6.2).
The local GitCrab object database must contain the selected migration tree.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_schema --timeout 90
GITCRAB_SCHEMA_TEST=1 python3 -B tests/compat/benchmark/test_schema_pg.py -v
umask 077
out="$(mktemp -d "$TMPDIR/d02-XXXXXX")/report"
python3 -B tests/compat/benchmark/schema.py \
  --ce-source "$CE_CHECKOUT" --candidate "$CANDIDATE_SHA" \
  --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256" --out "$out"
```

The opt-in PostgreSQL tests introduce a missing column, enum and default drift, an orphan,
a repeated IID within one project, legitimate IID reuse across projects, a sequence reset and
a modified synthetic SQLx checksum. No service is contacted by the offline suite.

To check project ID allocation on local PostgreSQL 17, run just these controls
with room for the disposable database copies.

```sh
GITCRAB_SCHEMA_TEST=1 python3 -B tests/compat/benchmark/test_schema_pg.py -v \
  PostgreSQL.test_project_sequence_bounds_on_disposable_copies \
  PostgreSQL.test_serial_ownership_does_not_prove_the_default_or_occupancy \
  PostgreSQL.test_duplicate_and_null_api_ids_preserve_join_counts_and_high_water_mark
```

The allocation tests use synthetic tables with a bigint serial project ID or
a UUID primary key and bigint identity API ID. Each case takes two read-only
observations and issues one real default insert on a separate database
created from the frozen template. Compare the returned ID or SQLSTATE and
recheck the template's stored value, called flag and row count. Sequence
changes survive transaction rollback, so the insert runs only on the copy.

At the upper bound, an uncalled value can still be allocated. A free last
ID succeeds and an occupied one raises `23505`. Once consumed, the same
maximum raises `2200H`. The serial controls also replace, remove and redirect
the default while retaining ownership. A separate control damages two
API IDs without changing project counts, the maximum or UUID joins.

The background migration test uses small local tables by default. To run the same
control on the complete pinned CE DDL, with real Rails source markers and synthetic
rows, supply the local CE checkout. This requires space for an extra CE catalog.

```sh
GITCRAB_SCHEMA_TEST=1 GITCRAB_SCHEMA_CE_SOURCE="$CE_CHECKOUT" \
  python3 -B tests/compat/benchmark/test_schema_pg.py -v \
    PostgreSQL.test_background_jobs_and_rails_markers_on_a_frozen_copy
```

The fixture covers all six migration and four job states, two unknown status codes,
a missing ledger entry and unsuccessful jobs attached to terminal migrations.
It rejects a writable database, then reads the same frozen copy twice. Offline
controls also move a running job between parents while keeping both status
histograms fixed and test an orphan independently of the CE foreign key.

The driver verifies the exact CE DDL digest before loading it. A private Unix socket serves
one new cluster. The CE database loads `structure.sql` with deferred function body checks.
The candidate runs `create-user` with one synthetic identity in its own empty database.
The generated credential is discarded. After checkpointing the local bootstrap writes,
new sessions in both databases default to read-only. Catalog extraction and query preparation
use explicit read-only transactions. Teardown happens before any report is written.

## Interpret the private artifacts

* `ce.jsonl` and `rust.jsonl` contain rows keyed by kind, schema, relation and object.
  Compare columns, typmods, array dimensions, enum labels, domains, NULLs, defaults,
  identity, generated columns, indexes, constraints, FKs, partitions, sequence definitions,
  noninternal triggers, views, function signatures and definition hashes, extensions in
  user schemas, encoding and collations. Built-in namespaces and extension-owned relations
  and functions are excluded. Object order and ordinal column positions are distinct.
* `migrations.json` contains SQLx SHA-384 values from Git and the installed ledger.
  The Rails marker follows [the upstream version hash](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/database/schema_migrations/migrations.rb#L28).
  The corresponding Ruby source SHA-256 is separate. Empty Rails and background migration
  tables in a DDL-only database leave actual deployed migration state unknown.
* `background_models` in the same file binds the two reviewed state maps to their
  model hashes. In `ce_ddl_background`, `unfinished` follows
  [BatchedMigration.unfinished](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/database/background_migration/batched_migration.rb#L38).
  Only finished (3) and finalized (6) are excluded. Paused, active (including holds),
  failed, finalizing and unknown codes all count. A failed
  [job](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/database/background_migration/batched_job.rb#L46)
  has code 2, which is unknown for the parent. Inspect `terminal_unsettled_jobs`
  and `orphan_jobs` even if `unfinished` is zero. The diagnostic flags every
  nonsucceeded job under either terminal state for review.
* The read-only query checks ledger versions and `queued_migration_version`
  against the static version markers in one snapshot. A known queue version missing
  from the ledger raises a risk. Unspecified and out-of-source versions remain
  separate unresolved counts because old versions can be absent from this checkout.
  Matching markers establish version membership only. The report retains aggregate
  counts without job arguments, metrics, class names or row IDs.
* `comparison.json` lists object paths and changed fields. A matching table projection
  covers table metadata only. Columns, indexes, triggers and constraints have independent
  entries. Different names may represent the same logical entity. The first field mappings
  are explicitly unverified hypotheses to test with populated copies.
* `read_only_prepare` records SQLSTATE or successful PostgreSQL preparation for each
  statement in `sql_shapes`. B checks candidate assumptions on CE, C checks CE assumptions
  on GitCrab. Shared probes serve as controls. No prepared statement is executed.
* `integrity` distinguishes project-local IID collisions from valid reuse across projects.
  `null_ids` counts rows missing the inspected project key. `duplicate_ids` counts
  distinct repeated non-null keys. The preflight requires read-only sessions on
  frozen stores. It checks the identity dependency or the direct serial default
  without calling `nextval`. It supports bigint keys with unit increments,
  cache size one and no cycling. Missing ownership, a different default,
  unsupported policy or exhaustion leaves `next` and `occupied` null and raises
  a risk. A predicted ID at or below the maximum always flags lag. `occupied`
  distinguishes a collision from an available gap. This estimate covers the
  allocator only. Other constraints or triggers may still reject an insert.
  Empty tables supply no evidence of preserved data.

Exit 0 indicates successful collection without detected SQLx, background or data-integrity errors.
Structural differences and query preparation failures remain in the report. An incomplete
command fails. The diagnostic has no API, UI, DB Swap or performance verdict. Rails execution,
real background migration state, populated native copies, validated translators and application
readback remain separate tasks.

Use the [D02 impact controls](schema_impact.md) to reproduce six classes of mismatch
on a disposable schema and replay the evidence without PostgreSQL.
