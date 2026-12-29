# Cold application, warm PostgreSQL

Use [cold-app-v1](workloads/cold-app-v1.json) on a clean driver checkout
and a private PostgreSQL 17 installation. Choose an absolute GitCrab
binary and a new trial file outside the checkout. Verify the source
commit and binary independently before running.

```sh
b=tests/compat/benchmark
python3 -B "$b/timed_cold.py" --binary "$binary" --binary-sha256 "$binary_sha256" \
  --source-sha "$source_sha" --out "$trial"
python3 -B "$b/timed_cold.py" --binary-sha256 "$binary_sha256" --source-sha "$source_sha" \
  --verify "$trial" --sha256 "$receipt"
```

Record the receipt separately. The [local launcher](samples_local.py)
creates a fresh database and a non-admin owner before the timed window.
This warms PostgreSQL and can warm host caches. The timer starts just
before the server process context is entered. The launcher waits for
the HTTP and SSH listener log messages without making HTTP probes.
The child binary check precedes the only authenticated request.
The window ends when the first GET of the owner completes and decodes.
The verifier checks monotonic listener, executable check, dispatch and
request intervals. Polling and the cost of hashing the executable are
included in the total and shown separately from request time. This is
a local harness measurement. Differences in binary size can affect it.

Exit 0 requires the expected owner and no CI activity. A wrong response
returns 1 with the first outcome preserved. A blocked run or invalid
receipt returns 2. There are no retries or warm-up requests. One sample
cannot support any percentile, a paired claim or a release decision.
Use `python3 -B scripts/compat.py run compat.benchmark.test_timed_cold --timeout 90`
for offline refusal and boundary checks.
