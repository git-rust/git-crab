# Verify the HTTP and direct DB Swap reports together

Use a finalized [HTTP contract ledger](publication.md), the independently
retained ledger receipt and scoring lock, and the original private
[direct transfer evidence](swap_report.md). Keep the source revision, binary
digest and swap receipt outside the submitted artifacts. This command checks
existing results offline. It needs no database, container or running server.

```bash
check_transfer_evidence() {
  python3 -B tests/compat/benchmark/joined_report.py "$@" \
    --ledger "$LEDGER" --scope "$SCOPE" --rules "$RULES" \
    --receipt "$LEDGER_RECEIPT" --lock "$SCORING_LOCK" \
    --source "$GITCRAB_REVISION" --binary "$BINARY_SHA256" \
    --swap "$SWAP_RESULTS" --swap-receipt "$SWAP_SHA256" \
    --serial "$SERIES" --serial-lock "$PLAN_LOCK" --serial-receipt "$SERIES_RECEIPT" \
    --out "$FRESH_DIRECTORY"
}
check_transfer_evidence write
check_transfer_evidence verify
```

Use a new private destination outside the checkout and all input directories.
Both commands rebuild all files directly from raw inputs. The swap receipt is
the SHA-256 of the entire original results file. The serial lock comes from
`serial_report.pin` before measurement. Omit the three serial flags together
to inspect a bundle without performance data. For HTTP trends, pass the five
`--previous-*` inputs documented for the HTTP publisher to both commands.

## Read the results

Start with `compat_report.md` and `summary.json`. The latter contains independent
summaries, a pending evidence list, and hashes for every child artifact and
the top-level transfer table. Review these sections separately.

* `http/` includes the domain and direction tables, cases, first failing
  steps, blockers and dashboard. Score only the required HTTP outcomes.
  Serial and historical CSVs appear only when supplied.
* `swap/` contains seeds, replay selectors, object diagnostics and receiver
  failures for B and C. The same CE pin, candidate commit and binary are
  necessary for current evidence. A different swap build stays historical.
  A matching build alone cannot prove the same host, data, or attempt.
* `transfer.csv` gives the receiver gates and counts for each direction.
  Verified reads, committed writes and downtime remain unverified. A startup
  check or rolled-back write cannot establish a recovery duration.

Exit 0 requires a passing HTTP profile, a passing serial series, both direct
diagnostic subsets for this build and no historical comparison blocker.
Exit 1 means the report reproduced but some requested evidence is historical,
missing or unsuccessful. Exit 2 rejects invalid inputs, an unexpected HTTP
build or a changed report, including extra files. Use the same independent
inputs for verification. The digests inside the report alone are insufficient.

The serial budget covers one profile. No exit code confirms full direct
compatibility, conversion, capacity or readiness to release. Implementation
review, inventory coverage and the other drivers require their own evidence.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_joined_report --timeout 90
```
