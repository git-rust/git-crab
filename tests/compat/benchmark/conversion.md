# E8 preflight before converted replay

D05 checks whether a candidate can reach checkpoint inspection with the reviewed
E8 drivers. It leaves all six execution records at `not_run`, including direct B
and C, migration diagnostics, both conversions and the converted replay.

## Local check

Follow the [D02 setup](schema.md) and keep its private report directory. Use
the same full candidate revision, independently approved executable and SHA-256.
The diagnostic compares both migration inventories with fresh Git reads and
recomputes the SQLx results from the applied rows. Only pass trusted build
outputs. Checking a digest cannot establish which source produced a binary.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_conversion --timeout 90
python3 -B tests/compat/benchmark/conversion.py \
  --candidate "$CANDIDATE_SHA" --ce-source "$CE_CHECKOUT" \
  --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256" \
  --d02 "$D02_DIRECTORY" --native
```

The check needs local Git objects, Python 3.12, Bash and awk. It reads no
deployment settings. Without `--native` the only command it runs from the
candidate executable is `import-ci-history --help`. The optional native probe
requires the [snapshot prerequisites](snapshot.md), including a short private
scratch directory with at least 900 MiB free. It owns a new Unix-socket-only
PostgreSQL cluster, runs `create-user` with a synthetic identity, discards the
generated credential, inspects the catalog in read-only sessions and tears
down the cluster. There is no DSN option.

The command prints JSON. Exit 1 means a known prerequisite failed. Exit 2
indicates invalid inputs, an unreviewed E8 driver or a lab error. Exit 0
still requires the populated checkpoint, proof of its provenance and the
complete converter checks. No exit code establishes compatibility.

## Scope of the evidence

At GitCrab `081422cca658d93bf91da1ad61c395ce94e3cf08` and FOSS 19.6.2
`1d622aeef067af01274e9569ac3760c8c15c7e1d` the expected controls are

- The [reverse gate](../../../tools/e8/reverse/schema.sh) accepts complete
  source prefixes ending at 311, 315 and 320. Versions 312–314 have no SQL
  files. Migration 321 creates `project_daily_fetches` beyond this gate.
  The candidate ends at 383. An empty table cannot expand driver support.
  The boundary probes only enumerate source versions. They never alter
  files or applied records.
- The fresh native control checks the complete applied history against
  SQLx file digests, including failed and unexpected rows. It checks the
  reviewed empty-data predicates through 320, counts the table introduced
  at 321 and checks four necessary counts from the fixture profile. A fresh
  synthetic user cannot provide the four-project round A or its wiki identity.
- The [forward driver](../../../tools/e8/forward.sh) requires the maximum
  installed Rails version to be `20261112221109` in a read-only CE checkpoint.
  A matching source marker and an available CI importer only cover static
  prerequisites. Installed migrations, access, four fixture projects,
  storage and manifest identity remain unverified.
- The [paired runner](../../../tools/e8/paired.sh) currently expects two
  particular direct startup failures. This preflight does not consult direct
  outcomes. It invokes only the reviewed reverse schema functions and checks
  the importer independently, even after a reverse refusal.

A new E8 driver requires reviewing the source guards, table predicates and
boundary tests before updating their digests. Standalone forward conversion
can require separate investigation even when the paired gate refuses the
candidate. Data reconciliation and converted replay need verified clones
and distinct evidence for each direction.

Use the [reverse inventory](reverse_inventory.md) to trace every reviewed migration beyond the E8 limit to its native D02 catalog keys.

[Reconcile both directions](conversion_readiness.md) offline with the retained
native preflight, synthetic controls and D02 receipts before preparing a clone.
