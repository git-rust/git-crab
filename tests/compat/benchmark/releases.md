# W09. Tagged releases and environment metadata

This is a single-engine diagnostic for #876. It uses the T05 private project
fixture and an ephemeral PostgreSQL 17 cluster. No external URL, project,
existing credentials or database can be passed in. Run offline tests with
`python3 scripts/compat.py run compat.benchmark.test_releases`.

```sh
python3 -B tests/compat/benchmark/releases_local.py \
  --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
  --source-sha "$VERSION_SHA" --ce-source "$CE_CHECKOUT" \
  --out "$PRIVATE_DIR/new-releases.json"
```

Use a clean checkout, a separately verified build, the T05 client tools on
PATH and locally available FOSS CE 19.6.2 objects at
`1d622aeef067af01274e9569ac3760c8c15c7e1d`. Use a fresh file outside both
trees. The driver verifies the binary digest. Its source revision is caller
declared. The report identifies the driver revision and any dirty state.

## Scope

The 95 ordered HTTP observations have 18 REST route mappings and 37 contract
variants. Each variant cites a pinned RSpec selector and file digest. These
are adaptations of examples using the project's non-admin owner for positive
writes and reads, and a Reporter for denied mutations. The latest link list
and detail cases adapt the suffix example to the paths from #157.

1. Push two branches and two lightweight Git tags atomically. Create the
   newer release first and the earlier release second. Check duplicate and
   denied writes by reading state afterward. Inspect the release list,
   individual details, helper paths, opt-in HTML for plain notes, archive
   formats and generated URLs, asset links and redirect destinations.
   Create and edit development environment metadata without any target.
2. Restart the application against its original database and repository.
   Recheck the old identities, update release metadata and the linked file,
   check the old path is gone and stop the environment.
3. Restart to verify the changed state. Delete and replace the link, then
   delete the release and verify the latest release falls back. Remove
   the final release, repeat the stop request and delete the environment.
4. Restart and recheck absence. At every stage, use Git HTTP as the Reporter
   to compare all advertised branch and tag references with the synthetic
   local commits. Each restart requires a new process and the same ports.

The environment uses the development tier from
`spec/requests/api/environments_spec.rb#L171` to avoid the feature-dependent
staging default. See `app/models/environment.rb#L606` and
`config/feature_flags/beta/new_default_for_auto_stop.yml`. No pipeline,
deployment or stop job is created. Link destinations are inert loopback
URLs. The client never follows redirects. Only diagnostics from a fixed
field vocabulary are saved. HTTP statuses are checked on all operations.
The positive JSON checks cover the selected projections and the negative
cases check status and subsequent state where applicable.

Exit 0 means local checks matched. Exit 1 indicates a difference and exit
2 a blocked run. Per-step records retain blocked dependencies. The ledger
profile and route mappings are proposals for paired runs. Direct swaps,
converted directions, rollback, paired CE behavior, performance, archive
and linked bytes, evidence, milestone associations, feeds, deployments,
Pages, Kubernetes and Terraform remain unverified here. The diagnostic
awards zero behavioral passes.
