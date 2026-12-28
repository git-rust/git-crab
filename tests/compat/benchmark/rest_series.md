# Serial REST diagnostics for one GitCrab build

Use the [local REST prerequisites](rest.md), PostgreSQL 17 tools, a clean test
checkout, the pinned CE source, a retained [F01 lock](inventory.md) and a private
scratch directory. Use a disposable Linux account without external service URLs
or credentials. Supply a trusted local server executable and its previously
recorded checksum. The source revision is a declaration by the builder.

```sh
python3 -B tests/compat/benchmark/rest_series.py \
    --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_SHA256" \
    --source-sha "$SOURCE_SHA" --scope "$SCOPE" --scope-receipt "$SCOPE_SHA256" \
    --ce-source "$CE" --out "$PRIVATE/series"
python3 -B scripts/compat.py run compat.benchmark.test_rest_series --timeout 90
```

The scope receipt is the SHA-256 of `scope.lock.json`. Use a new output directory
each time. The command starts the default W01 through W11 REST drivers, including
W07R, one at a time. Each gets its own disposable project and database.
The separate OCI protocol control and opt-in extensions stay outside this run.
The fixed input list accepts neither a remote endpoint nor a custom command.

Inspect `series.json` for driver results. Code 2 means at least one driver
could not furnish a complete diagnostic or an input or output check failed.
Code 1 means at least one driver flagged a completed report for review.
Code 0 means all drivers returned zero and produced indexable reports.
Read the underlying steps even on zero. Individual observations can still
need CE review. A fatal driver failure leaves a gap and the other domains
continue. Keep the whole directory private.

Use `evidence/` and `index/` together for [case review](case_links.md).
Only completed receipts matching the source, binary and driver revisions
can enter the index. The W01 sidecar is copied with its receipt. A partial
index may help diagnose a failed series. No index is written if every driver
fails. All paired and restored legs remain blocked. These results have zero
behavioral votes.
