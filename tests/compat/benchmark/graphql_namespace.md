# Project namespace checks

Use the pinned CE 19.6.2 server queries for the namespace sidebar and
work items. The fixture creates two private projects in separate groups.
Each has a marker issue with the same project-local IID. The owner must
resolve each namespace GID against its full path and the marker's global
work item ID and title. Project IDs and namespace IDs are independent.

The owner grants inherited Reporter access to one project and opens a
second issue there. After restart, the owner revokes the grant and closes
that issue. A second restart checks the updated counts, the revoked view
and the sibling project. Each phase checks REST visibility for both groups
and projects before collecting the GraphQL responses. The sidebar should
show one open issue after closure. The unfiltered work item count should
still include the closed issue. Hidden namespaces require an explicit null
field in a successful response.

Use a private empty directory outside the checkout, a clean disposable
GitCrab binary and a fresh local T03 inventory for the current draft.
The scope, inventory, binary, profile and capture digests come from
independent checks. Keep raw files on the local host.

```bash
umask 077
tool=tests/compat/benchmark/graphql_namespace.py
inputs=(--scope "$SCOPE" --scope-receipt "$SCOPE_SHA" --ce-source "$CE_SOURCE"
        --graphql-module "$GRAPHQL_MODULE" --inventory "$INVENTORY"
        --inventory-receipt "$INVENTORY_SHA" --source-sha "$SOURCE_SHA"
        --binary-sha256 "$BINARY_SHA")
python3 -B "$tool" capture "${inputs[@]}" --binary "$BINARY" --out "$PRIVATE/capture.json"
draft=(--profile "$PROFILE" --profile-receipt "$PROFILE_SHA" --reviews "$REVIEWS"
       --e8 "$E8" --capture "$PRIVATE/capture.json" --receipt "$CAPTURE_SHA"
       --out "$PRIVATE/package")
python3 -B "$tool" write "${inputs[@]}" "${draft[@]}"
python3 -B "$tool" verify "${inputs[@]}" "${draft[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_namespace --timeout 90
```

Exit 0 means the local responses matched the fixture expectations.
Exit 1 retains observed differences. Exit 2 blocks invalid inputs or
incomplete evidence. The draft links twelve operations and the namespace
root. All six legs remain blocked until tested on the appropriate pair.
