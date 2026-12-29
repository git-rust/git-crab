# D03. Offline evidence from a populated CE database

This check reads the private `results.json` from [DB Swap](../db_swap/README.md).
It isolates the CE seed and GitCrab receiver in Phase B. A missing or failed Phase C
has no effect. For startup on **empty** pinned DDL use [direct_b.py](direct_b.md).

```sh
python3 -B scripts/compat.py run compat.benchmark.test_direct_b_objects --timeout 90
python3 -B tests/compat/benchmark/direct_b_objects.py "$RUN/results.json" \
  --candidate "$CANDIDATE_SHA" --sha256 "$APPROVED_RESULTS_SHA256"
```

Supply the full candidate revision and an independently retained artifact digest.
A checksum computed during review identifies the bytes examined without establishing
their original provenance. Keep captures private. The importer runs no services and
outputs only identifiers, fixed diagnostics, counters and stage results.

## Review sequence

1. Confirm a clean candidate, binary digest, GitLab FOSS 19.6.2 source pin, exact plan
   and CE seed. The 130 seed selectors include the schema results. Invalid upstream
   evidence can block interpretation independently of a receiver refusal.
2. Check the CE witness and the receiver separately. The copy must have a bigint
   project key, absent source SQLx ledger, valid matching cold Git copy and positive
   PostgreSQL counts. The fixture needs one project, two issues and one merge request.
   Extra entities need attribution. Auxiliary Git repositories can contribute additional
   HEAD files. A positive HEAD count only supports the Git witness.
3. Read `sqlx.before`, `sqlx.after` and `sqlx.changed` as evidence of table presence.
   Missing or untyped flags remain unknown. A new table on refusal cannot establish
   that migrations committed. The archived witness lacks ledger rows and checksums.
4. Distinguish `first_failed_requirement` across the full review from `receiver_gate`
   for the B receiver alone. Review `diagnostics` even if an earlier seed check failed.
   The source sorts and deduplicates signatures, so their original chronology is
   unavailable. SQLSTATE remains absent when the application itself refused the schema.
5. The producer's `started` flag indicates HTTP and SSH listeners. All 120 planned
   selectors remain explicitly blocked on an invalid CE workload, copy, receiver
   identity or startup. Otherwise the verifier checks envelopes and control states,
   [object projections](direct_c_objects.md), readback and sample presence. Target
   labels must agree when present. Older captures without both labels are marked
   `explicit_targets=false`. No record independently authenticates the actual database
   connection of the receiving server.

Exit 0 means the supported subset is complete. Exit 1 denotes incomplete or
divergent evidence. Exit 2 rejects invalid inputs. The synthetic control
`test_direct_b_objects.fixture()` exercises only these checks. All outputs retain
`phase_b_verified=false` and zero behavioral passes. Numeric identities are masked.
Full database and storage identity, restart, prior deletions, pending effects,
read and write timings, and historical SQLx mutations still require fresh evidence.
