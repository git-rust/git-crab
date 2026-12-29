# Short GitCrab serial measurement

This P01 diagnostic combines [serial GET sampling](samples.md) with the [process meter](memory_trace.md). It exercises one clean GitCrab instance with PostgreSQL 17 and a private repository. It cannot grant an A/B/C comparison, an E8 capacity result, a speedup or a budget pass.

## Local collection and offline replay

Use Linux with readable procfs, Python 3.11+, Git, PostgreSQL 17 utilities on PATH and an already built trusted GitCrab executable. The caller supplies its independently pinned SHA-256 and full source revision. The source revision remains a declaration. The collector checks the binary file and the running executable against the expected digest. Use a clean checkout, at least 655 MiB free on a private scratch filesystem and a fresh output path outside the checkout.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_samples_local
python3 -B tests/compat/benchmark/samples_local.py \
  --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY_SHA256" \
  --source-sha "$SOURCE_SHA" --out "$PRIVATE_DIR/serial.json"
```

Record the printed SHA-256 independently as `RECEIPT`. Offline replay needs neither a live database nor an executable.

```sh
python3 -B tests/compat/benchmark/samples_local.py \
  --verify "$PRIVATE_DIR/serial.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$EXPECTED_BINARY_SHA256" --source-sha "$SOURCE_SHA"
```

The driver accepts no URL, database connection, credentials or PID. It creates a new Unix-socket cluster, checks its directory and disabled TCP listener, then starts the server on temporary loopback ports. One synthetic owner creates a private group, a private project initialized with a README and CI disabled, and one issue. The postcheck requires zero CI pipelines and jobs. All fixtures and processes are disposable. The private 0600 output retains raw timings, byte counts, outcome flags, process samples and opaque hashes. Failure leaves a blocked record when possible.

## Reading the result

- One warm-up cycle precedes two measured cycles of the same four GETs. Requests use fresh connections, one at a time. A digest over the fixture owner ID, project ID, issue IID and main commit must match across warm-up and both measured cycles. Response projection runs after measurement. Substituting a successful branch reply from a different commit fails this check.
- Replay checks the shape, pin declarations, timing order, response outcomes, throughputs and summary. Each operation's p50, p95 and p99 for duration and delay is recalculated by nearest rank. At two samples per operation, p50 is the smaller value, while p95 and p99 are both the larger value. `rank_quality` marks these tails insufficient using the existing minimum counts. The rates describe one short, closed-loop observation window, including measurement overhead.
- Each of five web-process scans must fit the corresponding sampling boundary. Scan start gaps, observation delays and scan spans are limited to five seconds. The collector records app PSS, RSS, swap, CPU and disk counters. It excludes the client, database and all other processes. The final post-request scan lies outside the HTTP rate denominator.
- Missing samples, changed process membership, inconsistent ranks, zero-work runs, incomplete setup and warm-up failures block verification. A file digest detects changes against an independently recorded receipt. It cannot authenticate the original host, fixture or program.
