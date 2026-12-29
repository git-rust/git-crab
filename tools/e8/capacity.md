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

[Round A](../e7/run.sh) and [round B](resume.sh) each warm the services,
wait five seconds, measure idle and then run the timed load. The latency
columns cover only that load. [Playwright](../e7/ui.cjs) disables the
browser HTTP cache. Neither round measures cold startup.

The JSON result and Markdown table include the browser client settings
from `environment.profile.ui_clients`. Inherited affinity uses a nice
adjustment of zero. With [per-client affinity](exchange.md), the two CPU
IDs must be distinct integers in the effective CPU set, CE first and GitCrab
second. Both clients request a nice adjustment of 10. These fields describe
the requested settings. They cannot establish where a process actually ran.

## Offline controls

```sh
python3 -B tools/e8/test_capacity.py
python3 -B tools/e8/test_capacity_sample.py
```

These tests use generated input, synthetic sampler channels and an in-memory E8 result.
The shell barrier check needs Bash and jq. No database or container is contacted. A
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

[Check the server](exchange.md#check-the-server-before-changing-the-lab)
before preparing the lab. Stop if the check fails. Round A alone cannot
establish matched capacity after conversion.

Use an isolated host, synthetic repositories and two disposable databases.
Keep the record outside the checkout beside the lab's private inputs.
Before round A, confirm that the shared cgroup exposes the `full` line
and its `total` counter in `/sys/fs/cgroup/io.pressure`. Both manual and
automated measurements need it. In addition to the [E7 ports](../e7/README.md),
reserve loopback port 18558 for the [converted server](forward.md) and
18567 and 18568 for the [two restored registries](bridge.sh).

The [driver](exchange.sh) records curl and OpenSSH versions in
`environment.clients.curl` and `environment.clients.ssh` alongside Git and
the other clients. Include them in the expected [client digest](exchange.md#check-a-candidate-against-the-pinned-inventory).
The driver compares both versions before conversion and again before
round B. Keep earlier reports as captured. A checkpoint without these
versions needs a fresh round A with the current driver.

The capacity evaluator also requires a matching 40-character driver revision
in `environment.driver_revision` and `exchange.resume.driver_revision`.
Both the JSON and Markdown summaries include that revision and the SHA-256
of the full client inventory, using the same sorted, compact JSON encoding
as the candidate check. Raw client strings stay in the private input.
Keep older reports as historical evidence. Re-run the workload if either
driver revision or transport client version is missing.

Before starting, select the maximum acceptable time in milliseconds from
the fence until the first verified write. Leave `target_ms` null if there
is no approved objective. Create a fresh record with restricted permissions.

```sh
umask 077
python3 tools/e8/capacity.py --template > "$PRIVATE/capacity-manual.json"
```

### Optional automated window measurements

Set `E8_CAPACITY=1` for the whole [paired run](exchange.md), including both
rounds. The default E7 and E8 commands retain the original two samplers.
The [additional observer](capacity_sample.py) runs only in the disposable
E8 lab. It reads the shared host cgroup and compares the limits inside the
pinned CE container and on the host before and after each window. It needs
readable cgroup v2 pressure counters, the local Docker socket at
`/var/run/docker.sock` and working PostgreSQL statistics on both sides.
Set the revision and binary SHA-256 from the independently verified build
record before launching a fresh pair. A restart can use the values saved in A.

```sh
export E8_CAPACITY=1
export APPROVED_REVISION APPROVED_BINARY_SHA256
bash tools/e8/paired.sh --check-candidate &&
  bash tools/e8/paired.sh
```

The observer opens one read-only psql session per instance before the E7
start barrier. CE uses its internal PostgreSQL socket. Forge uses its local
lab PostgreSQL listener on loopback port 18452. The queries count active clients
and samples with at least one blocked active client. Each observer connection
occupies a slot, contributes to `peak_active` and adds work to its server. The database
byte and deadlock deltas cover only `gitlabhq_production` and `postgres`
respectively on CE and Forge. The two sides receive each request together.
The shared boundary timestamps and monotonic clock determine the offsets.

Each window writes a private `capacity-WINDOW.partial.json` under that
round's `results` directory. Only a completed window with both E7 resource
files gets the ordinary filename. A lost time slot, failed query, changed
database statistics epoch, counter decrease or missing field blocks
collection. Inspect `failed_at`, incomplete fields and `lost_samples` in
private diagnostics. An interrupted workload retains partial observations
even when the probes themselves succeeded.

The collector refuses a window if any `capacity`, `ce` or `forge` file for
that window still has the `.partial.json` suffix, even if a previous attempt
left a complete file beside it. Preserve the interrupted attempt separately.
Collect only from a complete run with its original files.

After filling the host and recovery sections of `capacity-manual.json`,
assemble the record from all four windows. Keep its candidate, input digest
and round fields blank for the collector. It checks each window against the
candidate and exact CE and Forge resource files and binds the result to the
completed round B `final.json`. The intermediate `input.json` predates the
B measurements. The collector does not evaluate the exchange.

Each automated window also records `ui_clients_sha256` over the browser
settings. The collector checks all four against the final input. Keep older
window files without this digest for historical review. A new collection
requires fresh measurements if those files lack the browser settings digest.

Both evaluators match each CE and Forge resource record to its original
round and idle or load window in `final.json`. Keep all measured fields
and their JSON types. Only `total.cpu_seconds` is excluded from this
comparison because E8 derives it from `total.cpu_ms`.

The collector keeps the original `round` and `window` on all four
observations and writes `windows_sha256` over the input digest and the
four labeled observations. Both evaluators verify the labels and checksum
to detect accidental changes or a mix of runs with identical durations.
Keep the four original files for review. The checksum cannot authenticate
the observer. If a labeled record lacks the checksum, collect it again
from the original files. Both evaluators require `database_includes_observer`
to be true in every labeled window. Leave `round`, `window` and
`windows_sha256` out of manual records. Older unlabeled records remain
readable without this check.

```sh
python3 -B tools/e8/capacity_sample.py --collect "$E8_LAB" \
  --record "$PRIVATE/capacity-manual.json" > "$PRIVATE/capacity.json"
```

### Measurement definitions

Record host details, recovery intervals and the acknowledgment ledger
manually. With the optional observer disabled, also collect the window
fields and input identity below and save the complete record as
`$PRIVATE/capacity.json`.

- In `host`, record the CPU model, installed RAM in bytes, storage type and
  filesystem, and network path and link speed where applicable. Use classes
  of devices and interfaces without host identifiers. The E8 environment
  supplies client versions and the pinned image and binary digests.
- For each round and each idle and load window, capture the cgroup v2
  `cpu.max`, `memory.max` and `cpuset.cpus.effective` strings as
  `cpu_max`, `memory_max` and `cpus` on both sides. Confirm shared
  limits before recording `shared: true`. Both sides must match the E8
  environment. Record `elapsed_ms` from the shared stop timestamp minus the
  shared start timestamp. The collector retains this interval from each
  private window file. If an older record lacks the interval, reassemble
  it with a fresh template and the original files. Keep the existing host
  and recovery evidence. Never estimate the interval from a sample count.
- Sample the common cgroup at the E8 boundaries and every whole second
  strictly between them. For example, 60000 ms gives 61 samples and
  60001 ms gives 62 samples. Count `samples` and record `lost_samples`
  explicitly. Record deltas for `memory.events` fields `oom`, `oom_kill`
  and `high` (as `memory_high`), `cpu.stat` field `nr_throttled`
  (as `cpu_throttled`) and `io.pressure` full-stall total microseconds
  (as `io_full_us`). Reject resets, gaps or missing counters. Shared
  pressure cannot identify which application caused contention.
- For each PostgreSQL instance, record `max_connections`, peak active
  client sessions and the count of samples containing blocked active sessions
  from `pg_stat_activity` and `pg_blocking_pids`. Record deltas of
  `temp_bytes` and `deadlocks` from `pg_stat_database` for the tested
  database. Use the same cadence and count successful and lost samples.
  Check each instance’s `max_connections` across idle and load in the
  same round. PostgreSQL sets this limit at startup. Neither driver
  restarts the database between these windows. The two sides and the
  instances started after transfer can have different limits.
  Set `database_includes_observer` to true for each window that counts
  the SQL observer as an active session on both sides. The automated
  collector sets this flag and requires a positive active count at every
  sample. A manual count that excludes the observer can be zero. A blocked
  sample always requires at least one active client besides the observer.
- In `first_ms`, record the first observed offset from the window start
  for each nonzero `cpu_throttled`, `memory_high` and `io_full_us`
  counter. Include `ce.db_full` or `forge.db_full` when sampled active
  sessions reached that instance's connection limit. Use an empty object
  if no signal appeared. The earliest observed signal is a reason to
  investigate. An empty observation cannot establish spare capacity.
  The automated observer records offsets as integer milliseconds. The
  sample at 0 ms establishes the cgroup baseline, so only `ce.db_full`
  or `forge.db_full` can appear then. The next poll starts at 1000 ms or
  later. The final sample uses the shared `elapsed_ms`. Unlabeled manual
  records can retain fractional offsets.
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
- Set `input_sha256` to the SHA-256 of the completed round B `final.json`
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

When rechecking an older run, inspect `rounds.<round>.state.<side>.supplemental.lfs`
in `final.json` and the recomputed E8 report. For both rounds on `ce` and
`forge`, `passed` must be `true`. The `content_sha256` field must match the SHA-256
of the 65,536-byte payload [lfs.sh](lfs.sh) generates for that `run_id` and round.
Round B writes a new payload. If the original input lacks any of the four
receipts, keep it for historical review and repeat the paired run.

The evaluator checks each raw `ci.pipeline` row against the
[client](../e7/ci.sh) contract. For each round and side it requires two
warm-ups and 20 timed pipelines. Each row must report the integer
`bytes` in the profile (`ci_payload_bytes`, currently 65,536). Each `queue_ms` must equal the sum of
the producer and consumer queue times at microsecond precision, even
when a wrong value would leave the p95 unchanged. The two jobs run in
[successive stages](../e7/ci.yml), so their combined queue time must fit
inside the observed pipeline duration. Submission can overlap the first
queue. The evaluator recomputes the three nearest-rank queue percentiles
independently for each series. Only the timed queue p95 enters the comparison.

Every generic package publication and download must report the profile's
65,536 bytes, including warm-ups. The [Registry client](../e7/registry.sh)
uploads each file and verifies its download byte for byte through the
[edge proxy](../e7/edge.cjs). In each load window the proxy must therefore
record at least 6,553,600 bytes in each direction on each side. Other
services can count the same traffic again. Their totals cannot establish
that the proxy observed it. This lower bound does not apply at idle.

Each OCI push must be followed by a pull of the same image. During warm-up
and load, the client reports the combined bytes of the config, compressed
layer and manifest. That positive integer must match for the push and pull
on both sides at the same position in the run. The total can vary by tag.
These counts check paired transfers. The client also verifies the actual
downloaded bytes against the files it pushed.

For each load window, sum the observed image sizes once per push. The
`registry` service must account for at least that many bytes in each
direction. The `proxy` must cover both this OCI total and the Generic package
traffic above. The [E7 counter collector](../e7/resources.rs) records the
outer TLS connection separately from the proxy's Registry connections.
These checks use the measured sizes for the same side and round and exclude
warm-ups. Extra traffic on another service cannot fill a gap on either hop.

The cgroup observer and both databases must cover every scheduled slot.
Their shared interval and the two E7 process intervals must differ by less
than 100 ms. For each E7 process sampler, `periodic_ms` is the elapsed
time before waiting at the final barrier. The array `periodic_offsets_ms`
records the start of each poll from the monotonic clock. Each full second
of that interval must contain one poll, including client setup. The last
partial second may contain one poll if it started before the stop signal.
Only the final boundary snapshot is outside the array. A new capture is
required for records made before E7 recorded these offsets.

Each E7 process interval (`elapsed_ms`) must reach 60 seconds at idle and
under load, including the final barrier wait. The [driver](../e7/phases.sh)
stops load sampling after both clients finish. A shorter interval fails
validation even when all planned operations completed.

The periodic phase must cover at least 60 seconds at idle. Under load the
driver waits for both clients after each family. The evaluator sums the
slower side's elapsed work for each family as a lower bound on that phase.
The [registry client](../e7/registry.sh) also waits for its peer before
each publish, download, push and pull. Each client records `start_us` and
a duration to the nearest microsecond on the same host clock. During both
warm-up and load, neither client may start the next operation before
both previous operations finish. Each load must follow its warm-up, and
round B must start after round A finishes. For the load window, the evaluator counts
the time from the first start to the last finish, including waits between
pairs. Operation latency and throughput still exclude the waits. Repeat
the measurement if a wall clock adjustment invalidates the sequence.

The evaluator counts API group wall time once per concurrency level.
With four workers the [API client](../../examples/e7/api.rs) divides
80 timed requests into 20 per worker. It writes each worker's requests together.
Preserve row order. Within each group of one or four workers, the time
spent on serial requests by any one worker must fit the shared wall time.
An impossible interval invalidates that operation's throughput.

Both collection and evaluation check the E7 process breakdown for every
window. The [E7 sampler](../e7/resources.rs) reads `getconf CLK_TCK` on
the host to convert process CPU ticks to milliseconds. This single-node
profile requires the same `clock_ticks_per_second` on both sides in all
four windows. The value can differ between independent runs on different hosts.

Each side must include the runner, edge proxy, registry and TCP
relay. CE must also include the Omnibus root, SSH forwarder, NGINX, SSH
daemon, PostgreSQL, Gitaly, Puma and Sidekiq. GitCrab includes the server
and PostgreSQL. All reported services count toward the totals, including
additional Omnibus workers. Disk and TCP bytes must sum exactly. CPU time
must agree with the CPU ticks after E7 rounds down to whole milliseconds.
For PSS, E7 includes the final snapshot, sums whole KiB samples and rounds
each mean down to whole bytes. Keep the recorded total mean. Summing the
rounded service means can give a smaller value.

For each service and the total, at least one sample must reach the
reported peak and none may exceed it. The simultaneous PSS peak must be
at least the largest service peak and at most the sum of service peaks.
The summary cannot reconstruct short peaks between snapshots.

There is no tolerance for a slower p95, lower throughput, higher queue p95
or higher idle or load CPU or PSS.

```sh
python3 tools/e8/capacity.py --input "$E8_LAB/b/results/final.json" \
  --record "$PRIVATE/capacity.json" --evaluator "$E8_EXE" > "$PRIVATE/capacity-result.json"
```

The evaluator must return the same exchange record as the sealed input.
The capacity check requires a completed round B, matching fence and
resume attempt IDs, and the verified source dump digest for each direction.
It compares the reported recovery intervals to the original fence, read
and write timestamps.

The SQL digests must differ. `direct.sh` restores two full dumps and
requires opposite origin markers in the issues table. Restoring one dump
twice cannot satisfy both checks.

Exit 2 means invalid evidence. Exit 1 means a failed measurement or open
downtime decision. Exit 0 applies only to this measured profile and selected
target. The separate `e8_passed` field preserves the full exchange verdict.
A capacity comparison can succeed while other compatibility requirements fail.

### Prepare a redacted comparison

Use the [Markdown exporter](capacity_table.py) to recompute the comparison
from the same private inputs. It produces 60 operation rows, eight process
and eight database rows, four shared cgroup windows, recovery times and
verified acknowledgment counts. It keeps the first saturation signal and
all missed thresholds. The exit codes above also apply to this command.
Keep the table on exit 1. Exit 2 produces no report.

```sh
python3 -B tools/e8/capacity_table.py --input "$E8_LAB/b/results/final.json" \
  --record "$PRIVATE/capacity.json" --evaluator "$E8_EXE" > "$PRIVATE/capacity.md"
```

Review the candidate and profile digests before sharing the table. Add
reviewed descriptions of the CPU, RAM, storage, network and client versions
separately. The exporter omits free text, run IDs and private ledgers.
Keep both JSON inputs and all original samples private.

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
