# Phase C evidence from an existing DB Swap run

This offline diagnostic consumes the private `results.json` emitted by
[the direct exchange](../db_swap/README.md). Provide a trusted artifact checksum and
the full GitCrab revision recorded when capturing the run. The tool opens no sockets,
runs no application, needs no Phase B evidence and issues no database writes.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_direct_c --timeout 90
python3 -B tests/compat/benchmark/direct_c.py "$RUN/results.json" \
  --candidate "$CANDIDATE_SHA" --sha256 "$APPROVED_RESULTS_SHA256"
```

A checksum calculated from an old local file at review time identifies those bytes only.
It cannot authenticate their original provenance. Keep the report with the input digest
and record the revision of the verifier. Duplicate JSON keys, mismatched source pins,
an altered selector plan, a dirty source marker or an inconsistent checksum fail validation.
The report only emits fixed selector and diagnostic labels, typed HTTP status, explicit
SQLSTATE codes, counts and version identifiers. It omits arbitrary logs, payloads and URLs.

## Reading the result

1. Check the Rust seed and the UUID, SQLx, PostgreSQL and Git copy witness for the C
   receiver. Missing or wrong-origin evidence blocks every planned replay selector.
   The current producer records `target=rust` on the seed and `target=C` on the
   receiver. A contradictory label or one missing member of that pair prevents
   attribution, even with passing probes and HTTP 200. Older archives without
   either label remain diagnostic with `explicit_targets=false`. Labels describe
   the intended handoff and cannot prove which database the service reached.
2. The [ActiveRecord probes](../db_swap/exchange.py) run **before** the Rails restart.
   Both exact completion markers are required. The read probes `projects.path`. The write
   updates an existing issue, reloads it and rolls the update back. A successful write probe
   therefore describes a rollback. It provides no evidence of a committed application write.
3. Readiness requires a replay run, the exact boolean startup signal and HTTP 200.
   A gateway error such as 502 blocks all 120 selectors. Preserve any classes and SQLSTATE
   codes actually captured in the two probe results and the receiver diagnostics. The
   original producer deduplicates signatures, so log lines cannot be ordered across workers
   and controllers. `first_failed_requirement` follows the check order in the verifier.
4. Independently validate the planned REST response envelopes, expected HTTP statuses,
   Git transport and check records. Distinguish missing, skipped, malformed and failed
   selectors. The client already masked numeric IDs. The verifier uses the producer's
   identity checks and verifies stable fields in transitions, rereads, notes and pagination.
   Performance input checks cover sample presence and failures only.
5. The final completeness checks also require the full seed, the pinned image and no
   receiver errors. A derived image can provide diagnostics but cannot satisfy this gate.

Exit 0 means the supported evidence subset is complete. Exit 1 indicates an incomplete
or failed subset. Exit 2 indicates invalid input. Even on exit 0, `phase_c_verified`
remains false. The current format lacks independent receiver identity, object-store
proof, prior deletions, restart and durable-commit evidence. The `unproven` list names
the outstanding checks. An E8 SQL diagnostic or a successful standalone model probe
cannot replace the full Rails and client workflow.
