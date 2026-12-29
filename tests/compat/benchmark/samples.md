# Serial DB Swap measurements

The [DB Swap client](../db_swap/client.py) runs the existing four GETs as
the private project owner. Profile `db-swap-serial-get-v1` measures application
reads after fixture setup against the pinned GitLab FOSS CE 19.6.2 reference
(`1d622aeef067af01274e9569ac3760c8c15c7e1d`). Each target has one trial
and one serial Python HTTP client with a new connection per request and a
30-second socket timeout. The four targets are `ce` and `rust` in the seed
phase, `B` and `C` in replay. Target labels come from the DB Swap harness.
The standalone `--base-url` mode retains its old mixed diagnostic and skips
the new paired trial. No target is inferred from a URL.

## Local check

From the repository root run

```sh
python3 -B scripts/compat.py run compat.benchmark.test_samples
python3 -B scripts/compat.py run compat.benchmark.test_lab_driver --timeout 90
cd tests/compat/benchmark
python3 -B - <<'PY'
from test_samples import Series
for faults in ({}, {0: TimeoutError()}):
    summary = Series().trial(faults=faults)["summary"]
    stats = summary["all"]
    print(summary["all_successful"], stats["successes"], stats["successful_rps"])
PY
```

These fixtures use a synthetic clock. Eight 1 ms calls and four 1 ms PSS
pauses give eight successes in 12 ms, about 666.67 successful GETs per second.
A timeout replacing one call leaves seven successes in the same interval,
about 583.33 per second, and `all_successful` becomes false. A separate
40-request example has a mixed p95 of 1 ms and a branch-list p95 of 100 ms.
No service or load generator is required for these checks.

## Recompute privately

The [harness](../db_swap/README.md) writes `runs[target].performance` in
private `results.json` only when measurement runs. Missing targets, incomplete
applications and skipped probes cannot supply performance evidence. Keep
samples outside the checkout. The paths, response values, credentials and
exception messages are absent from this measurement bundle.

After loading an authenticated run, select the target and planned timed count
from the independent trial plan. For example, for 100 timed calls on B use

```python
from samples import verify

summary = verify(data["runs"]["B"]["performance"], target="B", count=100)
branches = summary["operations"]["branches"]
```

`verify` recalculates the summary and rejects malformed rows, an incomplete
window and a summary that disagrees with the raw series. Check
`summary["all_successful"]` separately. A verified summary can describe a
failed trial. Verifying arithmetic does not authenticate the input, validate
the underlying transfer or approve a performance budget.

For a complete DB Swap leg, review the enclosing record as well.

```python
from samples import verify_run

result = verify_run(data["runs"]["B"], target="B", count=100)
```

The [lab supervisor](lab.md) and its offline isolation review apply this
check to all four legs. Each series must match its target, phase and planned
count. Review reconstructs `perf.success`, the ordered `latency_ms` values
and every mixed metric. For the eight-call example the mixed rate is
1,000 payloads/s, while the wall rate is about 666.67 successful GETs/s.
Changing either rate and regenerating the diff and Markdown still fails
review. A valid HTTP 200 payload for the wrong fixture can contribute to
the mixed rate while failing the semantic check.

An unmeasured leg can return `None` only without a measurement claim.
A failed startup or an explicit skip leaves the other legs reviewable.
A completed trial with a recorded failure returns its recomputed summary
with `all_successful` false. Neither outcome qualifies for a passing run.
Older reports containing only aggregates need a fresh capture.

## Time, outcomes and units

* The clock is `perf_counter_ns`. A warm-up cycle precedes timed cycles of
  `user`, `project`, `issues` and `branches`. The stage and operation identify
  each attempt number. No retries replace failures. The workload has already
  touched the fixture, so there is no cold-start claim.
* The first timed request is offered before the first PSS observation.
  Subsequent offers follow the previous completion. The difference between
  `scheduled_ns` and `start_ns` includes local work and resource sampling.
  The interval from `start_ns` through `end_ns` includes connection setup,
  request, response reading, JSON decoding and closing the connection.
  `received_bytes` counts complete response body bytes before JSON decoding,
  excluding HTTP framing. Failed transfers contribute no complete body.
* The summary records nearest-rank p50, p95 and p99 for delay and request
  duration in integer nanoseconds over **all timed attempts**. Each operation
  uses the same measured wall interval, from the first scheduled timed request
  through the last completion. Divide successful calls, offered calls and
  successful response body bytes by that interval in seconds for the three
  rates. Offered rate describes this closed-loop run. Concurrency is fixed at
  one, and overlapping rows invalidate it.
* Timed failures split into socket timeouts, other transport errors, HTTP
  status other than 200 and semantic failures. The checks require the fixture
  owner, the private sample project, an issue belonging to that project and a
  main branch with a commit. These projections complement the workload's REST
  contracts. A warm-up failure, a measured failure or a missing PSS reading
  prevents `perf.success` from passing in the paired run.
* PSS is the web process proportional set size from Linux `smaps_rollup`,
  expressed in MiB. The existing harness probes one GitCrab server PID or one
  Puma PID. Samples precede timed requests 0, N/4, N/2 and 3N/4 and follow
  the final completion. The arithmetic mean and largest observed value require
  all five readings. I/O and subprocess failures leave a null reading.
  The final probe is outside the rate denominator. This scope excludes the
  client, database and auxiliary services.
* Existing `metrics` and `latency_ms` keep their names and mixed HTTP-time
  definitions. Their historical payload check accepts a JSON array or object
  with status 200. Their RPS excludes pauses and uses the sum of request
  durations. The new operation rates include pauses and require successful
  fixture checks. See `performance.summary` for the distinct measurements.

## Remaining work

Keep this diagnostic separate from `tools/e8/capacity-v1.json`. Additional
drivers need explicit profiles for Git, OCI, artifacts, browser interaction,
database, queue wait and job completion. The [periodic stack meter](stack_trace.md)
checks fixed process trees, cgroup, network and database observations. Binding
it to paired workloads and handling dynamic service membership remain open.
Concurrent scheduling, cold starts, repeated matched runs, statistical
uncertainty and per-operation acceptance budgets require separate validation.
