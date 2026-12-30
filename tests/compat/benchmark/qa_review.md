# Draft six inherited Developer bindings for F01

The optional draft covers the four [REST writes](rspec_inherited_local.md)
and two [Git over HTTP pushes](rspec_push_local.md) from the same CE QA
spec. Each W01/T01 declaration gets one case, a translated client, the
Developer's group membership and all six required legs. The cases plan
visibility checks, the write, initial readback and readback after restart.
The subgroup push also plans receive-pack discovery.

## Reproduce the draft offline

Use Python 3.12, Git with `--no-lazy-fetch`, the pinned CE checkout and
the original unapproved [scope](inventory.md). Keep reports and output
private, outside both source trees. Record the SHA-256 receipts of
`scope.lock.json` and both complete report files at collection time.
Supply the trusted build's source SHA and binary SHA-256 independently.
The scope records its own compiler revision. Neither this command nor
the reports establish that a binary was built from its stated revision.

Use the two local driver instructions above to acquire the reports.
Recollect them if a driver changes. The push uses the REST fixture, so a
change there also invalidates the push report. The draft checks the current
drivers, the pinned Git object and declaration lines, the scope's inventory
digest, QA ID set and each observation including both readbacks.
The command runs no services, CE code or benchmark legs.

`summary.json` includes `local_families` for this six-ID selection. Its
denominator is the F01 QA catalog, independent of [native discovery](rspec.md).
The six API translations each count once as attempted when the local
observations verify, including a confirmed difference. The remaining
87 API and 275 browser IDs count as skipped by this selection and unassigned
by this adapter. Readbacks, including those after restart, add no attempts.
Regenerate older drafts before verification because the summary changed.

```bash
set -eu
umask 077
tool=tests/compat/benchmark/qa_review.py
common=(
  --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_SHA256" --ce-source "$CE_SRC"
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
  --inherited "$OUT/inherited-local.json" --inherited-receipt "$INHERITED_SHA256"
  --push "$OUT/inherited-push-local.json" --push-receipt "$PUSH_SHA256"
)
python3 -B "$tool" write "${common[@]}" --out "$OUT/qa-only"
python3 -B "$tool" verify "${common[@]}" --out "$OUT/qa-only"
python3 -B scripts/compat.py run compat.benchmark.test_qa_review --timeout 90
```

The standalone `reviews.jsonl` contains just six proposed updates.
Keep the original routing inputs when recompiling F01. To append to a
previously verified REST draft, supply both independent output digests
from its trusted summary. The draft must start with the scope's exact
routing reviews, if present, followed by REST proposals. The check
reconciles roles, clients, data states, fixtures and case IDs, including
the repository profile. It rejects duplicate assignments and extra cases.
Verify the REST evidence separately before using this option.

```bash
base=(
  --base-reviews "$REST_DRAFT/reviews.jsonl" --base-reviews-receipt "$REVIEWS_SHA256"
  --base-profile "$REST_DRAFT/profile.json" --base-profile-receipt "$PROFILE_SHA256"
)
python3 -B "$tool" write "${common[@]}" "${base[@]}" --out "$OUT/with-qa"
python3 -B "$tool" verify "${common[@]}" "${base[@]}" --out "$OUT/with-qa"
```

Review `bindings.jsonl` alongside `reviews.jsonl` and `profile.json`.
Each binding records its source anchor, actor, operation, local class,
driver and report digests. The Git status is the subgroup's discovery
response. It is null for a parent push. A subgroup 404 remains a
`difference` against the expected 403. The adapter accepts only the
documented success, exact denial and corroborated missing-resource
classes with complete controls. Other results need separate review.

Exit 0 confirms generation or byte-for-byte reproduction. Exit 2 means
the inputs or output failed validation. Inspect `summary.json` for local
outcomes. Both `difference` and `local_match` leave the draft unapproved,
all six legs blocked and behavioral passes at zero. Adoption and paired
execution are separate steps.

## Add four original RSpec examples to an existing draft

Use the [isolated RSpec transport](rspec_users_native.md) for the three Users
examples and the nested file example. Collect four reports against one
unapproved F01 scope using the same GitCrab build, Ruby, gems and PostgreSQL.
Write the Users runs to `users.json` and `users_altered.json` and the file
runs to `file.json` and `altered.json`. Use `--change` only for the two
altered reports. Keep their four receipts independently of the captures.

```bash
tool=tests/compat/benchmark/qa_native_bindings.py
args=(--ce-source "$FOSS" --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256"
      --binary-sha256 "$BINARY_SHA256" --source-sha "$SOURCE_SHA"
      --captures "$OUT" --users-receipt "$USERS_SHA256" --users-altered-receipt "$CHANGED_USERS_SHA256"
      --file-receipt "$FILE_SHA256" --altered-receipt "$CHANGED_FILE_SHA256" --out "$NEW_DRAFT")
python3 -B "$tool" write "${args[@]}"
python3 -B "$tool" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_qa_native_bindings --timeout 90
```

This review accepts only the four demonstrated outcomes. The two baselines
must pass. The altered user lookup must fail only the second example. The
altered file read must fail after three requests without a delete. An
unrelated failure, a different driver or an unobserved control stops the
review with exit 2. Preserve the original failed reports for diagnosis.

Exit 0 means that the review reproduced the base inventory and checked
the original IDs, lines, runtime pins and request sequences. Inspect
`bindings.jsonl` and the four new cases before recompiling the scope with
the new `reviews.jsonl` and validating `profile.json`. The three W01 reads
and six W03 steps expand to 54 planned steps over six legs. Control failures
do not add cases. The file case ends with deletion acceptance. Neither its
eventual completion nor a paired run is established. Keep the original
inputs and receipts private. These checks do not attest the capture host.

## Draft three project webhook cases

Run the [local webhook diagnostic](rspec.md#three-translated-project-webhook-checks)
twice from fresh data with the same build, PostgreSQL version and draft
scope. Save the SHA-256 of each private report independently. The journal
digests should differ across projects and fresh runs and remain identical
after each restart. Preserve any differences, including timestamp precision.

```bash
args=(
  --ce-source "$CE_SOURCE" --scope "$SCOPE" --scope-receipt "$RECEIPT"
  --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
  --profile-receipt "$PROFILE_SHA256" --source-sha "$SOURCE_SHA"
  --binary-sha256 "$BINARY_SHA256" --capture "$FIRST" "$SECOND"
  --receipt "$FIRST_SHA256" "$SECOND_SHA256" --out "$NEW_DIR"
)
for mode in write verify; do
  python3 -B tests/compat/benchmark/qa_hook_bindings.py "$mode" "${args[@]}" || exit 1
done
```

The compiler rebuilds F01, verifies the current driver and receiver,
then checks both retained summaries against the three pinned W10 QA
anchors. It rejects a copied journal, incomplete delivery counts, changes
after restart, inconsistent or unknown differences, score claims and
already assigned QA IDs. Only the live diagnostic can compare delivery
bodies with private journals. The offline step cannot establish provenance
if the original receipts are lost. The draft adds three cases and 126
planned steps over six legs and contributes zero behavioral passes.
