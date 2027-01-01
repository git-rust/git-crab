# GitLab CE browser assets

The default binary and container serve GitLab FOSS CE 19.6.2 from [web/ce.zip](../web/ce.zip). Start GitCrab as described in the [quick start](../README.md). No GitLab service or asset directory is required. GitCrab supplies the data from PostgreSQL and local repositories, including access checks. The browser requests scripts, stylesheets, fonts, icons and translations from the GitCrab origin.

English is the default even when the browser requests a different language. Users can select Russian in the sign-in footer. GitCrab saves that preference in the `preferred_language` cookie.

In **Preferences**, users can select Auto, Light or Dark, choose one of six interface themes and switch between fixed and fluid layouts. Auto uses the [CE color mode script](../web/settings/application_color_mode.js) from `app/views/layouts/_application_color_mode_js.html.haml`. The [browser test](../tests/preferences_browser.py) changes the OS theme while the page is open.

The [frontend guide](../tools/frontend/README.md) traces the original CE page sources to GitCrab templates, routes and tests. The browser uses CE’s Rspack entry points. GitCrab serves the HTML and handles the REST and GraphQL requests.

The creation forms in `web/dashboard` adapt the rendered GitLab CE `projects/new` and `groups/new` templates. The CE bundles handle field validation and namespace selection. The form endpoints use the same permission checks and persistence code as the v4 API.

The project, group and dashboard work item lists, details and creation dialog use the original CE bundles. GitCrab provides the GraphQL data and uses the same visibility rules, template files and write transactions as its REST API. A project can provide Markdown templates in `.gitlab/issue_templates` on its default branch. Start and due dates can be set together, updated independently or cleared. Creating work items with CRM contacts is unsupported. Some advanced filters still need work.

Track individual pages in the [route inventory](../tests/fixtures/ce-19.6.2/ce-web-routes.tsv). Only full CE pages qualify as upstream. A custom page that embeds a CE component still needs migration. The target is the original CE layout and behavior with GitCrab branding, served by Rust without Ruby or Rails.

### Project overview and repository

In **Preferences → Default views**, clear **Show shortcut buttons above files on project overview**
to hide the project shortcuts. The commit, branch and tag counts stay visible.
Writers can create the first Wiki page from **Add Wiki**. A README links to the Wiki when
the viewer can read its home page. GitCrab shows Auto DevOps and Kubernetes as unavailable.

Press **F** on a file page to focus the file tree filter. Use the arrow keys to select a result
and press **Enter** to open it. To turn off the shortcut, clear **Enable keyboard shortcuts**
in **Preferences** and save your changes.

The branches page links to open merge requests from the same project. Under **More actions**,
**Delete merged branches** asks you to type `delete`. It keeps the default branch, protected
branches and branches used by open merge requests.

Project writers can edit the assignee, labels and milestone from the merge request sidebar.
These changes use the same permission checks as the merge request edit form.

**Code → Repository graph** displays up to 650 commits. Choose **Display up to revision**
to show history up to the commit date of a branch, tag or revision. The project overview still links to forks.
**Analyze → Contributor analytics** groups the most recent 6,000 non-merge commits on the
selected ref by author and date.

### Pipeline editor

Open **Build → Pipeline editor** or choose **Try test template** on an empty pipelines page.
For a language or framework, choose **Use template** next to its name. The
[suggestions](../web/ci_templates.json) follow the CE `Ci::PipelinesHelper` order and
use the icons from the pinned image. GitCrab includes the 32 suggestions with matching
files in its [template catalog](../src/v4/templates/gitlab_ci_ymls.json). The CE suggestion
named `Terraform` has no corresponding file in this version.
The editor uses the CE bundle and the [GitCrab CI validator](../src/v4/ci_lint.rs).
It edits the project's `.gitlab-ci.yml`. It can start from a bundled template, check YAML,
simulate a pipeline and commit to the current branch or a new branch. The editor requires
write access and enabled CI/CD. Branch protection still applies at commit time.
If the source branch has moved, reload the editor and reconcile your changes before retrying.

GitCrab does not host the CI/CD component catalog or support an external CI configuration path.

### Pages pipeline wizard

The original 19.6.2 wizard can omit installation and build steps when it reuses a mutated YAML document. In [the component adapter](../src/stock_ce_assets/page_adaptations.rs), Vue’s `markRaw` keeps YAML nodes outside its reactive proxies. Passing a fresh document clone to the stock Monaco watcher makes the preview and committed file include each step. The server verifies both SHA-256 digests and serves the adapted chunk at a separate immutable URL. The original bundle remains in `web/ce.zip`. [The browser test](../tests/pages_browser.py) submits the wizard, claims the job, uploads a site through the runner API and manages deployments.

### Wiki table of contents

The original 19.6.2 sidebar creates the table of contents mount only after its page list arrives. An article that renders first finds no mount, and its table of contents stays empty. In [the component adapter](../src/stock_ce_assets/page_adaptations.rs), the mount moves out of the list's loading condition and gets a key, so Vue keeps the same element while the list loads. [The browser test](../tests/wiki_upstream_ui.py) holds back each of the two responses in turn.

### Basic Search branch filters

The CE 19.6.2 dropdown assigns search results after a debounce without declaring them in Vue’s reactive state. [The component adapter](../src/stock_ce_assets/page_adaptations.rs) declares that state and reruns the filter if the branch list arrives after typing begins. [The browser test](../tests/search_browser.py) types into the source and target pickers and compares the applied filters with REST after a reload.

## Verify or refresh the embedded distribution

Run `python3 scripts/package-ce.py` to check every path, byte count and SHA-256 digest. The package uses the manifests in `scripts/ce-19.6.2-*-assets.json` and the [pinned catalog](../src/stock_ce_assets/ce-19.6.2.json). It includes English and Russian, the two locales selected by the server, plus original Rspack and Sprockets manifests and redistribution notices. The extraction step checks the image ID and does not execute the GitLab application.

```sh
docker run --name gitcrab-ce-assets -d --entrypoint sleep gitlab/gitlab-ce@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba infinity
python3 scripts/package-ce.py --from-container gitcrab-ce-assets
docker rm -f gitcrab-ce-assets
```

Recompile GitCrab after changing the archive. Keep the upstream license files with any redistribution.

## Optional external package

Existing installations can keep using a verified external package, for example to retain all upstream translation files. When an external package is configured, its files are verified at startup. The embedded distribution supplies missing entries. `FORGE_REQUIRE_CE_ASSETS=true` still requires a complete external package. The following installation instructions apply only to that configuration.

## Prepare once

Use Linux amd64 with Docker, Bash, jq, GNU coreutils, find, tar and gzip. From the source checkout, set `CE_ASSET_CONTAINER` to a running container from the image in the [catalog](../src/stock_ce_assets/ce-19.6.2.json). A disposable container with its entrypoint set to `sleep infinity` also provides these files. The script reads installed package files and checks the image ID, registry digest, version, architecture and FOSS revision. It needs no database credentials.

Use a new directory outside the checkout for each release. Transfer the archive and its checksum together to the GitCrab host.

```sh
set -eu
out=$(mktemp -d)
bash scripts/prepare-stock-ce-assets.sh --repository --project \
  "$CE_ASSET_CONTAINER" "$out/ce-web.tar.gz" account
(cd "$out" && sha256sum ce-web.tar.gz > ce-web.sha256)
```

On the GitCrab host, set `out` to the absolute path of the directory holding both files. Use an operator-owned directory on persistent storage. GitCrab keeps the `FORGE_*` configuration names for compatibility. Set `FORGE_STOCK_ASSETS_DIR` to a new directory path without a symlink.

```sh
set -eu
(cd "$out" && sha256sum -c ce-web.sha256)
export FORGE_STOCK_ASSETS_DIR="$out/ce-web"
mkdir "$FORGE_STOCK_ASSETS_DIR"
tar -xzf "$out/ce-web.tar.gz" -C "$FORGE_STOCK_ASSETS_DIR"
chmod -R a+rX,go-w "$FORGE_STOCK_ASSETS_DIR"
```

Only extract archives you prepared or received through a trusted channel. Use the transfer checksum to detect copying errors. GitCrab also checks the contents against the catalog built into the binary.

## Native binary

Complete the [PostgreSQL and user setup](../README.md) first. Use the same binary for verification and serving. For a [local build](../CONTRIBUTING.md#integration-and-browser-tests), use `./target/debug/gitcrab` in both commands. Persist the environment variables in the service configuration. The service account needs read access to the package and search access to its parent directories.

```sh
export FORGE_REQUIRE_CE_ASSETS=true FORGE_GRAVATAR_ENABLED=false
gitcrab verify-ce-assets "$FORGE_STOCK_ASSETS_DIR"
gitcrab serve --repos ./repositories
```

The check runs before the database connection, migrations or HTTP listener. An incomplete package, unexpected version, changed license, unreadable file or invalid digest stops startup. Inspect the reported path, check read permissions and prepare a fresh package if the bytes differ. Do not edit the manifests to bypass a mismatch.

## Native container

Set the database password as described in [Build with Compose](../README.md#build-with-compose). From the repository root, use [the external asset override](../deploy/compose/ce-assets.yaml) alongside [compose.yaml](../compose.yaml) for every command, including upgrades. The app sees a read-only bind mount at `/opt/forge/ce-web`. The host files must be readable by UID 10001.

```sh
export COMPOSE_FILE=compose.yaml:deploy/compose/ce-assets.yaml
docker compose --project-directory . config --quiet
docker compose --project-directory . build app
docker compose --project-directory . run --rm --no-deps app verify-ce-assets /opt/forge/ce-web
docker compose --project-directory . up -d
```

For an upgrade, verify a new directory with the target binary or image before switching the service to it. Keep the old binary and directory together until the browser checks pass. Replace the container after changing the mount. For a native service, restart the process after changing its environment. Asset verification runs on every start. The process serves verified bytes from memory.

## Coverage and integration

The [catalog](../src/stock_ce_assets/ce-19.6.2.json) maps 34 Rspack page entries to selected chunks and records the FOSS commit, package, image and dependency files. The optional external archive includes the same catalog as `provenance/provenance.json`, the size and SHA-256 of each of the 514 files in `provenance/asset-sha256.json`, both upstream asset maps, package.json, yarn.lock and both license notices. Preserve the archive contents. The combined asset manifest has SHA-256 `89f0c3cb8a7733e73b5867545fbd2f4a3a522c192c328d23b8b49a60db4597e4`.

GitCrab supplies authorized data, URLs and initial HTML through the [project](../src/v4/web_repository/stock_shell.rs) and [account](../src/web/stock_settings.rs) adapters. The adapters handle the rendering and startup work that Rails performs in GitLab CE.

For the role, renderer and known limitations of each page, see the [browser route matrix](../tests/fixtures/ce-19.6.2/ce-web-routes.tsv). The [user picker](../src/stock_ce_assets/user_select.rs) precompiles four static CE templates so the merge request forms work with the content security policy. The [blob controls](../src/stock_ce_assets/page_adaptations.rs) keep the single-file editor available without the Web IDE. Both adapters pin the original and adapted script digests. The original filenames still serve the original bytes.

### Live updates

The CE reviewer sidebar uses Action Cable on `/cable`. Forward WebSocket upgrades to the same GitCrab origin. The [Caddy configuration](../deploy/Caddyfile) already does this. PostgreSQL notifies connected GitCrab processes after a reviewer assignment or approval commits, including changes made through the REST API. Only the merge request ID crosses the notification channel. GitCrab rechecks the session and project permissions before returning reviewer data. Other subscription types still require a refresh.

## Branding

GitCrab uses its own name, logo and favicon by default. To customize them, set the environment variables below before startup. For containers, pass them to the app service and mount the PNG files read-only at the corresponding paths inside the container.

| Variable | Effect |
| --- | --- |
| `FORGE_BRAND_NAME` | Sign-in heading and page title suffix |
| `FORGE_BRAND_LABEL` | Accessible home link and sign-in image text, defaults to the configured name |
| `FORGE_BRAND_LOGO` | Path to a local PNG logo, up to 1 MiB |
| `FORGE_BRAND_FAVICON` | Path to a local PNG favicon, up to 1 MiB |

Changing the branding leaves user content and upstream notices intact. GitCrab uses the [MIT license](../LICENSE). Keep the [GitLab FOSS license](GitLab-LICENSE), the [icon license](../web/shell/icons-LICENSE.txt) and both license files in the archive. Before redistributing CE assets, review the [upstream sources and licenses](upstream.md) and applicable trademark terms.

## Verify offline

Stop the reference instance. Use a disposable account with the private `interface-parity` project seeded by the [visual fixture](../tests/visual/fixture.py). Provide its `base`, `username` and `password` in a private JSON file outside Git. With Node and Playwright installed, run the same check after installation and after an offline restart.

```sh
CHROMIUM=/usr/bin/chromium node tests/visual/ce_assets.cjs "$FORGE_TEST_ACCOUNT"
```

Chromium opens a fresh context, allows only the configured origin, checks the sign-in entry, reads Explore as a guest, fetches the project and group directories as a member, switches README between source and rendered views, updates the bio through the account form, verifies persistence through the API and restores the original value. If you configured a custom logo, pass the same `FORGE_BRAND_LOGO` variable to check that the sign-in form keeps the chosen image after loading. The report contains the Chromium version, origins, chunks and action results. It excludes credentials.
