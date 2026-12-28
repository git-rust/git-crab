# W07R protocol diagnostic

This diagnostic drives GitCrab locally through the coordinator protocol. It does not
install or invoke a Runner, spawn a shell for a job, interpret a script, fetch an
assignment URL or start an executor. The request client identifies a wire format in
its metadata. Official Runner, execution and CE parity credit stay blocked.

Use a non-root Linux lab with Python 3.11+, Git, PostgreSQL 17 tools and short temporary
paths. Supply a trusted local server and its independently pinned build SHA and digest,
a FOSS 19.6.2 checkout with request and Workhorse spec blobs, the F01 scope directory
and a fresh output outside source trees. Never provide a pre-existing endpoint or DB.

```sh
python3 -B tests/compat/benchmark/runner_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_runner_protocol
```

1. In a new private project, a real Git push writes an inert two-job fixture. Poll up to
   21 times for the queue. Check registration denial for Reporter, project scope,
   verification, paused and mismatched tags, assignment and lack of duplicate work.
2. Restart only the application after the first acknowledged trace chunk. Check the same
   running job, ownership, replay of the acknowledged prefix, gap rejection, cursor,
   continuation, ZIP upload, final trace checksum and transfer to the second job.
   Both success updates are synthetic protocol messages. No build was executed.
3. Compare successful aggregate state and exact job set, validate metadata, archive tree,
   trace, member bytes and denied reads. Restart again, read back and remove the test
   registration. Keep only selectors, protocol outcomes, exact-fixture digests, pins and
   the inventory. No raw job payloads, headers or credentials go into the output.

The range probe asks for bytes 2 through 8 and requires a 206 with the exact bytes
and Content-Range. A 200 carrying the whole ZIP is reported separately. The pinned
Workhorse sendfile test demonstrates local file slicing. It does not establish how the
CE artifact route behaves for every storage backend. Pair this route before calling it
a product discrepancy.

Exit 0 means the selected local expectations held, 1 means differences, blocked reads
or drift, and 2 means a lab failure. Assignment to W07R and borrowed W07 pipeline
metadata carry no execution credit. Pending work includes the official Runner and
executor, caches, secure files, retries, expiry and erasure, settings, UI, imported
jobs and every paired, swap, conversion and rollback leg.
