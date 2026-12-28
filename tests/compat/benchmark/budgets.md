# Alternating serial DB Swap trials

Run the offline controls from the repository root.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_budgets --timeout 90
```

This evaluator consumes the [serial P01 series](samples.md) for a single
comparison and a single immutable environment on the same host clock.
It preserves the strict no-regression rule for DB Swap. It does not change
the independent E7/E8 capacity protocol, recovery tests or their thresholds.

1. Choose a comparison. A measures CE then Rust as the nominal baseline and
   candidate. B measures the change from CE to Rust on CE data. C measures
   the change from Rust to CE on Rust data. The direction of C therefore
   describes the CE receiver. For a build regression, use `before_after_A`,
   `before_after_B` or `before_after_C` with two builds for the same leg.
   Never combine B and C. Converted runs require a separate profile.
2. Before capture, call `budgets.freeze(plan)` and retain the digest independently.
   Use the version and profile constants in [the evaluator](budgets.py).
   Provide SHA-256 digests of the baseline and candidate build manifests and
   of the shared host, limits, topology, fixture, payloads, client, cache and
   service boundary manifests. Both sides must be release builds.
   Each producer must independently observe these properties. Authenticating
   them and the completeness of the trial ledger remains the caller's job.
3. Declare an even number of pairs from 6 through 100, a fixed timed count per
   series and a maximum within-side range divided by median in parts per million
   (`noise_ppm`). A higher noise allowance never waives a regression.
   Perform one fresh P01 trial per side per pair, alternating which side starts.
   Retain each series including all four warm-ups, every request and all five
   PSS readings. Record saturation independently. Stop at the fixed pair count.
   A premature stop invalidates the run. Keep failed observations for review.
4. Call `budgets.evaluate(plan, trials, precommit=trusted_digest)`. See the
   [synthetic example](test_budgets.py) for exact fields. The trial number
   identifies an outer pair. Each P01 series starts from its own trial 1.
   The evaluator rejects changed profiles, missing clients, edited summaries,
   non-release builds, overlapping clocks, dropped pairs and reordered trials.
   A missing saturation assessment, timeout, failed warm-up, incomplete memory
   series or noisy metric blocks a positive serial decision. Never retry a
   subset and substitute better results.

## Interpreting the result

Every latency percentile uses successful request durations in nanoseconds.
The per-operation floors for p50, p95 and p99 are 2, 20 and 100 timed
observations respectively. Each operation receives one fourth of the total.
These floors require at least one observation in the upper tail and only
indicate whether an estimate can be shown without the sparse flag. A count
of 100 total requests has just 25 per operation and blocks p99 acceptance.

Each metric reports the two medians, median of paired absolute and relative
changes, exact rational pairs, relative ranges and every losing trial.
Successful RPS must never fall. Overall and per-operation p50, p95 and p99,
mean and peak process PSS must never rise. Decisions compare unrounded
fractions. For example, a 1 ns increase from 1 second fails even though
the displayed percentage can round to zero. A faster median cannot offset
a slower tail.

The interval uses the central order statistics of the paired differences
and an exact two-sided sign test at 5%. The paired relative changes use
the same construction. For six independent pairs the bounds are the
observed extremes. The intervals describe each population median separately,
assume independent representative pairs and give no family-wide guarantee.
If the host or workload drifts, investigate the raw trial order.

Only the four serial HTTP operations and web process PSS are covered.
`capacity_verified` is always false. A real decision on #53 needs the
complete capacity and recovery evidence, including queue, CPU, service
boundaries, authoritative saturation observations and approved profiles.

Use [serial trends](serial_trends.md) to compare two builds across A, B and C.
