# Diagnose the first merge request read

The pinned GitLab FOSS 19.6.2 API can return an explicit null count while a new
merge request is preparing. The same release's JSON schema accepts a missing
`changes_count` or a string. An explicit null violates the schema. This diagnostic
keeps the original `mr.read` failure intact.

## Reproduce offline

Use Python 3.12, Git, Ruby with `json_schemer` 2.4.0, local pinned CE Git objects
and the initialized `tools/ce` submodule. Supply a trusted artifact receipt and the
full candidate SHA from outside the bundle. Keep the synthetic run's private
`results.json` outside the checkout. A digest computed during review identifies
only the bytes examined.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_mr_schema --timeout 90
python3 -B tests/compat/benchmark/mr_schema.py "$RUN/results.json" \
  --candidate "$CANDIDATE_SHA" --sha256 "$APPROVED_RESULTS_SHA256" --ce-source "$CE_SOURCE"
```

The optional `--validator` accepts a separate local copy of the exact Ruby helper.
The CLI checks its digest, reads the MR schema and local references from the CE
commit into temporary storage, and validates four synthetic bodies. The count is
the only varying field. Missing and string are accepted. Null and integer must
both fail only at `/changes_count`. No archived body is sent to Ruby.

* Exit 0 confirms this specific early CE conflict and the same one-file count
  on repeat. A recognized first candidate reading is also required.
* Exit 1 indicates an incomplete pattern or a discrepancy requiring review.
  A different settled count or a schema-rejected integer on the candidate
  remains visible even when the reference failed its early check.
* Exit 2 rejects untrusted input or unavailable calibration.

## Evidence and limits

GitLab FOSS commit `1d622aeef067af01274e9569ac3760c8c15c7e1d` supplies these contracts.

* `lib/api/entities/merge_request.rb` lines 14–22 and 72–77 expose the diff's
  `real_size` and describe asynchronous preparation of the count and diff refs.
  `doc/api/merge_requests.md` lines 4546–4552 document initial empty fields.
* `spec/fixtures/api/schemas/public_api/v4/merge_request.json` lines 128–130
  declare a string. The required list omits the count.
* `spec/requests/api/merge_requests_spec.rb` lines 1807–1836 compare the value
  with the prepared diff size. Line 2044 covers the capped string format.
  This diagnostic uses only DB Swap's fixed one-file example.

The pinned schema SHA-256 is `133c9c7e6a66d37657155838a87930465ff553173e898a1d6122c4d917503366`.
The validator SHA-256 is `baabb373247682d71678749c4050ec9354159f6a1fa64f0532d1ffb884586304`.
The helper is identical at tools/ce revisions `a492cc19` and `e8a5aad3`.

In GitCrab `f4dcd58a6db2e51bc0966c74908e34b5cfe2de9d`,
`src/v4/merge_requests.rs` lines 374–378 initialize the count to null and
populate it from a saved diff. `tests/compat/db_swap/upstream.py` lines 39–47
retain only the schema name and error count. An explicit null and the single
rejection are consistent with the calibrated failure. The archive cannot
recover the original error text. The later owner read follows a Reporter read,
notes and state changes. They cannot establish an exact preparation delay,
same-actor parity, or a full MR match.

The library function `extract` classifies only the pinned archive. The CLI
also runs `calibrate`. Neither changes any input or awards a behavioral pass.
