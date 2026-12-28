# R00 issue delivery after merge

Use the [local contributor prerequisites](contributor.md) and a private temporary directory on Linux.
The W10 receiver binds a single ephemeral loopback port. Only its origin is permitted for the
disposable application. Keep at least 655 MiB free before starting.

```sh
python3 -B tests/compat/benchmark/contributor_hook.py \
  --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" \
  --ce-source "$CE" --lfs --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_contributor_hook
```

The owner registers an issue webhook after the W01–W05 contribution has merged.
The developer updates the linked issue with the merge SHA. The W10 receiver checks
the issue, project, actor, changed description and destination. The first request
is received in full. The driver stops its own verified sender before the first
acknowledgement and checks for one pending delivery and an empty journal.
After restart the receiver returns 503 on automatic retry. An owner resend of
that log entry must succeed with 200. All three attempts must have distinct
delivery IDs, a shared idempotency key and byte-identical payloads.

After membership removal and once more after restart, the developer's edit must
return 404. The owner must see the previous issue description, the original hook,
and the same two ordered journal entries. The queue must be empty and the receiver
must still have exactly three attempts when the final child shuts down.
The JSON section `hooks` records route names, statuses, queue and journal counts
and source anchors. Credentials, payloads and callback addresses stay in memory.

Use `--fault wrong-issue` with a separate output. The developer edits a real second
issue. Its successful PUT and valid callback must fail the W10 `event_to_issue`
check. The base contribution's own fault setting remains unchanged.

Exit 0 means the selected local checks held. Exit 1 indicates a difference and
exit 2 a blocked run. The queue and journal rules are GitCrab observations.
The pinned CE specs are source anchors only. This run gives no paired, swap,
performance or component credit. It excludes other integrations and uses no CI jobs.
