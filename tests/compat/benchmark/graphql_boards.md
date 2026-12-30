# Group and project issue boards in T03

The [board driver](graphql_boards.py) sends ten CE query documents to a
disposable GitCrab server. It checks which issues belong to a board, who
can read it and which boards each user has visited. The workload covers
the five E8 reads in `tools/e8/project-queries.cjs`,
`examples/e8/probe/graphql.rs` and `examples/e8/probe/graphql/roots.rs`.
This fixture uses active private namespaces. Pending group deletion remains
a separate case.

## Run and verify

Follow the [private search prerequisites](graphql_search.md). Use the
[local inventory](graphql.md#disposable-candidate-mode) from the same
draft and candidate. Keep inputs, receipts and output private and outside
the checkouts. Use a new output directory for every run.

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
python3 -B "$b/graphql_boards.py" capture "${common[@]}" \
  --binary "$FORGE_BIN" --out "$OUT/boards.json"
```

Record the printed receipt separately as `BOARDS_SHA256`. Exit 0 means
all local observations matched expectations. Exit 1 preserves observed
differences for review. Exit 2 stops the run on a fixture failure,
inconsistent inputs or an invalid replay.

```bash
draft=(
  --reviews "$REVIEWS" --e8 "$E8_EXPORT" --profile "$PROFILE"
  --profile-receipt "$PROFILE_SHA256" --receipt "$BOARDS_SHA256"
  --capture "$OUT/boards.json" --out "$OUT/draft"
)
python3 -B "$b/graphql_boards.py" write "${common[@]}" "${draft[@]}"
python3 -B "$b/graphql_boards.py" verify "${common[@]}" "${draft[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_boards --timeout 90
```

## Expected observations

The owner creates a board in a private group and another in its project.
Each board has a separate list for the same group label. Because REST
omits the built-in lists, the setup reads their IDs and kinds from
`project_board_lists` in the disposable database. A Reporter inherits
access through the group. The outsider has no membership. Read each
selection as all three users in six phases.

| Phase | Check |
| --- | --- |
| Fresh | Read all three lists. Only Open contains the issue. Recent boards are empty. |
| Edited | Rename both boards, hide the group’s closed list and the project’s backlog, then rename and label the issue. Both lists now contain that issue. The owner visits the group board and the Reporter visits the project board. |
| Restart | Read the full lists in a new process. Only the label lists hold the issue. Check hidden columns and each actor’s own visits. |
| Decoy | Swap the board IDs for detail queries and list IDs for list queries. Expect a null board or empty list inside a visible parent. Search for the old issue title and a project in another group. Read board collections under the second private group and project. |
| Revoked | Remove the Reporter from the parent group. Both boards and direct list counts must now be hidden. |
| Final | Restart again. Verify the owner’s state and repeat the denial checks. |

Use the pinned CE resolvers `board_lists_resolver.rb`,
`board_list_issues_resolver.rb`, `board_list_resolver.rb` and
`recent_boards_resolver.rb` under `app/graphql/resolvers` for selections,
filters and visit scope. Require explicit null for hidden roots. Retain
GraphQL errors separately from null values. Preserve all selected card
fields in the value digest. Reduce the card URL to its path only after
matching the local origin. Check cursor presence on populated pages and
null on empty pages. The one-project page requires equal start and end
cursors.

The 13 combinations of document and target yield 39 role cases and 234
GraphQL reads. Another 126 REST reads check both namespace pairs, boards,
lists and the issue independently. Count the two board edits, one issue
edit, two visits and revocation once per leg. The 1,440 planned steps
span six legs. Setup mutations, introspection and REST checks add no
votes. The draft links `Query.boardList` to the six count cases. It
leaves shared roots unchanged and grants no CE parity or approval.
