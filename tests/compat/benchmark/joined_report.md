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

## Check startup intervals on empty schemas

Supply all four inputs to replay the [D02 and D03 checks](schema_receiver.md)
against the same GitCrab revision and binary as the HTTP ledger. Use local
Git repositories with the pinned migration sources and the independently
retained five-file receipt. This step reads Git objects offline.

```bash
startup=(--startup-ce-source "$CE_CHECKOUT" --startup-d02 "$D02_DIRECTORY"
         --startup-d03 "$D03_FILE" --startup-receipt "$APPROVED_RECEIPT")
check_transfer_evidence write "${startup[@]}"
check_transfer_evidence verify "${startup[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_joined_startup --timeout 120
```

With these inputs, summary version 6 includes `startup`, the verified SQLx
row count, the driver revision and the digest of `startup.csv`. The table
keeps the native control and both CE DDL copies separate. Each interval
starts on a monotonic clock just before launching GitCrab.
`startup_ns` ends at the observation of a ready receiver or an exited process.
`empty_list_read_ns` ends after the readiness check and a successful
`GET /api/v4/projects` returning an empty list. A read may equal the
observation interval at the clock's resolution. Durations must be positive
signed 64-bit integers. Missing durations, reads after the observation and
conflicting exit evidence return 2 even when the file digests agree.

A repeated refusal returns 1 and retains both elapsed intervals. A refused
receiver has no read time. Neither the native control nor successful reads
on empty copies establish that populated data survived. Both direct rows in
`transfer.csv` keep their read, write and downtime cells unverified. These
trials have separate clocks, add zero behavioral votes and cannot establish
a shared attempt with DB Swap. The receiver check verifies consistency of
the retained records. It cannot authenticate their collection.

## Reconcile a complete source inventory

Add `--inventory` to both commands to require [F01 source tables](scope_table.md)
against the sealed HTTP profile. The run must contain the pinned family counts,
source plan, full six-leg bindings and a verified implementation disposition for
a non-provisional result. Use the same frozen scope and ledger receipts. The
publisher checks the inventory and case list again. A missing family, another
revision or a changed profile is an error. The current HTTP scorer rejects
exclusions. A separate inventory review cannot waive that gate.

The `inventory/` directory answers which source IDs a domain owns and which
outcomes provide evidence for them.

* `inventory.csv` groups by domain and kind. `coverage.csv` groups by domain.
  `coverage.json` contains both the overall and per-domain counts, the original
  plan and profile digests, the ledger receipt and the provisional flag.
* `outcomes.csv` maps each completely bound ID to outcome keys in
  `http/cases.csv`. Use `http/bindings.csv` to look up all contributing cases
  and `http/details.html` to inspect failed attempts. Two IDs can point to
  the same outcome. Only the HTTP table scores it.
* `untested.csv` distinguishes pending dispositions, missing mappings and
  unresolved outcomes. A difference takes precedence over an unresolved
  sibling under the existing scoring rule. Inspect individual legs before
  diagnosing the cause. A match requires every bound outcome to match.
* `nonvoting.csv` lists support and linked IDs. `exclusions.csv` retains the
  exclusion columns even when there are no rows. The independent scope
  publisher provides source review for excluded inputs.

For each group, applicable equals matched plus different plus untested.
A source ID and a behavioral outcome have different denominators. Only
the HTTP profile reports agreement and compatibility. Missing C transaction
probes in that ledger remain unresolved even if both probes succeeded in
the separate DB Swap archive. A common binary cannot prove a common run.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_inventory_evidence --timeout 90
```

## Report a synthetic recovery independently

To include a [D07 control](rollback.md), retain its private JSON and SHA-256
separately. Supply the limits declared **before** that control. For example,
when the plan allows no acknowledged loss and 60 seconds each for recovery
and downtime, add these arguments to both invocations above.

```bash
check_transfer_evidence write --recovery "$D07" --recovery-receipt "$D07_SHA256" \
  --rpo-ns 0 --rto-ns 60000000000 --downtime-ns 60000000000
check_transfer_evidence verify --recovery "$D07" --recovery-receipt "$D07_SHA256" \
  --rpo-ns 0 --rto-ns 60000000000 --downtime-ns 60000000000
```

The default export stays at version 1. Supplying the D07 pair produces
version 2 with a separate `recovery.csv` and a `recovery` summary. The
reader verifies the five source digests and reconstructs the assessment
from the original evidence. It publishes neither the raw journal nor
database identifiers. A substituted receipt, changed source, altered
limit or edited table returns 2.

Read, write, receiver fence and verified rollback intervals share the
interruption timestamp. RTO ends at verified rollback and downtime ends
at the verified write. Zero RPO requires the complete acknowledgement
reconciliation. An omitted target stays unset even when the actual value
is zero. A blocked control identifies its first missing stage and leaves
times unverified. Any unset, exceeded or blocked requested control
prevents exit 0. These measurements describe only a separate synthetic
PostgreSQL and Git exercise. They cannot fill the B or C transfer cells,
change HTTP scores, certify application rollback or grant release approval.

## Reconcile a repeated E8 capacity series

Keep the [E8 v1 plan, precommitted lock, private trial directory and index
receipt](capacity_pairs.md) separately from the serial HTTP trials. The
`after` revision and executable digest must both match the requested HTTP
build. The collection context binds the E8 host and workload separately.
A shared build does not imply a shared environment, data set or attempt.

```bash
check_transfer_evidence write --capacity-plan "$E8_PLAN" --capacity-lock "$E8_LOCK" \
  --capacity-series "$E8_SERIES" --capacity-receipt "$E8_INDEX_SHA256"
check_transfer_evidence verify --capacity-plan "$E8_PLAN" --capacity-lock "$E8_LOCK" \
  --capacity-series "$E8_SERIES" --capacity-receipt "$E8_INDEX_SHA256"
python3 -B scripts/compat.py run compat.benchmark.test_joined_capacity --timeout 90
```

With all four inputs the joined summary uses version 3. Both commands replay
every scheduled trial from its pinned files. The `capacity` summary retains the
plan, receipt, comparison status, blockers and per-build recovery bounds.
The CSV files below remain separate from `http/performance.csv`, `transfer.csv`
and the optional D07 `recovery.csv`.

* `capacity/attempts.csv` lists each slot, including failed attempts. Read and
  write times in milliseconds start at the E8 write fence. The downtime
  target applies to the time to verified writes. Rollback is a separate
  duration. The E8 round B workload spans both transfer directions in the
  declared mode, so these numbers cannot fill DB Swap's B or C cells.
* `capacity/metrics.csv` gives medians, exact paired deltas, relative changes
  in percent and loss counts for CE against each build and before against
  after. The metric name identifies the round, operation or resource window
  and unit. A blank change denotes an undefined percentage. Inspect the
  inconclusive flag for sparse percentiles and unstable series.
* `capacity/pairs.csv` preserves the exact baseline and candidate values per
  pair, including fractions. A median of zero can hide one losing pair.

A recorded failed attempt retains the other slot timings and suppresses both
comparison tables and aggregate recovery bounds. An inconclusive or regressed
series prevents exit 0. A missing slot, an incomplete set of options or a
different build is invalid and returns 2. A consistent series cannot satisfy
a missing serial budget, change HTTP votes or establish capacity, rollback,
conversion or release readiness.

## Inspect a converted E8 exchange

Add the following options to the two `check_transfer_evidence` commands
above. Keep the SHA-256 of each private input independently. Use the
original round A `results/input.json`, the resumed `results/final.json`
and the E8 evaluator's `results/report.json` for that resumed exchange.

```bash
conversion=(--conversion-a "$ROUND_A" --conversion-a-receipt "$ROUND_A_SHA256"
            --conversion-final "$FINAL" --conversion-final-receipt "$FINAL_SHA256"
            --conversion-report "$REPORT" --conversion-report-receipt "$REPORT_SHA256")
check_transfer_evidence write "${conversion[@]}"
check_transfer_evidence verify "${conversion[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_joined_conversion --timeout 90
```

With only the round A file and receipt, both commands produce a version 4
assessment with no replay or timing credit and return 1. This covers
a run that stopped after the two isolated migration checks. Supply the
final input and evaluator report together when a resumed run is available.
Version 4 can also include the independent E8 capacity series and D07 control.

* `conversion/stages.csv` lists each direction's migration, [D05 converter
  checks](conversion_stages.md), missing stores and inherited reads, and the
  transfer mode reported by the evaluator. Neither migration result decides
  whether a converter ran.
* `conversion/intervals.csv` measures elapsed milliseconds from the E8
  write fence to verified reads and writes across **both** targets. The
  third row gives the gap between the two verifications. These intervals
  belong to the continuous converted exchange. They cannot establish
  DB Swap downtime or a rollback time.
* `summary.json` records the driver, input digests, conversion stages,
  evaluator outcome and counts of matching fixture digests. The reader
  checks the same run, build, source round, attempt, migration records and
  original subset reports. It compares both evaluator states to the resumed
  input and checks the SQL dump receipts and timing bounds.

Only a complete two-way conversion can supply times. Check the inherited
commit IDs and newer pipelines, changed refs, 88 events, fresh deletion,
single delivery and durable edits and deletions. Reconstruct the expected
final CI artifact digest from the pipeline ID and commit in each round on
each side. Do the same for the deterministic generic package payloads
`1.0.100` and `4.0.100` from `tools/e7/registry.sh`. These comparisons
use recorded digests. The publisher does not download the original bytes,
execute a converter or rerun the Rust evaluator.

A failed evaluator still blocks exit 0 even if a separate workload failure
left usable conversion times. An interrupted or blocked transfer without
timings remains unverified. A mismatched receipt, substituted source,
contradictory time or edited table returns 2. Conversion adds no HTTP votes.
Independent object reconciliation, paired compatibility and release review
remain outstanding even if the supplied records agree.

## Inspect rollback trials for that converted exchange

The E8 evaluator emits a budget for each round. The reader now checks both
budgets even without a lab receipt. A skipped round must have no measurements
in the evaluator output. A failed budget cannot support a passing evaluator
verdict. The reader rejects missing or contradictory budget records.

For a continuous two-way conversion, supply the operator's private
[E8 lab record](../../../tools/e8/exchange.md#check-a-candidate-against-the-pinned-inventory)
and a SHA-256 of that file retained separately. Keep the three conversion
files and their receipts from the previous section. Use both commands within
the approved time window.

```bash
rollback=(--conversion-lab "$LAB_RECORD" --conversion-lab-receipt "$LAB_SHA256")
check_transfer_evidence write "${conversion[@]}" "${rollback[@]}"
check_transfer_evidence verify "${conversion[@]}" "${rollback[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_joined_rollback --timeout 120
```

The operator's `input_sha256` binds the canonical JSON of `final.json` using
`tools/e8/candidate.py`. The conversion receipt and optional capacity observer
hash the original bytes. Retain both digests. The reader checks the candidate,
client versions, initial fixture identity, exchanged origins, both SQL
manifests and verified read and write clocks. If the operator includes a
`capacity` record, its build, file digest, timing, objective and three sets
of post-write observations per direction must agree with the rollback trial.
This comparison does not assess the resource windows. Use the independent
[repeated series](#reconcile-a-repeated-e8-capacity-series) for resource deltas.

With the operator record the joined summary uses version 5. Inspect
`conversion.rollback` for the downtime objective, remaining margin in
milliseconds, both evaluator budget statuses and the rollback counts.
`conversion/rollback.csv` has four rows, one per trial and direction.
Both directions share a trial duration. Do not sum those two cells.
The post-write population includes the earlier accepted writes. Count
each trial separately, even if both clients generated identical digests.
A write counts as verified when the accepted digest occurs in the restored
and the rolled-back stores. A missing write counts once even if both copies
lost it. Unexpected writes are the union of both readbacks minus accepted
writes. The later trial must retain every accepted write and add at least
one per direction. The public bundle omits operation IDs and private labels.

An open or missed downtime objective, a lost or unexpected write, or a
measured budget failure prevents exit 0. A missing trial, duplicate digest,
changed identity or expired lab record returns 2, including on verification.
Keep expired captures for historical review. The operator supplies the
trusted record and must retain the original client logs. The join cannot
detect an operation omitted from every log or prove independent collection.
It does not evaluate access grants, certify full rollback or authorize release.
The D07 control, direct transfer cells and HTTP scores stay separate.
