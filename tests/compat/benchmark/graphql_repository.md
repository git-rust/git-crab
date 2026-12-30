# Repository queries in T03

The [repository driver](graphql_repository.py) exercises 15 pinned W03
documents against a private GitCrab project. Twelve come from the E8
assignments. Three more query the branches and tags that point at or
contain a commit. Each document runs as the owner, a Developer, a
Reporter and an outsider.

## Run and verify

Use the [local inventory](graphql.md#disposable-candidate-mode), the
[private search prerequisites](graphql_search.md) and a Git client with
HTTP transport. Keep the candidate binary, CE source, GraphQL.js 16.11.0,
scope, reviews and profile pinned throughout the run. Use a fresh private
output directory outside the checkouts.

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
python3 -B "$b/graphql_repository.py" capture "${common[@]}" \
  --binary "$FORGE_BIN" --out "$OUT/repository.json"
```

Record the printed receipt separately as `REPOSITORY_SHA256`. Exit 0
means all local observations matched expectations. Exit 1 preserves
differences for review. Exit 2 stops the run on invalid inputs, failed
setup or an inconsistent replay.

```bash
draft=(
  --reviews "$REVIEWS" --e8 "$E8_EXPORT" --profile "$PROFILE"
  --profile-receipt "$PROFILE_SHA256" --receipt "$REPOSITORY_SHA256"
  --capture "$OUT/repository.json" --out "$OUT/draft"
)
python3 -B "$b/graphql_repository.py" write "${common[@]}" "${draft[@]}"
python3 -B "$b/graphql_repository.py" verify "${common[@]}" "${draft[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_repository --timeout 90
```

## Inspect the results

| Phase | Expected state |
| --- | --- |
| Fresh | Both branches and the baseline tag point to the first commit. A single blame group covers both lines. |
| Edited | One atomic push advances main and adds the release tag. Only line two changes. Its UTF-8 byte count grows by one. The snapshot branch and baseline tag stay put. |
| Restart | Repeat the reads after a process restart. The two commits appear newest first. The first commit still belongs to main and release even though those refs point at its child. |
| Snapshot | Read the original file from the snapshot branch, omit the conditional raw text field in getBlobInfo and search for an absent branch. Query references for the second commit. |
| Revoked | Remove the Reporter. Check for an explicit null project for that user and the outsider. Keep the Developer’s access. |
| Final | Restart again and repeat the main branch and membership checks. |

In every phase, inspect symbolic HEAD and all advertised refs. Fetch
main into an empty repository and check commit ancestry, tree entries,
file modes, blob IDs and exact bytes. REST independently checks the
project, membership list, main commit and both files for all four users.
These 66 readbacks supplement the 360 GraphQL reads.

The projections use `examples/e8/probe/graphql.rs`,
`tools/e8/project-queries.cjs` and the CE types in
`app/graphql/types/commit_references_type.rb` and
`app/graphql/types/repository/blob_type.rb`. The fixture pins the
candidate’s simple text viewer, protected main branch, unsigned commits
and disabled builds. It checks the full selected values including
nullable fields, blame groups, tag order and the original branch in
edit paths. Commit URLs must match the private origin before comparison
by path. The capture retains response digests and error classes.

The draft adds 60 role cases and 2,172 planned steps across six legs.
The push and revocation each count once per leg. The shared
`Query.project` root stays separate. This local run grants no paired
behavioral passes and leaves the draft unapproved.
