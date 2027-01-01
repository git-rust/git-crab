# Compare GitCrab with GitLab CE

Run commands from the GitCrab root. Use a clean checkout of [GitLab FOSS CE 19.6.2](../../docs/upstream.md) and disposable accounts on separate servers. These tests write projects and change permissions. Keep credentials and results outside the checkout. The scripts use `forge` for the GitCrab side of a comparison.

For clean instances, bidirectional PostgreSQL and Git storage exchange, and a per-case report, see the [direct database benchmark](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tests/compat/db_swap/README.md) in the [GitLab CE Compatibility and Performance Benchmark](https://github.com/git-rust/git-crab-compat/tree/main/benchmark).

## Manual isolated profiles

Run the [isolated CE compatibility workflow](../../.github/workflows/paired-ce.yml)
manually on `main`. It accepts no address or credentials. Each matrix job starts
a separate pinned CE 19.6.2 instance on an internal network through the
[rollback lab](../../qa/ce_lab.py). The runner reaches it over a private
loopback relay. The job creates its own accounts and projects, disables
outgoing mail and removes its own Compose resources at the end. Use the job
summary lines to check the candidate revision, binary digest, actual case
counts and the last confirmed stage. Raw logs and responses stay private.

Each job builds `forge-server` under the current checkout's `target/debug`.
Python receives that absolute path. Rust checks the same path against
Cargo's compiled location before creating a project. No prebuilt sibling
checkout, CE account or external browser asset directory is required.

The Rust profiles report project cleanup in `project_deletes`. Each project
requires one HTTP 202 after its checks. The CE client waits up to 30 seconds
for this request and never retries it. A timeout leaves the deletion outcome
unknown and fails the stage. Confirm the separate lab teardown even when
all project deletions were accepted.

- `readme` runs the API contract and then the Chromium contract on both
  systems. There are five API checkpoints per side and an additional
  GitCrab activity check. Each browser has seven checkpoints including
  signed-out and reporter navigation, private content and revocation.
- `rebase` requires six checkpoints per side. A clean replay and an
  add/add conflict use `skip_ci=true` without a CI configuration. A third
  project includes a CI job and uses `skip_ci=false`. The test expects one
  topic pipeline before the rebase and one additional pipeline for the
  new SHA after polling. Every case first denies an outsider and checks
  both tips and the merge request versions. No runner is required.
- `diff` waits up to 45 seconds for the expected REST merge request and
  all three commit IDs in `diff_refs`. It checks the peer's denial, the changed file and the
  unchanged README independently of the captured browser documents.
- `graphql` fetches the pinned public FOSS source and GraphQL.js 16.11.0
  before starting CE. It checks out only GraphQL files and removes the
  source remote. Both sides must run 66 browser queries twice and the
  sidebar mutation four times. The comparison reports matches, differences
  and the two known CE missing-field responses separately. Missing files,
  fallback queries, wrong identities, skipped roles or extra responses fail
  the job. Each side lists rejected queries by index, operation, role and
  fixed failure category even if the other side cannot finish. The `captures`
  list records which private files were written. A completed write still
  requires independent validation. Each endpoint also answers one named
  introspection request per attempt.
  The CE browser test runs twice on the same instance, each time with a
  fresh private project. Both attempts must confirm the exact diff, reject
  the unchanged path, finish the operations and receive HTTP 202 for cleanup.
  Compare the `first` and `repeat` values of `ready_ms` to check readiness
  on initial use and after the first project. This does not measure a cold
  process start. Only the first CE capture enters the paired comparison.
  The job checks all pinned CE root names, reports field signature totals
  by root type and validates the 67 documents against both live schemas.
  The private schema report lists the other 924 pinned operation names in
  `unselected_operations`. This comparison does not execute those operations
  or classify their compatibility.
  Unexpected validation errors fail the job. Other missing schema fields
  remain visible in the counts. Streaming subscriptions require separate tests.
- `ce.paired_lfs` checks the installed Git LFS client, then calls the
  [matrix runner](../../scripts/compat.py) once with a fresh seed. CE and
  GitCrab must each produce one pass and a matching report for the private
  project's HTTP transfers, permissions, locks and digest rejection. The
  lab supplies two temporary owner-only credential files outside the
  checkout. The candidate receives neither file path. The files are
  removed on success, failure and timeout. This profile covers HTTP LFS.
  The SSH scenario has separate prerequisites.
- `ce.route_observations` runs the [synthetic REST client](#rest-dispatch-and-paired-evidence)
  through the matrix and passes its paired output to the route inventory.
  It checks the clean candidate revision, binary digest, installed CE
  revision and SHA-256 of the checked-in CE registry. Five client checks
  cover four of the 1,544 registered routes. The unknown slug is a denial
  control on the project integration. The job reports exact signature
  counts separately from verified, divergent, unsupported and untested
  behavior. It claims a disposable project job through the local API and
  supplies an in-memory archive. No job script runs. Integration settings
  use dummy values after the last commit. There is no external Runner or
  Asana account. The full catalog stays in the temporary lab.

Run `python3 -B qa/test-ce-profiles.py` and
`python3 -B qa/test-rollback-evidence.py` to check the guards offline.
These checks do not start a lab or provide CE evidence.

## Compatibility test matrix

The [scenario inventory](../scenarios.tsv) covers Python entry points and imported helpers under `tests/`. Names are stable selectors. The list prints name, tier, coverage area, expected count, prerequisites, data lifecycle, caller and command. The inventory check compares with `git ls-files` and also reports untracked, non-ignored Python files. Add a row for each new helper or entry point. Keep new product behavior tests in Rust or upstream QA.

```sh
python3 -B scripts/compat.py check
python3 -B scripts/compat.py list --tier pr
python3 -B scripts/compat.py run visual.test_controls
python3 -B scripts/compat.py run compat.project_summary --timeout 90
python3 -B scripts/compat.py run --tier pr
```

| Tier | Scope | How to run |
| --- | --- | --- |
| `pr` | Repository files, confidential issue visibility, project lifecycle, project summary, the local half of paired Git LFS and offline tests for REST routes, QA and UI helpers | Quality runs these after the existing smoke step with the default server binary and Git LFS installed |
| `existing` | Existing Git, PostgreSQL, SSH, API, permission and recovery smoke and local route observations | Quality keeps its original invocation. Select `smoke` or `compat.route_observations` locally |
| `packaged` | Chromium plus python-gitlab smoke and the [README DOM checks](#project-summary-and-readme) | Use the embedded assets or set `FORGE_STOCK_ASSETS_DIR` to an external package. Run `python3 -B scripts/compat.py run --tier packaged --timeout 600` |
| `isolated` | Disposable CE writes, paired Git LFS and the official Runner | Select a name with `--allow-external` on an isolated machine. No CI credentials are required by the PR tier |
| `manual` | Other scripts, including archive inputs, large workloads and visual comparisons | Use the listed command and substitute its input paths after reviewing the script. Existing standalone invocations stay unchanged |
| `helper` | Imported code with zero independent scenarios | The `via` column marks smoke dependencies including the packaged-only session helper |

All tiers require Python. `local` means a [built server, Git and PostgreSQL tools](../../CONTRIBUTING.md#integration-and-browser-tests), including the server binaries on `PATH`. `ssh` adds OpenSSH, `browser` adds Playwright and the `CHROMIUM` executable, and `runner` requires the official `GITLAB_RUNNER` executable. `ce-source` and `ce-tools` use the pinned checkout and helpers below. `baseline` is an older server for upgrade checks. Package and command names in other rows identify additional requirements such as Pillow (`PIL`), PyYAML (`yaml`), Docker and git-lfs. Manual rows list inputs for a single invocation. Check their help for optional modes and credentials.

Run a named isolated case only with a disposable environment. For `ce` set `CE_URL` to a loopback HTTP origin with an explicit port for the pinned CE server. Supply the owner's `QA_USERNAME` and `QA_TOKEN`. The `reader` and `peer` cases require `QA_READER_TOKEN` and the separate browser credentials below, respectively. The `ce-lfs` case uses `CE_URL` and two credential files outside the checkout, `CE_LFS_OWNER` and `CE_LFS_PEER`, each with `username` and `token`. It runs CE first and then GitCrab with the same random seed, requiring one pass from each side and comparing checks and HTTP statuses in both reports. Run the official Runner case only in a dedicated shell-executor sandbox.

```sh
python3 -B scripts/compat.py run ce.paired_lfs --allow-external --timeout 300
python3 -B scripts/compat.py run compat.runner_execution --allow-external --timeout 600
```

Each wired invocation gets a private temporary working directory and home. `temp` fixtures use local disposable services, `fixture` cases use synthetic data, `files` cases read or write specified paths and `caller` helpers share their caller's lifecycle. Discard external CE projects and Runner environments after use. External scripts can leave projects, jobs or scheduled deletions. Never point them at production.

For a persistent redacted report pass `--output` with a new directory outside the checkout. The summary retains the case name, counts, status, missing dependency names and exit code. Most checks count explicit PASS records or successful unittest cases. For the two route clients, `executed` counts completed PASS and FAIL probes, `matched` counts passes, and `last_step` identifies the last stage reached. A successful run requires all five distinct probes in order and zero failures. Manual entries count standalone invocations or unit cases. A missing dependency exits 2, a timeout exits 124, a missing success count exits 1 and a failing child preserves its exit status. Quality fails on any nonzero result. To debug a failing scenario, run the listed command privately without sharing raw fixtures, logs or credentials.

## Set up the CE helpers

GitCrab builds and runs without Ruby. REST schema checks, Rails exports, the named QA launcher, Gitaly labs and exchange rehearsals use [git-crab-compat](https://github.com/git-rust/git-crab-compat). Fetch the pinned revision before running them and repeat after switching GitCrab revisions.

```sh
git submodule update --init tools/ce
```

Follow the [build and PostgreSQL instructions](../../CONTRIBUTING.md) first. Point `CE_CHECKOUT` at the reference source. Use an absolute output directory so the QA commands can change working directories.

```sh
export CE_CHECKOUT="$(cd ../gitlab-foss && pwd)"
test "$(git -C "$CE_CHECKOUT" rev-parse HEAD)" = 1d622aeef067af01274e9569ac3760c8c15c7e1d
OUT=$(mktemp -d)
export FORGE_BIN="$PWD/target/release/forge-server"
cargo build --locked --release --bin forge-server
```

## REST responses

Install Python, Ruby and the `json_schemer` 2.4.0 gem. Validate responses against the upstream JSON schemas using a temporary local database first. For the CE run, set `CE_URL`, `QA_USERNAME` and `QA_TOKEN` for a test user with API and Git write access. Review each `report.json` for differences.

```sh
python3 tests/compat/run.py . "$CE_CHECKOUT" --output "$OUT/forge-schemas"
python3 tests/compat/run.py . "$CE_CHECKOUT" --base "$CE_URL" --label ce --output "$OUT/ce-schemas"
```

## Project summary and README

Run the API contract with the local PostgreSQL tools on `PATH`. It checks the empty project, stars, topics, README URL, Markdown precedence, plain text fallback, file contents and local activity timestamp. The Rust `project_summary_links_load_safe_markdown_and_plain_readme_viewers` regression in Quality follows the URL into the blob viewer and checks escaping.

```sh
python3 -B tests/compat/project_summary.py
python3 -B tests/compat/project_summary.py --base "$CE_URL"
```

The [packaged browser tier](../../CONTRIBUTING.md#integration-and-browser-tests) needs Playwright and Chromium. Run it against the default embedded archive and repeat with `FORGE_STOCK_ASSETS_DIR` for an external repository asset package. For CE, supply the disposable project owner's `QA_USERNAME` and `QA_TOKEN` and a second ordinary account's `QA_PEER_USERNAME`, `QA_PEER_PASSWORD` and `QA_PEER_TOKEN` in the environment. The script creates a public project, adds the second account as Reporter, changes visibility to private, revokes the grant and schedules project deletion.

```sh
python3 -B tests/compat/project_summary.py --browser
python3 -B tests/compat/project_summary.py --browser --base "$CE_URL"
```

The blob page loads its viewer after navigation. Compare the signed-out and Reporter results for the empty page, heading, body, file selection, navigation and script safety inside the viewer. Check private denial after removal separately. A pass of the API contract leaves the browser comparison open.

## REST routes

Set `CE_CONTAINER` to the running CE container and `CE_CAPTURE` to the [Chromium capture](../visual/README.md#ce-page-contracts) at `contracts-ce/controls.json`. Export the Grape route registrations and match them to GitCrab handlers, upstream docs, request specs and browser traffic. Compare the raw and normalized registry checksums between runs.

```sh
mkdir -p "$OUT"
docker exec -e FORGE_ROUTE_METADATA=1 -i "$CE_CONTAINER" gitlab-rails runner - \
  < tools/ce/api/ce_routes.rb > "$OUT/ce-rest-routes.json"
python3 tests/compat/route_inventory.py "$OUT/ce-rest-routes.json" --forge . \
  --ce-checkout "$CE_CHECKOUT" --ce-browser-capture "$CE_CAPTURE" \
  --catalog "$OUT/ce-rest-catalog.json"
```

### REST dispatch and paired evidence

A `candidate` records a possible non-literal match for integration slugs, artifact refs or implicit HEAD. Inspect the named handler and guard. A catalog entry can still be rejected for a particular scope. Exact matches and dynamic candidates earn no behavioral credit by themselves.

Run the synthetic REST client with the local prerequisites above. The first command checks GitCrab alone. The second runs the same client against a clean GitCrab build and disposable CE 19.6.2. Set `FORGE_BIN` to the executable built from the current clean checkout. Set `CE_URL`, `QA_USERNAME` and `QA_TOKEN` as described for isolated cases. The owner needs to create private projects, groups and project runners. Enable CI and local job artifacts on CE. Use fresh output directories outside the checkout.

```sh
python3 -B scripts/compat.py run compat.route_observations --output "$OUT/local"
python3 -B scripts/compat.py run ce.route_observations --allow-external --output "$OUT/paired"
python3 -B tests/compat/route_inventory.py \
  tests/fixtures/ce-19.6.2/ce-19.6.2-registered-routes.json --forge . \
  --paired "$OUT/paired/ce.route_observations.json" --catalog "$OUT/paired/rest.json"
```

The client claims one synthetic job via the Runner API, uploads a ZIP and checks a raw entry on a branch containing a slash. It checks ten file HEAD headers, including encoding and executable mode, and requires all ten to be absent on denial. It derives the Git blob ID from the committed fixture bytes and verifies both GET responses against that ID, content and file mode. After the last push it configures project and group Asana integrations with random dummy keys, then checks anonymous access and reads the saved settings. The unknown slug is a negative control on the project PUT, so the five probes describe four registered routes. No external Asana account or Runner executable is needed. The client requests fixture cleanup on exit. Discard the isolated CE environment after the run.

For the nonempty text entry, the [by-ref route](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/ci/job_artifacts.rb#L162) requests [content detection](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/helpers.rb#L1277-1291). [Workhorse](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/workhorse/internal/headers/content_headers.go#L70-80) serves this attachment as `application/octet-stream`. The job-ID route uses the filename extension. The hosted profile reports the by-ref media as one of `binary`, `plain_text`, `absent` or `other` for each side.

Review the paired JSON even after a comparison failure. It includes revisions, the executable SHA-256, HTTP statuses, normalized header comparisons and checks of the response and persisted data. A local-only report carries no paired credit. Each probe reports failed controls per side and the names of differing fields. A failed CE control leaves its route untested, even if the responses agree. A differing unknown slug result blocks credit for the project PUT. Independent comparisons still run and the client exits nonzero on any failed probe. If setup stops before comparison, check `last_step` for the side and operation, such as `ce.claim` or `forge.upload`.

For the four routes in `ce.route_observations`, keep the five probes and the original measurements together. The catalog checks each probe against its measurements and records the scenario, executable SHA-256 and exact observations file SHA-256 in `paired`. The hosted profile checks both digests before reporting results.

For other routes, add `--paired "$OUT/paired.json"` to the catalog command for observations from a clean checkout. Use the complete `ce_revision` and `forge_revision` commits and one entry per normalized method and template in `cases`. Each entry contains `method`, `template`, `ce` and `forge`. Both sides record numeric success-path `status`, normalized `response`, a nonempty map of relevant string `headers`, numeric `denied` status and a non-null `persisted` observation. Only HEAD and 204 responses can omit the body with `response: null`. Exclude credentials and raw fixture data. Keep the redacted observations beside the generated catalog for its evidence links.

A successful reference and a denied control are required. The four outcomes are untested, verified for the supplied case, divergent, or unsupported when the target returns 405 or 501. A 404 alone cannot establish that the route is absent. Applicability, including internal and conditional clients, is independent of these outcomes.

### Public follow-ups

Catalog format 3 preserves the method, template, subsystem and evidence fields from format 2. Use `tracking.key` for ownership. Both `tracking.issue` and `tests[].issue` are now nullable. A null value means no scoped public issue is assigned. Each test has its own `key`. Old bare numbers referred to a different tracker. Regenerate reports before following links.

Run `python3 tests/compat/public_tracking.py` to map web states and known gaps to public issues. With `tools/ce` initialized, the script also checks its revision against the GitCrab pin and compares the labels with the [exchange inventory](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/coverage.json). Use `--benchmark` to require this check. Without the submodule, the default command uses the local tracking map.

Web work belongs to [#20](https://github.com/git-rust/git-crab/issues/20). Native QA and schema integration belong to [#43](https://github.com/git-rust/git-crab/issues/43). The exchange report keeps its list of strings. The separate tracking report maps each label to a key and an optional public issue. Its web keys are the original family and state joined by a slash.

```sh
python3 tests/compat/test_tracking.py
python3 tests/compat/test_route_inventory.py
python3 tests/compat/public_tracking.py --benchmark --online > "$OUT/public-tracking.json"
```

The optional online check compares the public issue number and title and rejects pull requests. Verify the scope before changing a destination in `public_tracking.py`.

## Upstream GitLab QA

For isolated runs of the 368-example catalog on GitCrab and CE, see the [GitLab E2E guide](../../qa/gitlab_e2e/README.md).

Install Ruby, Bundler and the gems in the checkout’s `qa/Gemfile.lock`. Browser suites also need Chromium and a matching ChromeDriver. Run selected upstream RSpec examples through `bin/qa` and check each `report.json` for executed and skipped examples.

```sh
for suite in api browser issue-all
do
  python3 tests/compat/native.py "$CE_CHECKOUT" --suite "$suite" --output "$OUT/native-$suite"
done
```

To use a disposable CE server, add `--base "$CE_URL" --label ce --group "$QA_GROUP"` and choose a new output directory. Add `--group-visibility private` if the group is private. Set `GITLAB_USERNAME`, `GITLAB_PASSWORD` and `GITLAB_QA_ACCESS_TOKEN` for the owner of that test group.

### Run a named suite against an existing disposable server

The standalone helper `tools/ce/qa/run-gitlab-qa` uses selections from
`tools/ce/qa/qa-suites.tsv`. To repeat a suite, export the owner credentials above
and set `GITLAB_SANDBOX_NAME` to the group path. Use a fresh output directory for each run.
Set `QA_GROUP_VISIBILITY=private` for a private group.

```sh
tools/ce/qa/run-gitlab-qa "$CE_CHECKOUT" "$CE_URL" ce api "$OUT/api-ce"
```

For GitCrab, use its own test URL, group and credentials and replace `ce` with `forge`.
The launcher checks the pinned QA checkout, then records RSpec IDs, counts, statuses
and the runner exit code. The optional `--preload-user` argument changes user setup.
The catalog keeps these diagnostic runs separate from unmodified QA results.

### Catalog QA examples

Use the same Ruby and Bundler environment as GitLab QA. Capture the ordinary dry-run selection and the declarations for other environments, then collect the feature flags from the reference container.

```sh
QA_OUT="$OUT/qa"
mkdir -p "$QA_OUT"
COMPAT_DIR="$PWD/tools/ce/qa"
(
  cd "$CE_CHECKOUT/qa"
  export QA_RSPEC_DRY_RUN=true
  for suite in api browser_ui; do
    bundle exec ruby bin/qa Test::Instance::All "$CE_URL" -- \
      "qa/specs/features/$suite" --dry-run --seed 20261 --format QA::Support::JsonFormatter \
      --out "$QA_OUT/$suite.json"
    bundle exec ruby bin/qa Test::Instance::All "$CE_URL" --test-metadata-only -- \
      "qa/specs/features/$suite" --seed 20261 --require "$COMPAT_DIR/qa_metadata.rb" \
      --format GitRustQAMetadata --out "$QA_OUT/$suite.metadata.json"
  done
)
QA_FLAGS=$(jq -sr 'flatten | [.[].feature_flag | if type == "object" then .name else . end
  | if type == "array" then .[] else . end | select(type == "string")] | unique | join(",")' \
  "$QA_OUT/api.metadata.json" "$QA_OUT/browser_ui.metadata.json")
docker exec -e QA_INVENTORY_FLAGS="$QA_FLAGS" -i "$CE_CONTAINER" /opt/gitlab/bin/gitlab-rails runner - \
  < tools/ce/qa/qa_stock_settings.rb > "$QA_OUT/stock-settings.json"
python3 tests/compat/qa_catalog.py --upstream "$CE_CHECKOUT" --declarations "$QA_OUT" \
  --stock-settings "$QA_OUT/stock-settings.json" --output "$QA_OUT/qa-catalog.json"
```

Append `--native-report ce PATH` or `--native-report forge PATH` to the catalog command for each report from `tools/ce/qa/run-gitlab-qa` or `native.py`. Check the declaration count and digests against the [pinned QA data](../fixtures/ce-19.6.2/ce-qa-19.6.2.json).

The catalog credits an observed ID only when the report includes the RSpec
JSON digest, the per-example results and consistent RSpec counts and exit
status. An incomplete report can still identify examples in `observed_ids`.
Those observations earn no passes.

Keep separate catalogs for Chrome and Firefox. The UI report's `browser`
field records the requested configuration. It cannot verify the browser or
driver that ran an example. Reports without this field can be imported
together as unspecified. Mixing them with a named browser is rejected.
API-only reports do not select the UI browser.

### Collect one paired candidate round

Use the dry-run directory above and a fresh output directory for each round.
The paired command reads a disposable CE owner's `auth.json` with
`username`, `password` and `token` from the directory of
[fixture actors](paired_fixture.py). That directory must also contain
`ci.json`, `migration.json` and `runner.json` with username and token for
the developer, reporter and outsider. Set `QA_GROUP` to a test group that
owner controls. Supply the candidate's lab run ID. Use `--round B` for the
second collection with the same candidate and a fresh output directory.

```sh
python3 tests/compat/replacement_report.py --upstream "$CE_CHECKOUT" \
  --ce-base "$CE_URL" --ce-actors "$CE_ACTORS" --ce-qa-group "$QA_GROUP" \
  --declarations "$QA_OUT" --run-id "$LAB_RUN_ID" --round A --output "$OUT/round-a"
```

The driver runs [native.py](native.py) with seed 20261 on CE and a disposable
local server. Both sides select the same nine examples across six suites.
The `api` suite has two examples, `browser` one sign-in example,
`issue-create` one, `issue-edit-close` two, `repository-clone` two and
`mr-create` one. The command records the requested `candidate.browser`
and passes it to the native client on both sides. It defaults to `chrome`.
Use `QA_BROWSER=firefox` for a separate Firefox comparison. A missing
or different browser label invalidates the affected native suite. The
test account needs Git, Ruby, Bundler and the selected browser with
its matching driver. The 14 REST schema checks also require the
pinned Ruby validator. Each paired QA and REST report must match the run ID,
round, target and CE revision. The local REST report must also match the clean
GitCrab checkout and executable digest. Standalone reports omit the paired
run ID and round. The candidate report retains evidence hashes
for each suite on both targets.

`forge.server_tree_sha256` hashes the selected [Git tree entries](replacement_report.py#L26).
After the adapter move, the `tools/ce` gitlink replaces the old `interop/` entries.
Keep earlier reports with their original hash scope. Set `SERVER_SHA` to
`forge.revision` and run `git rev-parse "$SERVER_SHA:tools/ce"` in GitCrab
to recover the companion revision. The driver checks that revision and
tracked files before and after each run. `forge.binary_sha256` covers the
server executable only. Adapter runs still need separate binary digests.

Each run creates new local projects. A round label alone cannot establish
that an instance was restored or that the full two-way exchange passed.

In `report.json`, `qa_plan` retains the pinned declaration IDs, ordinary
dry-run selection, exclusions, pending reasons, services and environment
requirements. Unavailable services and unsupported environments need their
own lab before they can receive credit. The stock service descriptions
document the baseline. This command does not probe service availability.
The driver checks per-example RSpec JSON against the selected IDs, counts
and start messages. It retains IDs and outcomes and discards raw exception
objects, which can include credentials. Summary-only logs confer no credit.
Each side of `contracts.qa` and `contracts.schemas` keeps its own result.
Missing or inconsistent reports produce `setup_error`. RSpec's JSON labels
both skipped and pending examples as pending. A second formatter records
their IDs and RSpec's skip flag in the same run. The launcher checks those
IDs against the original JSON and discards the reasons. A case is covered only when
both sides pass. `contracts.remaining_qa` lists all other IDs in sorted order,
including unselected examples. Do not copy these results into another round.

The [hosted native QA profile](../../.github/workflows/native-ce.yml) runs
the round A selection. Its summary checks each suite's IDs, statuses,
expected count and exit code against the paired driver's records. The
separate QA and schema counts include zeroes for every outcome. A setup
error can result from a timeout or a missing report even if the command
exited successfully.

Run `python3 -B tests/compat/test_qa_report.py` and
`python3 -B qa/test-ce-native-qa.py` without CE or credentials. These
controls use synthetic results and cannot establish compatibility.

## GraphQL

Use `graphql` 16.11.0, TypeScript 4.1.5 and `@vue/compiler-sfc` 3.5.43 from the reference checkout. The catalog loads the Vue parser from the same `node_modules` directory as TypeScript. Set `CE_URL` and `FORGE_URL` to the disposable servers with introspection enabled. Use the same `CE_CAPTURE` as the REST catalog. Compare field types, nullability and arguments with the operations imported by each browser entry point.

```sh
mkdir -p "$OUT"
jq -Rs '{query: .}' tests/compat/graphql_introspection.graphql > "$OUT/introspection.json"
for side in ce forge; do
  if [ "$side" = ce ]; then base=$CE_URL; else base=$FORGE_URL; fi
  curl --fail --silent --show-error -H 'Content-Type: application/json' \
    --data-binary "@$OUT/introspection.json" "$base/api/graphql" > "$OUT/$side-schema.json"
done
node tests/compat/graphql_catalog.cjs --upstream "$CE_CHECKOUT" \
  --graphql-module "$CE_CHECKOUT/node_modules/graphql" \
  --typescript-module "$CE_CHECKOUT/node_modules/typescript" \
  --ce-introspection "$OUT/ce-schema.json" --forge-introspection "$OUT/forge-schema.json" \
  --ce-browser-capture "$CE_CAPTURE" --output "$OUT/graphql-catalog.json"
```

### Compare schema signatures and validate documents

Use the original CE introspection and catalog with the digests in the [pinned controls](../fixtures/ce-19.6.2/ce-graphql-19.6.2.json). Keep fresh captures separate. The root comparison reads the introspection JSON directly and checks every pinned root name. It preserves list and nullability wrappers, explicit null defaults, optional arguments and field deprecation reasons. It compares argument deprecation flags and reasons when both captures contain them. Older captures omit this metadata. The raw counts are 176 CE queries, 733 mutations and 44 subscriptions. Inspect missing and additional roots as well as signature changes.

```sh
GRAPHQL_MODULE="$CE_CHECKOUT/node_modules/graphql" node --test tests/compat/graphql_catalog.test.cjs
node tests/compat/graphql_catalog.cjs --compare-roots \
  --ce-introspection "$CONTROL/ce-schema.json" --forge-introspection "$OUT/forge-schema.json" \
  --output "$OUT/graphql-roots.json"
node tests/compat/graphql_catalog.cjs --upstream "$CE_CHECKOUT" \
  --graphql-module "$CE_CHECKOUT/node_modules/graphql" \
  --ce-introspection "$CONTROL/ce-schema.json" --forge-introspection "$OUT/forge-schema.json" \
  --validate-operations "$CONTROL/graphql-catalog.json" --output "$OUT/graphql-validation.json"
jq '.totals' "$OUT/graphql-roots.json"
jq '{catalog_documents, documents_validated, requests_executed, totals}' "$OUT/graphql-validation.json"
```

The catalog lists 991 operations. Client-only and unresolved documents receive separate statuses and do not count as validated. Validation executes zero requests. GitCrab currently exposes only the reviewer update subscription through [the cable endpoint](../../src/v4/graphql/cable.rs). The browser HTTP replay below does not exercise streaming delivery or close the remaining subscription gaps.

For fresh paired schemas, use this separate comparison. The runtime CE root names must match the pinned set. The archived controls above still require exact file digests. The output contains the full signature diff and validation status per document. Validation sends zero browser requests. Keep schema files and the full diff private.

```sh
node tests/compat/graphql_catalog.cjs --compare-live-schemas --upstream "$CE_CHECKOUT" \
  --graphql-module "$CE_CHECKOUT/node_modules/graphql" \
  --ce-introspection "$OUT/ce-schema.json" --forge-introspection "$OUT/forge-schema.json" \
  --output "$OUT/live-schemas.json"
```

### Check permissions with browser operations

For the fast local two-query check, leave `FORGE_TEST_CE_URL`, `FORGE_TEST_GRAPHQL_OPERATIONS`, `FORGE_TEST_GRAPHQL_RUN`, `FORGE_TEST_GRAPHQL_SCHEMA` and `FORGE_TEST_GRAPHQL_EVIDENCE` unset. Run `cargo test --locked --test server graphql_browser::browser_queries_on_private_project -- --ignored`.

For paired evidence, use a clean candidate checkout and a fresh output directory outside Git. Disable CE mail delivery and supply `QA_TOKEN` for the project owner and `QA_PEER_TOKEN` for a non-admin user with no initial project access. Each side creates a private project. The local side starts its own server. The CE side checks the FOSS version and revision. Both record the candidate SHA and the digest of the candidate executable.

```sh
set -eu
test -z "$(git status --porcelain)"
export FORGE_TEST_GRAPHQL_SHA=$(git rev-parse HEAD)
export FORGE_TEST_GRAPHQL_RUN=$(node -p 'require("node:crypto").randomUUID()')
export FORGE_TEST_GRAPHQL_OPERATIONS="$OUT/page-operations.json"
node tests/compat/graphql_catalog.cjs --browser-operations --paired --upstream "$CE_CHECKOUT" \
  --graphql-module "$CE_CHECKOUT/node_modules/graphql" --output "$FORGE_TEST_GRAPHQL_OPERATIONS"
unset FORGE_TEST_CE_URL
FORGE_TEST_GRAPHQL_EVIDENCE="$OUT/forge-responses.json" \
  cargo test --locked --test server -- --ignored \
    graphql_browser:: mr_work_item_relations:: work_item_widgets::widget_resources
FORGE_TEST_GRAPHQL_EVIDENCE="$OUT/ce-responses.json" FORGE_TEST_CE_URL="$CE_URL" \
  cargo test --locked --test server -- --ignored \
    graphql_browser:: mr_work_item_relations:: work_item_widgets::widget_resources
node tests/compat/graphql_catalog.cjs --compare-responses --upstream "$CE_CHECKOUT" \
  --graphql-module "$CE_CHECKOUT/node_modules/graphql" \
  --ce-responses "$OUT/ce-responses.json" --forge-responses "$OUT/forge-responses.json" \
  --output "$OUT/browser-results.json"
```

Set `FORGE_TEST_GRAPHQL_SHA` to the GitCrab server commit. The comparison accepts the legacy `E8_FORGE_SHA` when the new variable is unset.

To save introspection from the same two servers, also set `FORGE_TEST_GRAPHQL_SCHEMA` to a separate fresh file for each invocation, such as `$OUT/forge-schema.json` or `$OUT/ce-schema.json`. The manual workflow enables this capture after the replay and validates the two files before reporting success.

Each side executes the 66 captured queries as the owner and again after revoking the peer. The additional `mergeRequestSetSubscription` sidebar mutation runs three times as a Reporter and once after removal. REST reads check the persisted preference and the owner's unchanged state. The total is 136 measured requests per side, excluding setup, readiness and independent verification. Evidence contains operation names, supplied variable types, root visibility, page sizes, page flags, cursor presence and expected errors. The `getApplicationInfo` query records the `gitpodEnabled` flag as `enabled` or `disabled` for each role. For `getUserWorkItemsPreferences`, both actors must receive their own default settings. After removal, both namespace preference fields must be null with one permission error per field. The known CE missing field in `projectGenerateDescriptionPermissions` receives its own status. Any unexpected GraphQL error fails even on HTTP 200.

The comparison reconstructs the bundle from pinned source and rejects incomplete, duplicated or mismatched evidence. In the manual profile, `graphql.operation` records identify the operation, role and request index, including repeated sidebar writes. A complete run with a rejected response still reports all outcomes and exits nonzero, even for the same error on both servers. If setup or a write stops the replay, `last_started` identifies the last request attempted when available. It gives no credit for completion. Keep the two endpoint reports private. A missing bundle, missing role, failed mutation, unexpected disclosure, pagination difference or skipped test prevents a successful paired result.

## Runner registration

Set `GITLAB_RUNNER` to the official Runner executable. Check project registration, the manager and token revocation. Review schema differences in the output file.

```sh
python3 tests/compat/runner_registration.py --upstream "$CE_CHECKOUT" --output "$OUT/runner-contract.json"
```

## HTTP and Git performance

Use the same `--samples`, `--warmup` and `--clones` values on both servers. Supply `BENCH_USER` and `BENCH_TOKEN` for the CE run. Compare p50 and p95 and record both build revisions, client versions, hardware and load.

```sh
python3 tests/performance.py --label gitcrab-release > "$OUT/gitcrab-perf.json"
python3 tests/performance.py --label ce --base "$CE_URL" > "$OUT/ce-perf.json"
```
