# Review frontend GraphQL operations with imported fragments

This optional [F01](inventory.md) step extends the review of standalone CE
documents. Run it on a draft with its original review stream and full profile.
It reads pinned Git objects. No requests, browser sessions or database changes
are involved. It adds no scenarios or votes.

## Selection rules

1. Reproduce the [T03 source inventory](graphql.md) from GitLab FOSS 19.6.2
   at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Check the draft, its
   compiler inputs, the profile and all existing case bindings. Keep the
   original review bytes as the prefix of the new review file.
2. Consider unreviewed `ce_frontend` GraphQL files with one required T03
   operation. Require the exact path, Git blob, declaration line and owner.
   Keep the source on T04 and the operation on T03 with all six legs.
   A source with a prior review, an exclusion or an existing case stays as is.
3. Parse the source with GraphQL.js 16.11.0. Follow explicit relative imports
   and the CE aliases `~/`, `ee_else_ce/` and `shared_queries/`. Require a
   single operation in the declaring file and only fragments in its imported
   files. Reject cycles, unknown paths, extra operations, `@client` markers
   and directives other than `@skip` and `@include`.
4. Validate the entire document including all imported definitions against
   the pinned CE introspection. Duplicate, missing and unused fragments fail
   this check. Compare the printed document byte for byte with the output
   from the [browser operation loader](../graphql_catalog.cjs). Dropping a
   variable or changing an alias prevents a link.
5. Link only the declaring file to its exact `graphql_operations` key.
   Imported fragment files keep their own owners and review states. Sharing
   a fragment establishes no other consumer's behavior.

## Reproduce

Use Python 3.12, Git with lazy fetching disabled, Node.js and the trusted local
GraphQL.js package directory. Keep the CE Git objects available. Supply the
SHA-256 of `scope.lock.json` and the profile from independent trusted records.
The lock pins the review stream. Use a fresh private output directory outside
the checkouts and scope.

```bash
umask 077
b=tests/compat/benchmark
args=(
  --scope "$DRAFT" --scope-receipt "$LOCK_SHA256"
  --reviews "$REVIEWS" --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256"
  --ce-source "$CE" --graphql-module "$GRAPHQL_MODULE" --out "$OUT"
)
python3 -B "$b/graphql_imports.py" write "${args[@]}"
python3 -B "$b/graphql_imports.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_imports --timeout 90
GRAPHQL_MODULE="$GRAPHQL_MODULE" node --test "$b/graphql_documents.test.cjs"
```

Review `source-links.jsonl` for the source and fragment anchors, operation
kind and projected document digest. `summary.json` gives the number of new
links and the reasons for skipping other frontend GraphQL files. Exit 0 means
the proposal was reproduced. Invalid inputs or output drift exit 2. A
correctly reproduced proposal keeps `approved=false`, zero requests and zero
behavioral passes.

For the T04 draft with plan SHA-256
`c0dd54b94001348ed45df226fdee7366748c662f2af3c448230da223dd59d785`,
expect 255 new links across 168 queries, 69 mutations and 18 subscriptions.
The 136 imported files remain independent. The original 3,063 review entries
remain intact. All 628 cases are preserved byte for byte in `profile.json`.

After review, use a separate directory for the new F01 draft. Inspect its
diff and remaining blockers. An unapproved inventory exits 1.

```bash
python3 -B "$b/inventory.py" --ce-source "$CE" --e8 "$E8_PLAN" \
  --previous "$DRAFT" --reviews "$OUT/reviews.jsonl" --out "$NEW_DRAFT"
```
