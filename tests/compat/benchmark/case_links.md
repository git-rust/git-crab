# Review candidate REST bindings

This offline tool builds a private, unapproved review queue from the F01 inventory
and the W01, W03, W05, W08 and W09 typed profiles. Use a retained selector index
and matching reports from one build. Keep the scope and selector receipts outside
the input directories. The two receipts identify `scope.lock.json` and
`summary.json` respectively.

```sh
python3 -B tests/compat/benchmark/case_links.py write \
    --scope "$SCOPE" --scope-receipt "$SCOPE_SHA256" \
    --selectors "$INDEX" --selector-receipt "$INDEX_SHA256" --evidence "$REPORTS" \
    --source-sha "$BUILD_SHA" --binary-sha256 "$BINARY_SHA256" --out "$PRIVATE/proposals"
python3 -B scripts/compat.py run compat.benchmark.test_case_links
```

Repeat with `verify` to re-read the input files, reconstruct the selector index
and compare all four outputs. The helper accepts only evidence with every
planned step recorded for a case on the same REST signature. An observed
denial or other HTTP failure remains a call. A skipped step cannot qualify.
The profile must retain every transfer leg. Two fixture configurations or
a missing role, client and state combination require manual review.

* `proposals.jsonl` contains proposed additions in F01 review format.
  Existing bindings, owner disagreements and untyped reports remain separate.
* `sources.jsonl` links to the CE anchor, driver revision, private report
  checksum and one-based lines in the retained observations file.
* `profile.json` preserves the underlying case specifications and planned legs.
* `summary.json` lists pending reasons, counts by domain and output checksums.

Review the proposed role, configuration and data state against the driver
before accepting any row. Use a new directory when trying
`inventory.py --reviews` with these proposals. Keep the original lock and
recompute the coverage index against the new scope. Check every additional
case required for the same route. A local call can suggest a case for mapping.
It cannot verify an implementation, approve an exclusion, cover a restored
write or establish a match. Approval and behavioral votes stay disabled.
