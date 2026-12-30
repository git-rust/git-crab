# Private group and project search

Run this F01 diagnostic with a private GitCrab build, a disposable PostgreSQL
17 cluster and the [local T03 inventory](graphql.md#disposable-candidate-mode).
Keep the CE source, local inventory, draft, current profile and review file
from the same preparation. Use GraphQL.js 16.11.0. Set the trusted SHA-256
values independently of the files being verified. Use a new directory
outside the checkouts.

```bash
umask 077
unset FORGE_REPOS DATABASE_URL BASE_URL
b=tests/compat/benchmark
common=(
  --scope "$SCOPE" --scope-receipt "$SCOPE_SHA256"
  --inventory "$T03" --inventory-receipt "$T03_SHA256"
  --ce-source "$CE_CHECKOUT" --graphql-module "$GRAPHQL_MODULE"
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
)
python3 -B "$b/graphql_search.py" capture "${common[@]}" \
  --binary "$FORGE_BIN" --out "$OUT/search.json"
```

Retain the printed receipt separately in `SEARCH_SHA256`. Exit 1 preserves
observed differences even when the program reproduced them. Exit 0 means
all local responses agreed with the projected expectations. Exit 2 blocks
invalid input, failed setup or an inconsistent replay. Neither a matched
response nor a verified difference awards a paired result.

```bash
draft=(
  --reviews "$REVIEWS" --e8 "$E8_EXPORT" --profile "$PROFILE"
  --profile-receipt "$PROFILE_SHA256" --receipt "$SEARCH_SHA256"
  --capture "$OUT/search.json" --out "$OUT/draft"
)
python3 -B "$b/graphql_search.py" write "${common[@]}" "${draft[@]}"
python3 -B "$b/graphql_search.py" verify "${common[@]}" "${draft[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_search --timeout 90
```

## Visibility and independent reads

The owner creates two distinct private groups with one private project each.
Three accounts send nine original CE documents per phase. The outsider
never receives access. The Reporter starts without access, inherits access
from the first group and loses it again. Check both transitions immediately
and after a server restart. The final control changes the search term, full
path or global group ID to the second group. Only its owner may see it.

Before each phase read both groups and projects over REST as all three
actors. Check the original resource IDs and paths. A setup or REST mismatch
stops the diagnostic. Preserve the exact GraphQL data shape, error class,
presence of null, and digest of the selected value. Reduce a web URL to
its path only after checking the disposable server origin. Do not publish
the capture or local addresses.

The project projections follow `examples/e8/probe/graphql/roots/projects.rs`.
The group resolver in `app/graphql/resolvers/namespaces/base_groups_resolver.rb`
accepts global IDs, and only one group matches each selection. The
`getGroup` query requires a present null group when hidden. Connections
require an empty node list. A null response with errors remains a difference
even with HTTP 200.

The 162 requests yield 27 role cases. Count the two membership writes once
in the owner case for `groupsAutocomplete`. Across six legs that gives 984
planned steps. Share only the W02 `Query.groups` and `Query.projects` keys
with their autocomplete cases. The separate `Query.group` E8 assignment
requires a pending deletion and board data. It stays open. The compiler
must still reject the full draft while other assignments are missing.
