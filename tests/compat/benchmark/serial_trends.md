# Compare two builds on the serial DB Swap profile

Use this check alongside [CE versus candidate comparisons](budgets.md) to
evaluate regressions between two GitCrab revisions with the same CE control.
Prepare two [raw direct transfer archives](swap_report.md) on isolated copies.
Verify each build and deployment outside this evaluator. Preserve the receipts,
capture all failed attempts, and use one trusted host monotonic clock.

| Leg | Baseline and candidate | Origin that changes |
| --- | --- | --- |
| A | GitCrab on native data | GitCrab seed |
| B | GitCrab on a copy of the CE seed | GitCrab receiver build |
| C | Pinned CE on a copy of GitCrab data | GitCrab seed build |

The C receiver binary stays fixed. Each measured trial must name its own
origin receipt. Direct B and C require both archives to pass the supported
receiver diagnostics for that direction. Never feed an E8 converted replay
or an unverified copy into those slots.

## Freeze the inputs

The version 1 JSON plan contains exactly `version`, `builds`, `trials`,
`count`, `noise_ppm` and `environment`. Use the [serial budget](budgets.md)
definitions for pairs, timed count, dispersion and eight environment digests.
Each of `builds.baseline` and `builds.candidate` contains a distinct clean
`source` revision, `binary` SHA-256 and `swap_receipt` SHA-256 of the entire
raw results file. See [the synthetic generator](test_serial_trends.py).

Before measurement keep this digest in a separate trusted record.

```bash
PYTHONPATH=tests/compat/benchmark python3 -B - "$PLAN" <<'PY'
from pathlib import Path
import sys
import ledger
import serial_trends
print(serial_trends.freeze(ledger.decode(Path(sys.argv[1]).read_bytes())))
PY
```

Generate each per-leg comparison with `serial_trends.plans(plan)`.
Store one JSON object with `lock` equal to the predeclared digest and
`results` containing exactly A, B and C. Record measurements in that order.
Each leg holds all alternating [trial records](test_budgets.py) plus a
`swap_receipt` on every trial. This additional field identifies which copy
was observed. For an unavailable leg, preserve the reason as an object
such as `{"blocked":"startup_refused"}`. Keep the attempted observations
and private incident separately. Retain the SHA-256 of the finished series.

## Review

```bash
python3 -B tests/compat/benchmark/serial_trends.py \
  --plan "$PLAN" --lock "$PLAN_LOCK" --series "$SERIES" --receipt "$SERIES_SHA256" \
  --baseline "$BEFORE_SWAP" --candidate "$AFTER_SWAP" --out "$NEW_DIRECTORY"
python3 -B scripts/compat.py run compat.benchmark.test_serial_trends --timeout 90
```

Review `summary.json` for raw pairs, losing pair indices, gates and blockers.
`performance.csv` shows medians and 95% intervals per comparison, with
latency in ns, successful requests per second and web process PSS in MiB.
Both absolute and relative changes compare candidate to baseline. A change
in response lengths blocks a positive decision even when total bytes agree.

Exit 0 requires all three serial budgets. Exit 1 preserves unavailable legs,
insufficient samples and regressions. Exit 2 rejects conflicting inputs.
Matching sizes cannot establish equal content. Archive identity and a receipt
cannot authenticate a real deployment or demonstrate successful recovery.
Keep capacity, queue, conversion and full transfer approval separate.
