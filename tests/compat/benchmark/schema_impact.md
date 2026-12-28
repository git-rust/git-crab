# D02 controlled schema and data mismatches

Run the offline counterexamples from the checkout root with
`python3 -B scripts/compat.py run compat.benchmark.test_schema_impact --timeout 90`.

## Capture

Use a non-root account with PostgreSQL 17 tools on PATH and a short, private
`TMPDIR` outside the checkout. The driver starts a fresh local cluster on a Unix
socket. It accepts no address or credentials. Setup and deliberate mutations
write only to the fixture. Both observations use read-only sessions. The cluster
is torn down before the new report is written.

```sh
umask 077
driver="$(git rev-parse HEAD)"
out="$(mktemp -d "$TMPDIR/d02-XXXXXX")/report.json"
python3 -B tests/compat/benchmark/schema_impact.py capture --driver "$driver" --out "$out"
```

Record the reviewed driver SHA and stdout `receipt` (SHA-256 of the report)
separately at capture time. A digest supplied by the report author alone does
not attest to execution.

## Verify offline

Use the original driver SHA and receipt from the capture record. The checkout
must contain that commit and match all seven bound files, including the rule
manifest, SQL fixture, observation scripts and verifier.

```sh
python3 -B tests/compat/benchmark/schema_impact.py verify \
  --driver "$driver" --report "$out" --receipt "$APPROVED_RECEIPT"
```

Verification reconstructs all findings from catalog projections, query preparation
results, IDs, stored ranks, sequence state and synthetic SQLx history. It checks
the aggregate probes independently against row data and the checksum against
the original SQL bytes. A stale digest, changed rules or inconsistent observation
makes the evidence inconclusive (exit 2). The offline tests also change evidence
and recompute the digest to check that replay catches contradictions.

Exit 0 confirms the expected diagnostic. Seven findings cover six controls
because enum labels and the column default have separate paths. The others cover
a missing title, a sequence reset to zero, an orphan, an IID collision within
one project and a changed checksum. Both projects legitimately use IID 1 in
the baseline. Each finding includes the observed change, expected impact and
first affected scenario. The latter two are reviewed predictions from the manifest.

This synthetic control earns zero behavioral passes. It neither exercises the
applications nor establishes the migration state of a deployed database.
