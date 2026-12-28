# P02 offline checks before comparing local recordings

[The local P01 driver](samples_local.md) records two timed observations per operation. This check compares the observed inputs of two distinct GitCrab revisions, without inferring which one is faster. Pin both files independently and keep the raw captures and output outside the checkout.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_serial_inputs
python3 -B tests/compat/benchmark/serial_inputs.py \
  --baseline "$BEFORE" "$BEFORE_RECEIPT" "$BEFORE_SOURCE_SHA" "$BEFORE_BINARY_SHA256" \
  --candidate "$AFTER" "$AFTER_RECEIPT" "$AFTER_SOURCE_SHA" "$AFTER_BINARY_SHA256" \
  --out "$PRIVATE_DIR/inputs.json"
```

The check verifies both receipts, declared revisions, executable digests and complete local replays. Use the same host monotonic clock with the baseline before the candidate. A candidate warm-up at or before the baseline's final post-request probe flags a possible overlap. Increasing timestamps alone cannot establish that the clocks share an origin.

The output includes each operation's response body lengths in order, warm-up then two timed reads. It compares each position and flags variation within one recording even when totals agree. For example, an extra byte on user responses can cancel a missing byte on project responses in the combined total. The check reports both changes. It also checks the driver revision, PostgreSQL version, Linux CPU tick rate and synthetic fixture digest. A new README commit can change the fixture digest. Different body lengths and digests warrant review and provide no diagnosis on their own.

- Exit 0 means these observed fields match. Equal lengths do not establish equal payloads.
- Exit 1 means at least one input difference or unresolved time order. Review `input_differences` in the report.
- Exit 2 means invalid records or arguments, unavailable files or an invalid destination.

Both valid outcomes leave `serial_budget_met` and `capacity_verified` false. The files lack a precommitted alternating schedule, release and environment evidence, a saturation check and sufficient samples for p95 and p99. Keep them separate from [paired budget evaluation](budgets.md) and E8 capacity observations.
