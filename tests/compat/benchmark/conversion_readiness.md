# D05 retained preflight evidence

[Check both directions](conversion_readiness.py) before preparing an expensive
paired run. This offline verifier uses local Git, Bash, awk and Python. It reads
the selected source revisions and retained reports without invoking the candidate,
starting PostgreSQL or editing migration history.

## Inputs and run

Keep the [D02 receipt](reverse_inventory.md), both Git checkouts and the exact
JSON stdout from the [native preflight](conversion.md) with `--native` and the
[synthetic checkpoint tests](conversion_checkpoint.md). Use one candidate,
driver commit and PostgreSQL version across these runs. Keep independent
SHA-256 receipts for both reports at capture time. Exit 1 from either producer
can include a valid refusal. A later hash only identifies the retained bytes.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_conversion_readiness --timeout 90
python3 -B tests/compat/benchmark/conversion_readiness.py \
  --candidate "$CANDIDATE_SHA" --binary-sha256 "$APPROVED_BINARY_SHA256" \
  --ce-source "$CE_CHECKOUT" --d02 "$D02_DIRECTORY" --receipt "$APPROVED_RECEIPT" \
  --preflight "$NATIVE_JSON" --preflight-sha256 "$NATIVE_SHA256" \
  --controls "$CONTROLS_JSON" --controls-sha256 "$CONTROLS_SHA256"
```

The check binds both reports to D02's verified Git inputs, SQLx history,
database version and driver files. It rebuilds the expected control rows from
the source sequence, including absent versions. At migration 320 a changed
checksum at 310 leaves 291 rows and a complete prefix. Omitting 310 leaves
290 and breaks that prefix. Both must produce the E8 history refusal.
A changed wiki slug, populated pipeline name and saved migration run have
distinct expected outcomes. Forward marker and profile failures are independent.

## Interpreting the result

For candidate `7d4b47dea202ce6e01da597e11328bff97d13b9c`, three forward
and ten reverse controls agree. Forward needs a populated checkpoint to check
the installed Rails marker and profile. Reverse is blocked at migration 321
even with zero rows in `project_daily_fetches`. All four native fixture counts
differ from round A. The fresh database cannot establish checkpoint identity.

Exit 1 reports a verified blocker. The current synthetic suite requires 321,
which exceeds E8's reviewed limit of 320. Exit 2 covers inconsistent or
unavailable evidence, including missing native observations. No result grants
permission to convert. The executable digest binds the retained runs only.
Keep trusted build and capture records for provenance. Direct B/C, migration
diagnostics, both conversions and replay remain unexecuted and earn no
behavioral passes.

Use the [stage report](conversion_stages.md) to review DB Swap and E8 observations separately.
