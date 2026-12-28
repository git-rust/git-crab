# Verify both directions from one DB Swap archive

Run the offline projection after the direct exchange. Retain the SHA-256 of
the original private results file, clean build revision and binary hash
independently when collecting it. The requested revision and binary refer
to the build under review. Either difference marks the entire archive as
historical. A matching pair of strings alone cannot prove build provenance.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_swap_report
python3 -B tests/compat/benchmark/swap_report.py write \
  --results "$ARCHIVE/results.json" --receipt "$FILE_SHA256" \
  --source "$CAPTURE_SHA" --binary "$CAPTURE_BINARY_SHA256" \
  --requested-source "$SHA" --requested-binary "$BINARY_SHA256" \
  --out "$PRIVATE/new-report"
```

Replace `write` with `verify` to re-read the input and compare every output
byte. Choose a new output directory outside the checkout for each write.

* `compat_report.md` separates seed failures, receiver gates and fixed
  signatures. Signatures can be deduplicated and carry no log chronology.
* `summary.json` records SHA pins, coverage counts, stage checks and the
  remaining requirements. The SQLx boolean indicates table presence only.
  For C, `explicit_targets` indicates whether both producer labels exist.
  Check `seed_identity` and `receiver_identity` for their consistency with
  the phase. Archives without either C label remain readable. Verifying a
  report written before these fields were added requires the old verifier
  or regeneration from the original trusted receipt in a new directory.
* `seeds.csv` lists both sets of 130 producer selectors. The origin of B is
  CE and the origin of C is GitCrab.
* `replay.csv` retains all 120 selectors in each direction, including those
  blocked before an HTTP request could run. An observation can still fail
  an object projection.
* `objects.csv` compares eight projections in each direction. See the
  [B](direct_b_objects.md) and [C](direct_c_objects.md) limits on masked
  identity, deleted objects and re-reading after restart.

Exit 0 requires all supported diagnostics on the requested build. Exit 1
indicates historical or incomplete evidence. Exit 2 rejects an invalid
receipt, binary, image or projection. These diagnostic tables never grant
behavioral passes or a release decision. A successful rollback probe alone
does not establish application writes. Keep the report private until review.
