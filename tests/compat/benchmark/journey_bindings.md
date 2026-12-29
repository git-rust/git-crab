# Review two R00 GraphQL operations for F01

Use [the isolated GraphQL journey](journey_graphql.md) without LFS or a
fault. It reads the same private project as owner and developer at merge,
after restart, after removal and again on a fresh process after removal.
The developer label follows the same actor when access has been revoked.
The two CE documents check the viewer fragment and merge request statistics.
The supplemental R00 join is required to reproduce the capture but cannot
add a source key, case or vote.

Keep the trusted digests outside the supplied files. Use the exact source,
binary and clean driver revisions from the capture. Select the prior
[combined draft](graphql_imports.md) and its original review stream.
Use private directories outside the checkout.

```bash
b=tests/compat/benchmark
args=(
  --scope "$SCOPE" --scope-receipt "$SCOPE_SHA256"
  --ce-source "$CE_SOURCE" --reviews "$REVIEWS"
  --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256"
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
  --driver-sha "$DRIVER_SHA" --journey "$JOURNEY" --receipt "$JOURNEY_SHA256"
  --out "$NEW_PACKAGE"
)
python3 -B "$b/journey_bindings.py" write "${args[@]}"
python3 -B "$b/journey_bindings.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_journey_bindings --timeout 90
```

The reader reconstructs the ordered wire hashes from the CE sources and
fixed issue and merge request IIDs, checks the recorded classifications
and the REST and Git sequence, and checks every prior case binding.
It relies on the independently retained capture for the response checks.
Private response bodies are not retained. Exit 2 rejects a changed receipt,
an incomplete run, an altered result or a collision with existing reviews.

For each operation the two actors contribute one four-step case apiece.
Use `selectors.jsonl` to map each step to a captured selector.
Rebuild [the inventory](inventory.md) from the new `reviews.jsonl` and
use `profile.json` with that rebuild. Existing root assignments are
unchanged. In particular the project root belongs to W02 while the merge
request operation belongs to W05. Exit 0 confirms a reproducible draft.
All six legs still need independent execution.
