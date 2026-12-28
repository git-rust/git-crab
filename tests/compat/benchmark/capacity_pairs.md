# Replay repeated E8 v1 capacity observations

This P02 reader checks predeclared pairs of complete [E8 v1 exchanges](../../../tools/e8/capacity.md).
It does no collection and starts no services. Each exchange runs CE and GitCrab concurrently.
Alternate the two GitCrab **builds** across exchanges. Preserve rounds A and B inside every
exchange. Round B covers both transfer directions in one mode. Use separate plans for direct and
converted runs, the [serial GET workload](budgets.md) and any new profile.

## Freeze the plan before capture

Use private files outside the checkout. Obtain a reviewed preflight description with the same
field names as the E8 report and capacity observation record. A separate pilot can supply these
fields. Exclude its measurements from the series.

```sh
tool=tests/compat/benchmark/capacity_pairs.py
python3 -B "$tool" context --report "$PREFLIGHT_REPORT" --observations "$PREFLIGHT_OBSERVATIONS"
```

The resulting `context_sha256` binds the E8 environment except the two changing Forge build
identifiers. It includes the driver revision, CE pin, PostgreSQL version, client settings,
workload, cache and cgroup limits. It also binds the host description, downtime target and each
round, window and side's service names, clock rate, observer mode and database connection limit.
The context operation fingerprints these fields. The review operation checks each actual exchange.

Prepare a JSON object with exactly these fields. Replace the placeholders with lowercase hex.
Both commits and both executable digests must differ.

```json
{
  "profile_sha256": "1168934de61679f0e608d3adb5b2d0dec0518fc849ee2fadfcf07672e5ab5026",
  "context_sha256": "<preflight SHA-256>",
  "mode": "converted",
  "before": {"revision": "<40 hex>", "sha256": "<64 hex>"},
  "after": {"revision": "<40 hex>", "sha256": "<64 hex>"},
  "pairs": 6,
  "noise_ppm": 0
}
```

```sh
python3 -B "$tool" freeze --plan "$PLAN"
```

Retain the printed SHA-256 independently before the first run. The lock includes the versioned
policy, schedule, both builds, mode, exact per-operation counts, sample floors and strict budgets.

* Choose an even number of pairs from 6 to 100. Odd pairs run before then after. Even pairs run
  after then before. Start each exchange with fresh fixtures. Stop after all scheduled slots,
  keeping every attempt once. Any safety stop still ends the workload. An unfinished schedule
  cannot produce an accepted series.
* Each side of each round has 42 warm-ups and 740 timed samples across 15 operations. Keep the
  [pinned profile](../../../tools/e8/capacity-v1.json) unchanged. The per-operation minima for
  p50, p95 and p99 are 2, 20 and 100 timed samples. Repeats never increase a single run's count.
  Sparse p99 estimates remain inconclusive for non-Registry operations.
* Set an integer noise allowance from 0 to 1,000,000 parts per million. It applies to the range
  divided by the median within each side and across **all** CE controls. The latter catches a
  shift between two stable groups. All-zero series have zero range. An undefined relative
  range with nonzero spread is unstable.
* Every required paired difference must meet the zero-tolerance E7/E8 budget. Successful
  throughput cannot fall. Operation p95, CI pipeline queue p95, CPU milliseconds and mean and
  peak PSS bytes at idle and under load cannot rise. p50 and p99 are diagnostic. Neither
  allowed noise nor a favorable median waives a regression.

## Preserve all attempts

Keep a private, independently retained log from the start. At completion produce a dedicated
directory with `index.json` and sequential subdirectories `001`, `002`, …, one per exchange.
Each subdirectory contains exactly one of the following sets.

* For a completed exchange keep `input.json` (the exact E8 round B `final.json` bytes),
  `report.json` from the trusted E8 evaluator and `observations.json` from the capacity
  collector. Retain all three even when thresholds fail.
* For an exchange that could not complete keep a nonempty `attempt.bin` with its unique
  private incident record and `failure.json` containing exactly `revision`, `sha256` and
  `reason`. Use the planned build and one of `startup_refused`, `timeout`, `aborted`,
  `client_failed` or `incomplete`. The reader verifies the bytes and leaves incident
  interpretation to the reviewer. No statistics are computed over a surviving subset.

The index has exactly `lock` (the precommitment) and `trials` (an ordered array). Each entry
has this shape. Its position determines the directory. All file digests cover exact bytes.

```json
{
  "pair": 1,
  "build": "before",
  "start_us": 1800000000000000,
  "end_us": 1800000660000000,
  "files": {
    "input.json": "<SHA-256>",
    "report.json": "<SHA-256>",
    "observations.json": "<SHA-256>"
  }
}
```

Record positive integer epoch microseconds on the Registry clients' host clock around the whole
exchange. Slots must be disjoint, strictly ordered and long enough for the observed windows.
Include the interval from the write fence to verified writes once. The fence
starts after round A load and writes resume before round B warm-up.
Both rounds' Registry samples must fall inside the slot and leave time for idle measurement
between warm-up and load. The fence clock uses host uptime and cannot substitute for epoch time.
Retain the SHA-256 of the completed index independently of the files.

## Review and interpret

```sh
python3 -B "$tool" review --plan "$PLAN" --lock "$TRUSTED_LOCK" \
  --series "$SERIES" --receipt "$TRUSTED_INDEX_SHA256" --out "$FRESH_RESULT"
python3 -B scripts/compat.py run compat.benchmark.test_capacity_pairs --timeout 90
```

The reader runs the [single-exchange checks](capacity_profile.md), checks unique run and
checkpoint IDs and rebuilds non-API timing from raw samples. Floating-point display checks
allow conversion error. Decisions use the raw decimal durations and reconstructed API
nanoseconds. Each of `ce_before`, `ce_after` and `before_after` keeps 134 metrics for the two
rounds, including every exact pair and the indices of all losing pairs. Deltas are candidate
minus baseline. Relative changes are percentages and stay null if any baseline is zero.
The [paired sign-test intervals](budgets.md) cover individual median changes at 95% under
independent representative pairs. They offer no simultaneous guarantee across metrics.

### Capacity and recovery diagnostics

Each completed slot retains the [single-exchange analysis](capacity_profile.md)
beside its three file receipts. An explicitly failed attempt carries null
analysis. `pressure_slots` lists the one-based slots with measured pressure.
Inspect their signals by round, window, scope and first observed offset.
V1 cannot isolate the cause of an observed slowdown, so `limiting_resource`
remains null. Missing slots or failed captures cannot establish spare capacity.

For a consistent series `usable_api_concurrency` lists the tested levels
whose concurrent client work is demonstrated in **every** timed window
on both sides, across both builds. For example, four configured clients
with a lower bound of three in one window leave only level 1 eligible.
Level 3 was never tested. Any blocker makes the list null. Client wall times
include process startup and network activity. The overlap calculation does
not identify server worker concurrency or sustainable throughput.
`maximum_api_concurrency` stays null. No parallel Git, browser or pipeline
limit follows from this workload.

`recovery_bounds_ms` lists the observed minimum and maximum of each
duration separately for the before and after builds. Every completed
measurement is retained, including missed targets and regressions.
An explicit failed attempt suppresses all ranges, while other slots
keep their own observations. These ranges describe the supplied captures.
Recovery sign-off remains with #53 and `recovery_verified` stays false.

For offline controls, `test_capacity_pairs` also exercises a one-microsecond
queue regression hidden by the median, a dropped client under freshly
computed receipts, an altered database budget, an exchange too short for
its recovery and a missing concurrency level. See [serial DB Swap trends](serial_trends.md)
for separate A, B and C comparisons with their original metrics. Neither
direct nor converted E8 round B substitutes for two independent DB Swap legs.

Exit 0 means the supplied series is consistent on required measurements. Exit 1 retains a
regression or inconclusive evidence, including unstable or saturated trials. Exit 2 rejects
invalid inputs, missing slots, extra attempts, stale receipts or an existing destination.
The synthetic controls include equal pairs and a one-nanosecond p95 miss in one pair that a
median hides. They make no measurements of deployed software.

The E8 v1 format lacks per-request identities. Matching counts cannot exclude client replacement.
The reviewer must establish release builds, host identity, trustworthy timestamps and completeness
of the capture log independently. Hashes cannot detect an attempt omitted before sealing.
No output grants compatibility, performance, capacity, recovery or release approval.
