# Phase C evidence from an existing DB Swap run

This offline diagnostic consumes the private `results.json` emitted by
[the direct exchange](../db_swap/README.md). Provide a trusted artifact checksum and
the full GitCrab revision recorded when capturing the run. The tool opens no sockets,
runs no application, needs no Phase B evidence and issues no database writes.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_direct_c --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_direct_c_probes --timeout 90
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
   A missing, failed, malformed or extra probe blocks all 120 selectors, including
   when Rails returns HTTP 200 and every client response looks successful.
3. Readiness requires a replay run, the exact boolean startup signal and HTTP 200.
   A gateway error such as 502 blocks all 120 selectors. Preserve any classes and SQLSTATE
   codes actually captured in the two probe results and the receiver diagnostics. The
   original producer deduplicates signatures, so log lines cannot be ordered across workers
   and controllers. `first_failed_requirement` follows the check order in the verifier.
   Fixed class names cover reported schema-cache and PostgreSQL type errors.
   Exact parser signatures may add `deserialization` or `invalid_type_input` under
   `signals`. Unknown strings stay private. The archive cannot establish worker,
   controller or individual transaction log coverage.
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

## Selector accounting

The report lists all 130 Rust inputs under `seed_selectors` and both views of
the 120 replay selectors. `recorded_selectors` classifies each input slot before
checking its attribution. A recorded response can survive a failed probe because
the producer still attempts startup and traffic. `selectors` and `counts` describe
the observations eligible for application readback. A failed seed workload,
unconfirmed copy, wrong target, invalid probe pair or failed readiness makes
every replay selector `blocked`. A missing seed performance sample separately
fails `complete_seed`. The [object checks](direct_c_objects.md) also verify
copy counts and the projections of eight objects.

## Reproduce the offline controls

```sh
python3 -B tests/compat/benchmark/test_direct_c_probes.py -v
```

The controls remove each of the 250 selectors individually. They exercise
`bench.run`, `run_c`, the ActiveRecord output parser and log signature extraction
with synthetic service responses. The orchestration must reach C after B raises
or lacks CE credentials. Losing C cannot be repaired with B data. The producer
discards an incomplete or duplicated probe pair, so the first missing requirement
can be `read_probe` even if one completion line was seen.

| Synthetic change | First unmet requirement | Replay accounting |
| --- | --- | --- |
| Missing `application_settings` and HTTP 502 after both probes | `rails_ready` | 120 blocked, no recorded responses |
| Missing `projects.path` on read | `read_probe` | 120 blocked |
| Missing `issues.author_id` or failed rollback confirmation | `write_probe` | 120 blocked |
| Issue creation returns 201, third page lacks the new issue | `application_readback` | 120 observed, persistence unconfirmed |

The CLI test pins the synthetic JSON bytes independently of the extractor.
It uses the CE 19.6.2 revision and image in `db_swap/lab.py`, the checked-in
`db_swap/cases.json`, a synthetic candidate revision of forty `1` digits and a
binary digest of sixty-four `b` digits. The complete fixture has SHA-256
`471ce8138cdfcf71e0f171d5a16f6f6e674039733c4cdc0e1e3e8678d27cc031`
and exits 0. Changing only the write probe produces
`986879ce8ed1f509470d92e8dc7c6b85a68111b55ed6513a99936d178d73648e`
and exits 1. A substituted receipt exits 2 without a report. These fixtures
run without PostgreSQL, Rails or Docker and award zero votes. A live receiver
and independent commit evidence are still required for Phase C.

The [native commit control](direct_c_commit.md) exercises the proposed
transaction checks on a cold Rust-origin copy with GitCrab at both ends.
It produces separate evidence and leaves the Rails verdict unchanged.
