# Compare GitCrab and GitLab CE in Chromium

Run from the GitCrab root. Use the [CE 19.6.2 reference](../../docs/ce-web.md), a [GitCrab test instance](../../README.md), Git, Python with Playwright, Pillow and NumPy, and one Chromium build with the same fonts. Set `CHROMIUM` to its executable or use Playwright's Chromium.

For the Gitaly lab or REST schema validation, [initialize the CE helpers](../compat/README.md#set-up-the-ce-helpers) first. Screenshot comparisons run independently.

## Run the isolated comparison on main

In Actions, select [Isolated CE desktop and mobile comparison](../../.github/workflows/paired-ce-visual.yml) and run it manually on `main`. It accepts no inputs. The workflow builds the checked-out revision, verifies the pinned FOSS CE 19.6.2 image and creates a fresh private project as an ordinary user. It disables external avatars and CE browser telemetry, captures CE, verifies removal of the CE lab, then seeds the same account name and Git history on standalone GitCrab with temporary PostgreSQL. Both use the same Chromium build and restrict browser traffic to the current server.

The report requires **26 paired views and eight paired journeys**. At 1440 × 900 and 390 × 844 it compares sign-in, project overview, directory, source file, README, commits, branches, tags, issues, merge requests, both detail views and profile. It also checks browsing source, opening an issue and a merge request, reopening their links, and navigating the notification menu, repository and sign-out controls. Both clicks and copied links must reach the fixture’s `main/src/main.rs`, issue or merge request by its own IID. An identical wrong destination on both servers fails the journey. The Repository link must open the fixture’s `main` branch at the same relative URL on both sides. After sign-out, the browser must show the sign-in form and `GET /api/v4/user` must return 401.

Inspect the `project` row for each viewport. The log shows render and destination checks, all changed pixels, and the count and percentage where any RGB channel differs by more than 16. Even a single changed pixel fails the exact comparison. Branding, relative dates and avatars are included. A mismatch needs review and is not by itself proof of a regression. Missing, blocked, duplicate or unverified results also fail. This sample covers one project owner and the listed routes. Other roles, projects and pages still require separate verification.

Read `ce_check` and `forge_check` to identify which side missed the expected content, returned an HTTP error or opened the wrong destination. A `deep-link-mismatch` means reopening the copied link changed the destination. For the Repository menu, `tree` and `tree-explicit-heads` distinguish a plain branch URL from one with `ref_type=heads`. Each form can reach the correct branch, but a difference between the two sides still fails the comparison.

The work item list can open the issue in a drawer. The isolated run checks that the drawer identifies the fixture project and issue. It reads the instance ID independently from the authenticated project API and reconstructs the expected link. If both drawers open correctly, `same_issue_id` records whether their instance IDs agree. Different IDs still fail the exact URL comparison. The report omits both IDs and URLs.

Screenshots, diffs, page text, server logs and credentials stay private to the disposable runner. No artifacts are uploaded. Run `python3 -B qa/test-ce-visual.py` from the checkout for the offline evidence checks. For a private pixel-level investigation with dedicated test instances, use the commands below.

## Prepare a private local comparison

Use matching disposable accounts with the same username and display name. Set `OUT` to a new private directory outside the checkout and `FORGE_REVISION` to the full commit ID running on GitCrab. Store the account details in `$OUT/ce.json` and `$OUT/forge.json`. Each file needs `base`, `username`, `password` and `token` with API and Git write permissions. Keep the configuration, accessibility snapshots and screenshots private.

## Seed a project and compare screenshots

Create the same private `interface-parity` project, commits, issue, merge request and wiki page on both servers. Capture each page at 1440 × 900 and 390 × 844.

```sh
python3 tests/visual/fixture.py --ce "$OUT/ce.json" --forge "$OUT/forge.json" --output "$OUT/fixture.json"
python3 tests/visual/capture.py --side ce --config "$OUT/ce.json" --fixture "$OUT/fixture.json" \
  --revision 19.6.2 --output "$OUT/ce"
python3 tests/visual/capture.py --side forge --config "$OUT/forge.json" --fixture "$OUT/fixture.json" \
  --revision "$FORGE_REVISION" --output "$OUT/forge"
python3 tests/visual/compare.py --reference "$OUT/ce" --candidate "$OUT/forge" --output "$OUT/diff"
```

Inspect `diff/comparison.json` for content checks and the fraction of differing pixels. Add `--require-exact` to fail on any difference. To measure background variation, repeat the CE capture in a fresh directory and use that as the candidate with `--repeat-reference`.

Use `--controls-only` on the capture command to inspect accessible roles and labels. Test navigation using the same fixture. For empty dashboards, use `fixture.py --empty-dashboard` with a separate pair of accounts that own no projects, then run the core capture without journeys.

```sh
python3 tests/visual/journeys.py --side ce --config "$OUT/ce.json" --fixture "$OUT/fixture.json" \
  --output "$OUT/ce/journeys.json" --require-pass
python3 tests/visual/journeys.py --side forge --config "$OUT/forge.json" --fixture "$OUT/fixture.json" \
  --output "$OUT/forge/journeys.json" --require-pass
```

## Browser latency

Set `VERIFIED_DEPLOYMENT_CONDITIONS` to describe hardware, storage, build configuration and load. Compare the time from document request to a rendered frame with the expected content. Review p50 and p95 for cold and warm HTTP caches and check for failed samples. Use a new output file on each run.

```sh
python3 tests/visual/performance.py --ce "$OUT/ce.json" --forge "$OUT/forge.json" \
  --ce-revision 19.6.2 --forge-revision "$FORGE_REVISION" --fixture "$OUT/fixture.json" \
  --environment "$VERIFIED_DEPLOYMENT_CONDITIONS" --output "$OUT/browser-latency.json"
```

## Run GitCrab in isolation

After [building the server](../../CONTRIBUTING.md), run the standalone suite against a temporary PostgreSQL instance using the same fixture. Check sign-in, project files, history, branches, tags, issues, merge requests and profile settings.

```sh
FORGE_GRAVATAR_ENABLED=false python3 tests/visual/candidate.py --binary target/debug/forge-server \
  --revision "$FORGE_REVISION" --fixture "$OUT/fixture.json" --output "$OUT/standalone" \
  --suite standalone --local-origin-only --with-journeys
```

With `--local-origin-only`, Chromium bypasses the HTTP cache, disables service workers and blocks off-origin HTTP and WebSocket requests, including redirects. A blocked request fails the run. Set `FORGE_GRAVATAR_ENABLED=false` to disable external avatars.

The default binary includes the [CE browser assets](../../docs/ce-assets.md). For an optional external package, set `FORGE_STOCK_ASSETS_DIR` to its verified directory. Choose a suite in `candidate.py` according to the pages under test.

| Asset package | Test options | Checks |
| --- | --- | --- |
| `--repository` | `--suite stock-repository` | Original entry points and content for the tree, nested directory, code file and README |
| `--repository --project` | `--suite stock-repository --stock-shell --with-journeys` | Navigation, breadcrumbs, asset requests, GraphQL responses and sign-out |
| `--repository --project` with the `account` variant | `--suite account-settings --stock-shell --controls-only --local-origin-only` | Profile, email, notifications, SSH, personal tokens and active sessions |

## CE page contracts

Run `npm --prefix tools/frontend run upstream` and set `CE_CHECKOUT="$PWD/tools/frontend/upstream"` to use the [pinned CE source](../../tools/frontend/README.md#open-the-gitlab-ce-sources). Capture request methods, paths, statuses, GraphQL operation names and asset headers. Use `--locale ru-RU` on both runs to compare Russian pages.

```sh
python3 tests/visual/capture.py --side ce --config "$OUT/ce.json" --fixture "$OUT/fixture.json" \
  --revision 1d622aeef067af01274e9569ac3760c8c15c7e1d --output "$OUT/contracts-ce" \
  --suite frontend-contracts --controls-only
FORGE_GRAVATAR_ENABLED=false \
  python3 tests/visual/candidate.py --binary target/debug/forge-server --fixture "$OUT/fixture.json" \
  --revision "$FORGE_REVISION" --output "$OUT/contracts-forge" --suite frontend-contracts \
  --pages project --stock-project --controls-only --local-origin-only
python3 tests/visual/source_inventory.py --checkout "$CE_CHECKOUT" \
  --revision 1d622aeef067af01274e9569ac3760c8c15c7e1d \
  --capture "$OUT/contracts-ce/controls.json" --forge-capture "$OUT/contracts-forge/controls.json" \
  --output "$OUT/frontend-inventory.json"
```

Use `$OUT/contracts-ce/controls.json` as `CE_CAPTURE` for the [REST and GraphQL catalogs](../compat/README.md). With `--stock-project`, the run fails if the original project JavaScript or a requested asset is unavailable.

### Verify the route inventory

Run the same local checks as Quality from the repository root. They check unique family and state keys, handler symbols, scenario paths and renderer categories without Rails. A root Python scenario may have moved to `tests/server` with the same basename and a `.rs` suffix. Mark missing pages explicitly with kind `missing` and handler `-`.

```sh
node --test tests/visual/web_inventory.test.cjs
node tests/visual/web_inventory.cjs
```

Set `CE_CONTAINER` to the disposable CE container. Compare Rails GET routes, templates and browser entry points with the [route matrix](../fixtures/ce-19.6.2/ce-web-routes.tsv) and GitCrab handlers. In the matrix, `P` denotes a project path, `G` a group path and `=` repeats the controller/action for a template or entry. Review the unclassified actions and entries in `inventory.json`.

```sh
docker exec "$CE_CONTAINER" gitlab-rails runner '
  Rails.application.routes.routes.each do |route|
    next unless route.verb.to_s.match?(/GET/)
    next if route.defaults[:controller].blank? || route.defaults[:action].blank?
    puts [route.path.spec.to_s,route.defaults[:controller],route.defaults[:action],route.name].join("\t")
  end
' > "$OUT/routes.tsv"
node tests/visual/check_web_inventory.cjs "$CE_CHECKOUT" "$OUT/routes.tsv" > "$OUT/inventory.json"
```

## User page and Releases

Use dedicated `webparity` accounts with that display name, no bio and the same avatar. Disable external avatars on both servers. Use the private project and fixture above, with no releases. Install the Node test dependencies outside the checkout and point `CHROMIUM` to the same binary for both sides.

```sh
export CHROMIUM=/usr/bin/chromium
npm install --prefix "$OUT/tools" --ignore-scripts --no-audit --no-fund playwright@1.62.1 pngjs@7.0.0
export NODE_PATH="$OUT/tools/node_modules"
capture_routes() {
  for state in empty populated profile
  do
    for locale in en-US ru-RU
    do
      node tests/visual/web_routes.cjs --config "$OUT/$1.json" --side "$1" --revision "$2" \
        --fixture "$OUT/fixture.json" --state "$state" --locale "$locale" \
        --output "$OUT/$1-$state-$locale" || return 1
    done
  done
}
capture_routes ce 1d622aeef067af01274e9569ac3760c8c15c7e1d
```

The CE run changes the owner's language preference. Run both empty states before the populated states, which create or verify the `interface-v1` release at the fixture commit. The profile check uses that project after release creation. Use a fresh fixture to repeat the empty checks.

Stop the disposable CE server and verify that its origin is unreachable before running the GitCrab half with the [full native browser package](../../docs/ce-assets.md).

```sh
capture_routes forge "$FORGE_REVISION"
for state in empty populated profile
do
  for locale in en-US ru-RU
  do
    python3 tests/visual/compare.py --reference "$OUT/ce-$state-$locale" \
      --candidate "$OUT/forge-$state-$locale" --output "$OUT/diff-$state-$locale"
  done
done
```

Read each `capture.json` for the destination, CE page ID, controls and behavior. Check private access denial in Chromium and the API, profile and release links, reload and history. Review pixel differences even when the behavior matches. The script exits nonzero on unexpected failures. Add `--strict` to fail on [known gaps](web_gaps.json) as well.

As a negative control, substitute a fallback profile view for the Edit profile document. Expect a failure with `unexpected page or fallback` even though the fallback returns HTTP 200.

```sh
node tests/visual/web_routes.cjs --side forge --revision "$FORGE_REVISION" \
  --config "$OUT/forge.json" --fixture "$OUT/fixture.json" --state empty --locale en-US \
  --inject --output "$OUT/fallback"
```
