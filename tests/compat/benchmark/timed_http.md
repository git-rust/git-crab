# Isolated P02 issue, GraphQL and wiki samples

Run one of the [pinned serial workloads](workload_profiles.md) on a fresh
GitCrab child and PostgreSQL 17 in private scratch. Use the clean driver
checkout and an absolute binary path. The source commit is a declaration,
so verify the build independently. Use a new private output path outside
the checkout for each attempt.

```sh
b=tests/compat/benchmark
profile=issue-write-v1
python3 -B "$b/timed_http.py" --profile "$profile" --binary "$binary" \
  --binary-sha256 "$binary_sha256" --source-sha "$source_sha" --out "$trial"
python3 -B "$b/timed_http.py" --profile "$profile" --verify "$trial" \
  --sha256 "$receipt" --binary-sha256 "$binary_sha256" --source-sha "$source_sha"
```

Record the emitted receipt separately. For an offline check, run
`python3 -B scripts/compat.py run compat.benchmark.test_timed_http --timeout 90`.

* `issue-write-v1` starts with zero issues and disabled CI. Each acknowledgement
  must match the next IID, title, owner, project and state with a distinct ID.
  The driver reads all 88 issues again by expected IID after the last sample.
  Acknowledgements and persisted writes are separate counts. Readback time
  stays outside the window. Only successful acknowledgements with matching
  readbacks count as persisted.
* `graphql-metadata-v1` sends the pinned T03 owner bytes on fresh connections
  and checks the metadata digest, envelope, JSON type and absence of errors.
* `wiki-search-v1` reuses the [wiki fixture and controls](timed_wiki.md).
  The GET has an empty body. The result digest includes hit order and context.

One client makes eight warm-up calls and eighty timed calls without retries.
The clock covers the local HTTP exchange and decoding. The wiki reader
also compares the projection inside each call. Monotonic per-call intervals,
five web-process samples at the window boundaries and quarters, and all
semantic failures are retained. The nearest-rank percentiles use every
timed call including failures. Eighty calls leave p99 sparse. Timing on a
shared host does not establish a performance budget. No paired comparisons
or compatibility votes are generated.

Exit 0 means the local assertions held. Exit 1 preserves observed differences,
including warm-up and post-window failures. Exit 2 indicates a blocked run or
rejected evidence. Partial records cannot verify. Keep every attempt private.
