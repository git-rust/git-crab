# P01 process memory evidence

A Linux meter control for #886. It exercises two disposable, idle Python children with alternating 2 MiB anonymous mappings and no network traffic. It verifies a real memory trace, independently of CE, GitCrab, PostgreSQL and the E8 capacity gate. It cannot grant a benchmark pass.

## Run and replay

Use an existing private directory outside the checkout and a fresh output name. Keep the emitted SHA-256 separately. A control on the current checkout records the driver revision and dirty flag.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_memory_trace --timeout 90
python3 -B tests/compat/benchmark/memory_trace.py --out "$PRIVATE_DIR/meter.json"
python3 -B tests/compat/benchmark/memory_trace.py --verify "$PRIVATE_DIR/meter.json" --sha256 "$DIGEST"
```

The command creates a new 0600 file only after validation. The first, middle and last frames are baselines. Only the app grows in the second frame and only the worker grows in the fourth. Each peak must exceed that child's other samples by at least 1 MiB. The control allows two seconds between scan starts and two seconds per scan. Restricted procfs access, unsupported counters and missed samples block the control. Replay needs no processes, verifies the entire file digest and recomputes the summary. A digest supplied alongside an untrusted file establishes no provenance.

## Using the existing serial GET sampler

When the caller owns the actual web child, create a fresh probe per trial. Supply the preselected maximum gap between scan starts in nanoseconds. This is an upper bound on the scan itself and on each serial observation delay too.

```python
probe = memory_trace.Probe(web_process, worker_process)
plan = dict(roles=("app", "worker"), max_gap_ns=planned_max_gap_ns)
trial = samples.collect(target, count, fetch, probe)
bundle = dict(raw=probe.raw, summary=memory_trace.summarize(probe.raw, **plan))
memory_trace.reconcile(bundle, trial, target=target, count=count, **plan)
```

For a web process alone, omit the second argument and use `roles=("app",)`. Keep both records privately with the independent plan. The existing serial profile receives only app PSS in MiB. The callback adds scan time inside that profile, so both sides need the same instrumentation. Reconciliation checks all five app values and fits the entire scan between the expected scheduling boundary and each corresponding PSS timestamp, including the final scan after the last request. An unsuccessful serial trial cannot pass reconciliation. Its partial observations still belong in the failure record.

## Accounting boundaries

- A caller supplies direct, live `Popen` children. No PID input, process discovery, service-tree traversal or shared cgroup access. The caller and its client work stay outside the measured set. Each role keeps one PID and Linux start tick, checked around every read with the parent PID. Stored membership uses random per-trial aliases. Restarts, duplicate members and counter regressions invalidate the series.
- Scan order is app then optional worker. Each read is bracketed by `perf_counter_ns`. These are sequential, near-coincident observations. The raw series exposes scan duration, unequal gaps and the final post-trial read. Five boundaries cannot recover between-sample spikes or establish tail quantiles.
- `smaps_rollup` PSS, RSS, Swap and SwapPss use Linux kB multiplied by 1024. The sample mean is an integer byte average rounded down, without time weighting. For each metric the combined sampled peak is the maximum of the per-frame sums, consistent with the total PSS calculation in `tools/e7/resources.rs`. Summed RSS can double count shared pages. For two series of 2 MiB each with disjoint 4 MiB peaks, the combined peak is 6 MiB. A reported 8 MiB fails replay.
- CPU is the difference of user plus system ticks in `stat` between first and last observations, converted to whole milliseconds using SC_CLK_TCK. Disk byte counters are first-to-last deltas of `io` read_bytes and write_bytes. These describe the observation interval, including the final scan. Their precise boundaries differ from the HTTP latency window.
- The separate [periodic stack meter](stack_trace.md) covers a fixed process tree, cgroup memory and OOM counters, network I/O, database pressure and queue depth. Containerized Puma and live product comparisons remain open. The existing DB Swap driver is unchanged. This control only exercises the meter and its offline checks.
