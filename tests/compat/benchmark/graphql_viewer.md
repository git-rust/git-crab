# F01. Nine viewer documents across a status edit

[graphql_viewer.py](graphql_viewer.py) uses the pinned GitLab FOSS 19.6.2
server documents and a new disposable GitCrab user. Start with the
[local inventory](graphql.md#disposable-candidate-mode) for the same
unapproved scope, verified binary and GraphQL.js 16.11.0. Keep the
inventory and scope receipts separately. Use Linux, PostgreSQL 17, a
clean checkout and private paths outside the repository.

```bash
umask 077
unset FORGE_REPOS DATABASE_URL BASE_URL
b=tests/compat/benchmark
common=(
  --scope "$SCOPE" --scope-receipt "$SCOPE_SHA256"
  --inventory "$T03" --inventory-receipt "$T03_SHA256"
  --graphql-module "$GRAPHQL_MODULE" --ce-source "$CE_CHECKOUT"
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
)
python3 -B "$b/graphql_viewer.py" capture "${common[@]}" \
  --binary "$FORGE_BIN" --out "$OUT/viewer.json"
```

Record the printed receipt in `VIEWER_SHA256`. Exit 0 indicates a local
match, 1 retains observed differences and 2 blocks an incomplete exercise
or a replay with incorrect inputs. The same exits apply to writing and
verifying the proposal. Preserve a difference even when the replay agrees.

```bash
prior=(
  --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256"
  --reviews "$REVIEWS" --e8 "$E8_EXPORT"
  --capture "$OUT/viewer.json" --receipt "$VIEWER_SHA256"
  --out "$OUT/draft"
)
python3 -B "$b/graphql_viewer.py" write "${common[@]}" "${prior[@]}"
python3 -B "$b/graphql_viewer.py" verify "${common[@]}" "${prior[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_viewer
```

The owner and an anonymous client each send nine operations before
the edit and again after a process restart. Only the owner updates
`/api/v4/user/status`. Both clients also read `UserStatus` immediately
after the edit. The 38 requests exclude setup, schema checks, REST reads
and the inventory's earlier `currentUser` calls. Each request carries
the projected CE document, its operation name and an empty variable map.
The receiver retains digests and classified errors with masked paths.
An HTTP 200 with errors or unexpected data remains a difference.

* Compare the owner and personal namespace with independent REST reads.
  Anonymous requests must see a present `currentUser` key with a null value.
* A fresh user has no saved replies, group callouts, recently viewed issues,
  assigned merge requests or review requests. Check both counts and node
  lists on the two homepage connections.
* The CE defaults come from `db/structure.sql`, `app/models/user_preference.rb:99`,
  `app/graphql/types/merge_requests/dashboard_list_type_enum.rb:9` and
  `app/presenters/user_presenter.rb:14-20`. The Gitpod paths require
  instance enablement. A busy status uses the uppercase GraphQL enum from
  `app/graphql/types/availability_enum.rb:9-10` with no expiry.

The two offline commands regenerate the inventory and prior draft.
They propose 18 role cases and 234 steps across six legs. They leave the
existing `Query.currentUser` binding unchanged. Only the owner's status
case includes a write. The anonymous read observes the shared fixture.
This diagnostic runs no CE server, browser, migration or transfer and
awards no behavioral passes.

## Query a private project across a change of default branch

Add `--project` to each `graphql_viewer.py` invocation above. Use fresh
output paths and the receipt from the project capture. Keep the capture,
inventory and review under the same driver revision. Replay rejects
different driver bytes, including a change to [the project fixture](graphql_project.py).
Run `python3 -B scripts/compat.py run compat.benchmark.test_graphql_project`
for the offline controls.

Send 16 server queries from the CE inventory with their original
`fullPath`, `projectPath` or `projectFullPath` variable. Test the owner,
an independent outsider and an anonymous reader on every query. Also
test the Reporter or Developer where the E8 assignment calls for one.
All accounts are synthetic. Check membership and identity through REST.

Read each selection on the original repository, immediately after the
owner creates `next` and changes both the default branch and description,
and after restarting the server. Then have the owner query a missing
project. Each phase checks the REST project, grants and repository
independently. Git must advertise the right symbolic HEAD even though the
branches point to the same commit. A present null project differs from
missing data, top-level null or a GraphQL error, including on HTTP 200.

The expected permission projections follow `examples/e8/probe/graphql.rs`
and the pinned `app/graphql/types/permission_types/project.rb`.
Use the CE project defaults in `db/structure.sql` with
`app/graphql/types/ci/ci_cd_setting_type.rb`. Expect no pipelines, forks
or job token use in this fresh fixture. With no catalog resource,
`app/graphql/types/project_type.rb` returns false for `isCatalogResource`
and null for `isPublished`.

The schedule has 172 GraphQL requests, including the 16 missing-project
controls. The two REST writes are counted once in the owner's
`getProjectRootRef` case. Setup, introspection, Git and REST checks add
no extra votes. The proposed 52 role cases have 1,044 steps across the
six required legs. The proposal covers only the 16 operation IDs.
The W02 `Query.project` root remains separate. No paired leg is run.
