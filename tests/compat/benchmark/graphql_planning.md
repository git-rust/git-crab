# Private milestones and labels in T03

Run the 13 documents pinned by `tools/e8/planning-queries.json`. Six of
them address both a group and a project. The driver covers all 19
document and scope combinations. It uses the original projected CE
documents and checks each source path, hash and root against T03.
Rebuild that inventory whenever the input scope changes.

Use the [private search prerequisites](graphql_search.md) and a fresh
private output directory. Keep the checkout, original draft, binary,
profile, reviews, T03 and independently pinned receipts together.

```bash
umask 077
unset BASE_URL DATABASE_URL FORGE_REPOS
b=tests/compat/benchmark
common=(
  --scope "$SCOPE" --scope-receipt "$SCOPE_SHA256"
  --inventory "$T03" --inventory-receipt "$T03_SHA256"
  --ce-source "$CE_CHECKOUT" --graphql-module "$GRAPHQL_MODULE"
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
)
python3 -B "$b/graphql_planning.py" capture "${common[@]}" \
  --binary "$FORGE_BIN" --out "$OUT/planning.json"
```

Store the printed digest separately as `PLANNING_SHA256`. Each command
exits 0 on local agreement and 1 on a recorded difference. Exit 2 blocks
an invalid fixture, mismatched input or inconsistent replay.

```bash
draft=(
  --reviews "$REVIEWS" --e8 "$E8_EXPORT" --profile "$PROFILE"
  --profile-receipt "$PROFILE_SHA256" --receipt "$PLANNING_SHA256"
  --capture "$OUT/planning.json" --out "$OUT/draft"
)
python3 -B "$b/graphql_planning.py" write "${common[@]}" "${draft[@]}"
python3 -B "$b/graphql_planning.py" verify "${common[@]}" "${draft[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_planning --timeout 90
```

## Inspect a run

Grant a Reporter access to a private group and its project. Create a
label and milestone on each. Compare owner, Reporter and outsider reads
before edits, after four REST edits, after restart, on searches for the
old titles, immediately after revocation and after a second restart.
A stale search by a member should return an empty connection. Hidden
resources should give a present null field without errors. Verify the
group and project records independently by numeric ID over REST before
each round. Stop if an edit changes identity or a readback fails.

Compare labels, milestone dates, state, global IDs, web paths and
connection shape as in `tools/e8/planning-queries.cjs`. For a populated
MCP milestone page require a nonempty string cursor and no next page.
Record cursor presence only. Check null on an empty page. The fixture
uses future milestones due in July 2042. Review those dates before
running with a later clock.

The run includes 342 GraphQL requests and 72 REST readbacks. Count the
four edits and one revocation once per leg. The resulting 57 cases
have 2,082 planned steps across the six legs. The 13 bindings are draft
source assignments. No shared root, paired result or approval is awarded.
