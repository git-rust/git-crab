# P01 periodic Linux stack trace

This #886 meter records a fixed app, worker and database topology on one host clock. It has two profiles. The CLI exercises three disposable Python children. A separate library entry point reads an isolated Linux stack supplied by a lab driver. Neither profile measures request throughput or grants an E8 or compatibility pass.

## Run the controls

Use a private directory outside the checkout. The collector opens a fresh 0600 file only after validation. Keep the emitted SHA-256 separately for replay.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_stack_trace --timeout 90
python3 -B tests/compat/benchmark/stack_trace.py --out "$PRIVATE_DIR/stack.json"
python3 -B tests/compat/benchmark/stack_trace.py --verify "$PRIVATE_DIR/stack.json" --sha256 "$DIGEST"
```

The CLI records the driver revision and dirty flag. It samples three direct children at 0, 250, 500, 750 and 1000 ms, allowing 200 ms to complete each scan. At the three interior slots a different child touches 2 MiB. Replay requires each child's PSS to exceed its other samples by at least 1 MiB at the planned slot. This control uses procfs. It starts no service, collects no shared counters and records `resources: null`. A digest checks integrity against a trusted receipt. It cannot certify the original host.

The [offline tests](test_stack_trace.py) run the full reader against synthetic procfs and cgroup files and a simulated PostgreSQL session. For five processes with 2 KiB PSS each and four disjoint 2 KiB increases, the combined sampled peak is 12 KiB, and the five-frame mean is 58 KiB divided by five. Four CPU ticks per process at 100 Hz give 200 ms total. One interface falling from 4 transmitted bytes to 0 fails even when the other interface masks that regression in the total. The tests also exercise a missing final slot, a missed deadline, changed start ticks, an unrelated query backend, a reset database epoch and an inactive stack.

## Capture in an isolated driver

The driver owns all children, runs the load generator elsewhere and retains its own immutable window plan. Start the persistent observer before counting processes. Choose an integer number of intervals between 2 and 10,000. For example, inside a lab driver with a preselected start time and a persistent, read-only SQL callback returning one decoded object per query, use

```python
import os

import ledger
import memory_trace
import stack_trace

plan = dict(start_ns=start, end_ns=start + 30_000_000_000, interval_ns=1_000_000_000,
            max_lag_ns=300_000_000, hz=os.sysconf("SC_CLK_TCK"), counts=expected_counts)
bundle = stack_trace.collect(
    dict(app=app, worker=worker, database=postmaster), plan=plan,
    observe=lambda: query_json(stack_trace.GITCRAB_SQL))
data = ledger.encode(bundle)
with open(private_fresh_path, "xb", opener=memory_trace.private_open) as output:
    output.write(data)
receipt = ledger.digest(data)
```

Keep the plan, receipt, source pins, configuration and workload timing evidence independently. Use a fresh path outside the checkout. For offline replay check the file digest against the receipt and call `stack_trace.verify(ledger.decode(data), plan=plan)`. The verifier recalculates every summary field. Reject an exception as an incomplete measurement and retain the failed attempt in the caller's ledger. Never substitute the CLI control.

- Supply three live `Popen` roots directly owned by the driver. Each count in `expected_counts` includes the named root and all descendants. The collector reads every thread's `children` file, checks parent PID and Linux start ticks, and pins membership across scans. It checks each process before and after the procfs reads. Unsupported procfs, process churn or a restart blocks this fixed-topology profile.
- All members must occupy a single dedicated non-root cgroup v2 leaf and one network namespace different from the driver. Membership in `cgroup.procs` must match exactly. The driver must ensure exclusive use of the network namespace. The meter checks namespace identities at scan boundaries and never enters a namespace, changes a limit or moves a process.
- The [GitCrab query](stack_trace.py) requires a dedicated PostgreSQL cluster with statistics enabled, full activity visibility and the same PID numbering as the collector. Set a statement timeout and an outer read deadline shorter than the scan budget. Execute each read in a fresh transaction. The same observer backend must belong to the database tree throughout the trial. Its activity contributes to active client counts. Queue depth counts pending runner jobs using the [worker predicate](../../../src/health/workers.sql), excluding bridges and retried jobs. A CE adapter and live validation on both products remain open.

## Interpret the measurements

The clock is `perf_counter_ns`. Each scheduled slot from start through end requires exactly one scan finishing within the planned lag. Frames bracket all reads. They include individual process read times, the cgroup and network scan start, and the pressure query start and completion. The maximum gap uses the first app read in each frame. Reads are sequential, and peaks or short-lived processes between scans can escape observation.

The [process meter](memory_trace.md) supplies CPU ticks, disk read and write bytes, PSS, RSS, swap and proportional swap. CPU milliseconds and disk bytes use first-to-last deltas. Role and stack peaks use per-frame sums. Memory means are unweighted integer bytes rounded down. RSS may count shared pages more than once.

Cgroup CPU uses microseconds. Memory and swap use bytes. The kernel's final `memory.peak` can include activity before the trial. Its increase and the largest sampled `memory.current` are separate fields. OOM events, OOM kills, memory high events, database temporary bytes and deadlocks are cumulative deltas. Network bytes cover every interface in the stack namespace, including loopback, with reset checks per interface before summation. These byte totals include internal traffic. Active, blocked and queued counts use sampled maxima. A valid trace can report saturation or failures. The result always keeps `capacity_verified` false.

Keep the [serial GET diagnostic](samples.md), [serial budgets](budgets.md) and [E8 checks](capacity_profile.md) separate. This meter does not bind resources to a specific client's workload, establish service equivalence or provide evidence for release acceptance by itself.
