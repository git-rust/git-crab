# Read a private issue from the CE sidebar

Use the same [disposable T03 inputs](graphql_search.md) as the search
diagnostic. Keep all output private. Pin the scope, GraphQL inventory,
binary and source independently and clear external server settings.
Use a new directory for each run.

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
python3 -B "$b/graphql_sidebar.py" capture "${common[@]}" \
  --binary "$FORGE_BIN" --out "$OUT/sidebar.json"
```

Retain the printed digest separately as `SIDEBAR_SHA256`. A difference
exits 1. Check the receipt and the affected observations before proceeding.
A local match exits 0. An invalid fixture or unverifiable input exits 2.

```bash
draft=(
  --reviews "$REVIEWS" --e8 "$E8_EXPORT" --profile "$PROFILE"
  --profile-receipt "$PROFILE_SHA256" --receipt "$SIDEBAR_SHA256"
  --capture "$OUT/sidebar.json" --out "$OUT/draft"
)
python3 -B "$b/graphql_sidebar.py" write "${common[@]}" "${draft[@]}"
python3 -B "$b/graphql_sidebar.py" verify "${common[@]}" "${draft[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_sidebar --timeout 90
```

## Evidence to inspect

Create two private projects in different groups. Each issue has local
number 1 and a distinct global identity. The Reporter inherits membership
only in the first project. The outsider has no membership.

1. Read the fresh issue as all three actors.
2. As owner, mark it confidential and set a due date, label and milestone.
   As Reporter, add a personal to-do.
3. Restart the server and read the edited issue again.
4. Clear all four fields and complete the Reporter's to-do.
5. Restart again and check the cleared state.
6. Request the same issue number from the second project.

Before each phase's GraphQL requests check both issues and the pending
to-do list over REST as each actor. A wrong REST identity, state or
visibility blocks capture. The six original sidebar documents use the
`namespace` alias. A hidden project must produce a present null value
without errors. Keep HTTP 200 with errors as a difference. Compare the
complete projected values including opaque IDs, references and the
milestone path. The initial projections follow the planning examples in
`examples/e8/probe/graphql.rs`. The edited states and personal to-do are
local expectations that still require a CE run.

Each run records 108 GraphQL observations and checks 54 REST readbacks.
The owner edit and reset count once each under `issueDueDate`. The
Reporter's two writes count under `issueTodos`. Across six legs this adds
18 cases and 672 planned steps. Leave the general `Query.project` binding
untouched. The draft remains unapproved and awards zero paired passes.
