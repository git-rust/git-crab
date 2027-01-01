# Developing the GitCrab frontend

Run the commands below from the GitCrab repository root. Start the server with the [quick start](../../README.md). A normal server build needs neither Node.js nor a GitLab installation.

## Open the GitLab CE sources

With Git and Node.js 22.12 or later installed, run

```sh
npm --prefix tools/frontend run upstream
```

This checks out the pinned [GitLab FOSS revision](../../docs/upstream.md) in `tools/frontend/upstream` and verifies the GraphQL fixtures and license in `tools/frontend/vendor/gitlab` against Git. The checkout includes Vue components, GraphQL operations, stylesheets and Haml views. GitCrab ignores this nested checkout. You can edit it and run the command again without overwriting your work.

## Trace a page

Start with the [route inventory](../../tests/fixtures/ce-19.6.2/ce-web-routes.tsv). Look up the URL, then follow the controller action and the GitCrab handler. For example, the release list uses the `pages.projects.releases.index` entry point.

| To inspect | Open |
| --- | --- |
| Original mount and page data | `tools/frontend/upstream/app/views/projects/releases/index.html.haml` |
| Vue entry point | `tools/frontend/upstream/app/assets/javascripts/pages/projects/releases/index/index.js` |
| Components and queries | `tools/frontend/upstream/app/assets/javascripts/releases/` |
| HTML served by GitCrab | [web/releases/index.html](../../web/releases/index.html) |
| Route, permissions and mount data | [src/v4/releases/web_assets.rs](../../src/v4/releases/web_assets.rs) |
| GraphQL response | [src/v4/graphql/releases.rs](../../src/v4/graphql/releases.rs) |
| Shared release storage | [src/v4/releases.rs](../../src/v4/releases.rs) |

Change the GitCrab template or Rust adapter for a data or navigation fix. Rebuild after changing embedded HTML. With PostgreSQL tools on your PATH, the [test dependencies](../../CONTRIBUTING.md#integration-and-browser-tests) installed and `CHROMIUM` set to the browser executable, run

```sh
cargo build --locked --bin forge-server
python3 tests/releases.py
```

Use the [browser comparison guide](../../tests/visual/README.md) to compare the same account, fixture and viewport in CE and GitCrab. Check the browser console and GraphQL responses as well as the screenshot.

## Update browser assets

GitCrab serves the original compiled CE scripts, CSS, icons, fonts and translations from [web/ce.zip](../../web/ce.zip). Edits to the source checkout do not change this distribution. To work on Vue itself, use `git -C tools/frontend/upstream sparse-checkout disable` to get the full pinned project and its build configuration. Keep any upstream changes in that checkout. Production packaging accepts the pinned CE release files only.

For a new page, find its original entry in `app/assets/javascripts/pages`. Use the Rspack manifest through `stock_ce_assets::scripts` for a standalone page or `stock_shell::scripts` for a project page. The latter skips chunks already loaded by the layout. Include any lazy-loaded chunks, illustrations and page styles in the asset manifest. Follow the [packaging instructions](../../docs/ce-assets.md) to rebuild the archive. Run `python3 scripts/package-ce.py` to verify its contents.

## Check changes

Run the following checks from the repository root. They require no npm dependencies.

```sh
npm --prefix tools/frontend run verify
node tools/frontend/verify_sources.mjs tools/frontend/upstream
cargo fmt --all -- --check
```

The first command checks the distribution against the per-file manifests and verifies that the route inventory references complete Rspack entries. The second checks the [GraphQL fixtures and license](vendor/gitlab/) against the pinned source tree. You can substitute an existing GitLab FOSS checkout.

GitCrab serves the verified CE bundles directly. The [asset loader](../../src/stock_ce_assets/) adapts the user picker, single-file editor, Pages wizard and Basic Search branch filters. When upgrading CE, inspect those changes against the new source and run the merge request, editor, Pages and search browser tests before updating their expected digests.
