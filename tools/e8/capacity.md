# Single-node capacity and recovery observations

[Profile v1](capacity-v1.json) describes one disposable [E8 exchange](exchange.md).
It fixes four projects, the Git fixture and ref counts, LFS and package payloads,
API concurrency, browser actions, one in-flight two-job pipeline per side and
the worker activity. The two sides run concurrently. Within a side the Git,
API, Registry, browser and CI families run in succession. Git has one client
per side. This profile cannot establish a limit for parallel clones or an
installation with a larger history. Keep any measurements for the small-host
Compose preset in a separate directory. That preset has different limits.

Each operation gets two warm-ups and 20 timed samples per side per round,
except the API operations with 8 and 80 and the four Registry operations with
2 and 100. Round A precedes transfer. Round B requires verified conversion in
both directions. Supplemental checks do not add latency samples. The profile
records the new LFS bytes per round, including the inherited registry project
in B.

## Offline controls

```sh
python3 -B tools/e8/test_capacity.py
```

These tests use generated input and substitute an in-memory E8 result. A
slower HTTPS clone in B must fail even when the SSH clone improves. The tests
also exercise queue drift, idle CPU drift, incomplete counters, a missing
round, changed candidate, changed input, missing acknowledgments and an
unset target. Run the existing Rust comparators separately when building the
lab clients.

```sh
cargo test --locked --example e7
cargo test --locked --example e8
```

## Observe a paired run

Use an isolated host, synthetic repositories and two disposable databases.
Keep the record outside the checkout beside the lab's private inputs.
Before starting, select the maximum acceptable time in milliseconds from
the fence until the first verified write. Leave `target_ms` null if there
is no approved objective. Create a fresh record with restricted permissions.

```sh
umask 077
python3 tools/e8/capacity.py --template > "$PRIVATE/capacity.json"
```

Run the [paired driver](exchange.md) with its normal clients and samplers.
The companion reads observations supplied by the lab. It does not configure
cgroups, open database sessions, perform conversions or initiate rollback.
Collect the following additional measurements during that same run.

- In `host`, record the CPU model, installed RAM in bytes, storage type and
  filesystem, and network path and link speed where applicable. Use classes
  of devices and interfaces without host identifiers. The E8 environment
  supplies client versions and the pinned image and binary digests.
- For each round and each idle and load window, capture the cgroup v2
  `cpu.max`, `memory.max` and `cpuset.cpus.effective` strings as
  `cpu_max`, `memory_max` and `cpus` on both sides. Confirm shared
  limits before recording `shared: true`. Both sides must match the E8
  environment. Count `samples` and record `lost_samples` explicitly.
- Sample the common cgroup at the E8 boundaries and approximately once a
  second. Record deltas for `memory.events` fields `oom`, `oom_kill`
  and `high` (as `memory_high`), `cpu.stat` field `nr_throttled`
  (as `cpu_throttled`) and `io.pressure` full-stall total microseconds
  (as `io_full_us`). Reject resets, gaps or missing counters. Shared
  pressure cannot identify which application caused contention.
- For each PostgreSQL instance, record `max_connections`, peak active
  client sessions and the count of samples containing blocked sessions
  from `pg_stat_activity` and `pg_blocking_pids`. Record deltas of
  `temp_bytes` and `deadlocks` from `pg_stat_database` for the tested
  database. Use the same cadence and count successful and lost samples.
- In `first_ms`, record the first observed offset from the window start
  for each nonzero `cpu_throttled`, `memory_high` and `io_full_us`
  counter. Include `ce.db_full` or `forge.db_full` when sampled active
  sessions reached that instance's connection limit. Use an empty object
  if no signal appeared. The earliest observed signal is a reason to
  investigate. An empty observation cannot establish spare capacity.
- Measure `initial_copy_ms` and `rollback_ms` separately using the same
  monotonic clock. Start with the first storage copy and stop after its
  verification. For rollback start when the isolated trial is fenced and
  stop after read and write verification on the restored source. The E8
  checkpoint supplies freeze and storage time and the overlapping
  fence-to-read and fence-to-write intervals. Never sum them.
- Keep an append-only ledger of acknowledged synthetic writes for each
  direction. Each entry must include its unique operation ID and expected
  logical value. Hash the canonical bytes of each entry with SHA-256. For
  the same acknowledged checkpoint independently reconstruct the hashes
  from readbacks after conversion and after the rollback rehearsal. Fill
  the three arrays `accepted`, `recovered` and `rolled_back` with these
  lowercase hex digests. Empty, duplicate or differing sets fail. Retain
  the raw ledger for review. The comparator cannot detect an operation
  omitted from all three records.
- Set `input_sha256` to the SHA-256 of the completed round B `input.json`
  bytes. Copy its `run_id`, `environment.forge.revision` and
  `environment.forge.sha256` into `candidate` as `run_id`, `revision`
  and `binary_sha256`. Keep the template's profile digest unchanged.

## Evaluate and inspect

Use the trusted E8 example built from the tested checkout. The command
recomputes the Rust verdict on a private copy of the exact bound input.
It validates [E7 operation budgets](../../examples/e7/report.rs) and
[E8 resource windows](../../examples/e8.rs) separately for each round.
It retains nearest-rank p50, p95 and p99, successful throughput, pipeline
queue p95, CPU, mean and peak PSS, disk and TCP counters, and database
pressure. The [resource guide](../e7/resources.md) defines the IO boundary.
There is no tolerance for a slower p95, lower throughput, higher queue p95
or higher idle or load CPU or PSS.

```sh
python3 tools/e8/capacity.py --input "$E8_LAB/b/results/input.json" \
  --record "$PRIVATE/capacity.json" --evaluator "$E8_EXE" > "$PRIVATE/capacity-result.json"
```

Exit 2 means invalid evidence. Exit 1 means a failed measurement or open
downtime decision. Exit 0 applies only to this measured profile and selected
target. The separate `e8_passed` field preserves the full exchange verdict.
A capacity comparison can succeed while other compatibility requirements fail.

Export the measured rows without raw logs, actor names or project URLs.

```sh
jq -r '(["round","operation","side","n","errors","p50_ms","p95_ms","p99_ms","ops_s","queue_p95_ms"],
  (.operations[] as $r | ("ce","forge") as $s | $r[$s] |
    [$r.round,$r.operation,$s,.n,.errors,.p50_ms,.p95_ms,.p99_ms,.ops_per_second,.queue_p95_ms])) |
  @tsv' "$PRIVATE/capacity-result.json"
jq '{status,misses,first_saturation,recovery,e8_passed}' "$PRIVATE/capacity-result.json"
```

Retain failures and missing evidence with the candidate. A fixture run or
an unmeasured recovery target cannot justify a production capacity claim.
