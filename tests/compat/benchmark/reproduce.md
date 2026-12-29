# R03. Compare two HTTP report rebuilds offline

This control checks repeatability of a locked [R01 export](publication.md)
for #891. It reads two existing experiments. It makes no network requests,
runs no product services and never awards readiness. A repeated defect can
yield a reproducible report. A repeated boot failure still blocks its leg.

## Inputs

Use a clean checkout of the intended verifier with Python 3.12 and the
standard library. Keep all private data and command output outside that
checkout. Use synthetic data.

* Collect the exact same F01 scope directory and F06 rules file for both
  experiments. Each experiment must have a unique run ID. All other
  [ledger](ledger.md) run fields must match, including the CE image, both
  source revisions, driver, binary, runtime, clock, machine, configuration,
  workload profile, fixture digest and seed.
* Retain each [scoring lock](scoring.md) from before its run, and the separate
  receipt from ledger sealing. Obtain these digests from an independent
  record. Computing them from submitted materials during review would allow
  users to replace both a payload and its expected digest.
* Produce a distinct report directory per experiment with the R01 write
  command. Retain the report even when R01 exits 1 because product behavior
  differs or a leg could not run. R01 exit 2 means invalid evidence.
* If the exports contain serial measurements, also retain each P02 plan
  lock and trial receipt independently. Provide the original canonical
  series files as written with `ledger.encode`.

## Verification

Run the following command at the repository root, using separate shell
variables for the two sets of trusted inputs.

```bash
python3 -B tests/compat/benchmark/reproduce.py \
  --scope "$scope_dir" --rules "$rules_json" \
  --first-bundle "$ledger_a" --first-report "$report_a" \
  --first-lock "$precommit_a" --first-receipt "$receipt_a" \
  --second-bundle "$ledger_b" --second-report "$report_b" \
  --second-lock "$precommit_b" --second-receipt "$receipt_b"
```

For serial reports append all six arguments to the same command.

```bash
  --first-serial "$series_a" --first-serial-lock "$serial_precommit_a" \
  --first-serial-receipt "$trial_receipt_a" \
  --second-serial "$series_b" --second-serial-lock "$serial_precommit_b" \
  --second-serial-receipt "$trial_receipt_b"
```

1. Independently validate each receipt, every referenced observation and
   the complete artifact set. Expand the workload from the profile and
   locked attempt counts. Omitting the last planned attempt fails even if
   both ledgers omit it. Explicit blocked rows remain observable.
2. Run the existing R01 rebuild, including F01 reconciliation, F05 policy
   evaluation and F06 scoring. Verify every output byte against its own
   supplied report, including Markdown and any serial CSV.
   Independently derive the [diagnostic rows](reproduce_details.md) from
   the sealed event index and F05 outcomes. Require both the CSV and the
   HTML fields and titles to agree before comparing the two runs. A
   repeatable error in the exporter can otherwise pass a byte comparison.
   Exit 2 with `first.diagnostics` or `second.diagnostics` identifies the
   affected run without printing private values.
3. Match records by case, leg, attempt, step and side. Preserve step order
   within attempts. Apply F05 projections independently on each side so
   that bound IDs can change without hiding changed references, types,
   status codes, order or effects. For a blocked step or failed projection,
   require exact canonical private observations from that point on for
   that side and attempt. This conservative fallback can surface noise
   in failing payloads.
4. Compare the cases, bindings and blocker tables, per-attempt outcomes,
   execution counts, denominators, decisions, domains and review counts.
   Compare exact serial statistics, plan digests, trial-level metric pairs,
   decisions and blockers per leg. Only after independent verification,
   omit run-bound locks, receipts and raw trial digests from the cross-run
   summary comparison. Raw measurements can contain different clock origins.
   This comparator intentionally has no statistical tolerance for changed
   published metrics. A drift requires investigation, even for passing budgets.

The command emits one JSON object. Exit 0 means the normalized reports
reproduced. Exit 1 means both exports verified but their results drifted.
Exit 2 indicates invalid or incomparable inputs, such as a changed build,
reused run or edited export. The `changes` counts are diagnostic categories
that can overlap. They are never a count of bugs or a compatibility score.
Up to 20 counterexamples use R01 aliases. Resolve them privately using
`publication.alias(case_id)` and `publication.alias(step_id)`.

## Offline controls and limits

```bash
python3 -B scripts/compat.py run compat.benchmark.test_reproduce --timeout 90
cd tests/compat/benchmark
python3 -B -m unittest \
  test_reproduce.Reproduce.test_red_report_can_reproduce \
  test_reproduce.Reproduce.test_same_score_and_distinct_failed_case \
  test_reproduce.Reproduce.test_both_reports_omit_final_planned_attempt
```

These synthetic controls exercise exit codes 0, 1 and 2, respectively.
They use temporary directories and do not simulate independent operators.
Two run IDs and independently entrusted receipts cannot on their own
establish who ran a test or whether fresh services were used. This step
does not authenticate operators or measure capacity. R00 controls,
transfer integrity, B/C, E8, rollback, matched capacity, full clean runs
and R02 handoff require separate evidence. All readiness flags remain false
and those gates remain blocked even when a narrow HTTP profile reproduces.
