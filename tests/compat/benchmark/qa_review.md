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
