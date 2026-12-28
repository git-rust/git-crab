# Independent E8 client checks for P01 and P02

Use the [E8 v1 workload](../../../tools/e8/capacity-v1.json), GitLab FOSS CE
19.6.2 and the same private inputs as the [capacity review](../../../tools/e8/capacity.md).
The profile digest is `1168934de61679f0e608d3adb5b2d0dec0518fc849ee2fadfcf07672e5ab5026`.
The [four serial GETs](samples.md) use a different workload and cannot supply these rows.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_capacity_profile --timeout 90
python3 -B tests/compat/benchmark/capacity_profile.py \
  --input "$E8_INPUT" --report "$E8_REPORT" --report-sha256 "$REPORT_DIGEST" \
  --observations "$CAPACITY_RECORD" --observations-sha256 "$OBSERVATIONS_DIGEST" \
  --mode converted --out "$FRESH_FILE"
```

Supply the original E8 client input, the JSON output from the trusted E8 evaluator
and the capacity observation record for that input. Obtain the two SHA-256 digests
independently. Keep all files outside the checkout. Select `direct` only for
two direct transfers. Round B in a converted run describes conversion in both
directions. It is separate from direct DB Swap phases B and C. The reader runs
offline and starts no evaluator, service, client or load.

## What is checked

* Run the existing E8 capacity checks over all three files. Retain the first
  saturation signal and reject a saturated trial or an unset recovery objective
  even if latency and throughput budgets hold.
  Verify 42 warm-up and 740 timed rows per side per round. Each family must
  occupy one block. The family order reflects shell glob expansion in
  [exchange.sh](../../../tools/e8/exchange.sh), so it conveys no timing.
  Check the sequence within each block. In particular, OCI push precedes
  pull even though the capacity profile lists pull first.
* [The API driver](../../../examples/e7/api.rs) writes all single-client
  observations and then each of the four clients' serial requests in thread
  join order. Rebuild the durations in nanoseconds. Each serial sum must fit
  the group's single wall clock. Compare nearest-rank p50, p95, p99, active
  wall time and successful throughput with the evaluator. Floating-point
  representation checks allow a few units in the last place when decoding
  milliseconds and rates. Compare the rebuilt integer p95 and exact rational
  throughput without rounding or a regression tolerance.
* Report GitCrab minus CE within each round. Relative deltas are fractions
  of the CE value. `minimum_overlap` is the ceiling of summed client durations
  divided by wall time. It bounds concurrent work from below. The profile lacks
  independent client IDs and request start timestamps. An equal-count replacement
  client can be indistinguishable, so `client_identity_verified` stays false.
  Use the [serial evaluator's](budgets.md) per-percentile sample floors to flag
  sparse tails. The API has only 80 timed observations per operation.

## Read the resource and recovery evidence

The `analysis` object records the shared cgroup limits and per-round,
per-side lower bounds on timed API client overlap. Only the API has the
per-group wall clock required for this calculation. A single exchange
cannot establish repeatability. The [series reader](capacity_pairs.md)
intersects demonstrated levels across both builds and all slots.

`pressure` retains all measured signals in window order. Within a window
the list preserves equal first offsets, then places untimed events last.
The offset is relative to that window. Shared `cpu_throttled`, `memory_high`,
`oom` and `oom_kill` values are event counts. `io_full_us` is cumulative
full-stall time in microseconds. A database entry identifies the measured
side. `db_full` gives the peak active count at the connection limit and
whether it includes the observer. Deadlocks and out-of-memory events
have no first timestamp in v1.

The original `first_saturation` field keeps the E8 tie-breaking rule.
Compare all simultaneous observations before drawing conclusions. A shared
cgroup event cannot identify the application responsible. Even a database
at its connection limit may have other constraints. The causal
`limiting_resource` remains null. An empty list means no recorded signal.

`recovery` keeps the standalone initial copy and rollback times, the four
sequential checkpoint and restart durations, their sum as a lower bound,
and the observed fence-to-read and fence-to-write intervals. These two
intervals overlap. `reads_to_writes_ms` is their difference.
`target_margin_ms` subtracts fence-to-write time from the supplied target.
Zero meets the target. A negative margin misses it. A missing target leaves
the margin null and blocks the decision even alongside another failure.
Verified acknowledgment counts cover each transfer direction. The client
omits the underlying acknowledgment digests. Both the recovery intervals
and counts must pass [E8 validation](../../../tools/e8/capacity.md).

Exit 0 means these limited checks are consistent with a passing supplied report.
Exit 1 retains failures, regressions, observed saturation or an unset recovery target. Exit 2 rejects incomplete,
changed or mismatched evidence. No result grants capacity or performance approval.
The E8 evaluator and capacity review remain necessary for non-API timing,
service resources, payloads, recovery and transfer evidence. This diagnostic
cannot certify release builds, host equivalence, saturation, repeated trials
or before/after comparisons.

## Offline controls

The synthetic fixtures use 10 ms requests. With four 20-request blocks in
200 ms the rate is 400 operations/s. A test moves 1 ns from one client's
block to another, preserving the total but exceeding the first client's
wall time. A second test changes a timed p95 from 10 to 10.000001 ms while
the median falls to 9 ms. The latter must record `B.api.history.c1.p95_ms`.
These values illustrate the predicates only.
