# R01 public inventory and planned coverage

Use [scope_table.py](scope_table.py) with the original [F01 lock directory](inventory.md)
and the exact JSON list of cases supplied to [F06](scoring.md). Keep both inputs
private. Use independently retained SHA-256 receipts for the bytes of
`scope.lock.json` and the profile file. The lock binds `inventory.jsonl`.
The GitCrab revision here identifies the scope compiler checkout. This
report contains no observations of a candidate build.

## Reproduce

Run the offline controls from the repository root.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_scope_table --timeout 90
```

Choose a fresh output directory outside both the checkout and the inputs.
Use a trusted local CE 19.6.2 source checkout at
`1d622aeef067af01274e9569ac3760c8c15c7e1d` for scopes with exclusions.
For other scopes omit `--ce-source "$CE"`.

```sh
python3 -B tests/compat/benchmark/scope_table.py write \
  --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" \
  --profile "$PROFILE" --profile-receipt "$PROFILE_RECEIPT" \
  --ce-source "$CE" --out "$OUT"
```

Run the same command with `verify` to regenerate the output in memory and
compare all file names and bytes. Exit 1 indicates a consistent inventory
with no paired verdict. Exit 2 indicates unavailable or inconsistent inputs,
an invalid public bundle or an output error. No command grants release approval.
For a negative replay, truncate a CSV in a disposable copy of the output.
Verification must return 2 even if only its final newline was lost.

A combined report builder can use
`scope_table.rebuild(scope, scope_receipt, profile, profile_receipt, ce_source=ce)`
with `Path` arguments and textual digests. It returns a mapping of file names to
bytes. The standalone verifier expects exactly that set of files. The builder
reads the inventory incrementally and never copies it into the output.

## Find missing fixture bindings

Add `--binding-gaps` to both `write` and `verify` with a separate output
directory. This runs the same inventory, profile and partition checks in
memory. It exports two files for the people assigning fixtures.

* `binding-gaps.csv` lists each required key with `no_mapping` in
  `untested.csv` exactly once, using the same domain, kind and public ID.
  It includes the T suite, severity and an E8 assignment flag. A historical
  assignment alone provides no executable binding. `missing_inputs` lists
  absent field names. Client names, roles, raw IDs and fixture values
  stay private.
* `binding-summary.json` preserves the scope summary and input pins.
  `gaps` equals required keys minus mapped keys. `assigned_e8_gaps`
  counts gaps with a prior E8 assignment. `partial_matrix` counts gaps
  with all inputs present but missing combinations. The summary also
  binds the CSV bytes with SHA-256.

A cell is one role, client, data state and leg. `missing_cells` counts
uncovered cells among all combinations of the declared axes. When any
axis is empty, the count is `N/A`. Cases covering the same cell count
once. A named case with a missing fixture, unknown case ID or missing leg
still fails verification. An empty gap list can coexist with unresolved
source dispositions. The exit codes and lack of behavioral credit stay
the same.

## Units and privacy

* `inventory.csv` lists counts by domain and kind. `coverage.csv` consolidates
  each domain. `scope.md` presents the totals. `scope-summary.json` records
  version 1, input pins, the canonical F06 profile hash, counts, blockers
  and the absence of paired results.
* Every F01 key occurs once in one of three lists. `untested.csv` contains
  all applicable keys, including pending dispositions and mapped cases.
  `nonvoting.csv` identifies linked keys, their targets, repository metadata
  and reviewed support entries. `exclusions.csv` requires the EE-only reason,
  review issue and digest of a nonblank source line at the pinned CE revision.
  Exclusions trigger a separate non-excluded projection for checking mapping
  counts. F06 does not accept such a scope for a full behavioral claim.
* Each public ID equals `publication.alias([kind, id])`. A reviewer with the
  private inventory can reconstruct this join. Paths, case names, request
  data and free-form explanations stay private. A reviewed support reason
  is represented by a digest. The public domain and kind fields use closed
  vocabularies. Digests make records linkable across exports.
* `needs_review` counts unresolved dispositions. `implementation_pending`
  counts applicable keys without a reviewed implementation status. The
  reviewed count sums absent, partial and needs-tests dispositions.
  `mapped` counts keys whose cases cover all advertised role, client, state
  and leg combinations. Reusing one case across two keys still adds only
  one profile case and one set of planned steps. The public lists are
  recounted independently and checked against both tables and the JSON.
* Neither a mapping nor an implementation review proves a test ran.
  Behavioral coverage, conditional agreement and confirmed compatibility
  remain N/A. A [finalized paired ledger](publication.md) and its reviewed
  policies are needed to report those measurements. These checks rely on
  the original F01 and profile receipts and do not replay CE discovery.
