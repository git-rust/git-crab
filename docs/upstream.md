# GitCrab’s GitLab sources and licenses

GitCrab uses GitLab FOSS CE 19.6.2 as its compatibility reference. The REST schema checks and GitLab QA tests pin [commit `1d622aeef067af01274e9569ac3760c8c15c7e1d`](https://gitlab.com/gitlab-org/gitlab-foss/-/tree/1d622aeef067af01274e9569ac3760c8c15c7e1d). See the [GitLab FOSS license](GitLab-LICENSE) and [compatibility test instructions](../tests/compat/README.md).

## Components and templates

- The [frontend guide](../tools/frontend/README.md) shows how to check out the matching Vue and Haml sources. The [GraphQL fixtures](../tools/frontend/vendor/gitlab/) used by tests and the compatibility probe retain the [GitLab license](../tools/frontend/vendor/gitlab/LICENSE). The embedded browser archive contains the upstream distribution notices under `licenses/`.
- The [CI template archive](../src/ci/ce-ci-templates.zip) contains templates from `lib/gitlab/ci/templates` and the upstream license. To rebuild it, run [`scripts/generate-ce-ci-templates.sh /path/to/gitlab-foss`](../scripts/generate-ce-ci-templates.sh) from the repository root. You need Bash, Git, tar, Info-ZIP (`zip`), GNU Findutils and GNU Coreutils.
- See the [project API template sources](../src/v4/templates/SOURCES.md) for the origin and separate license notices of the built-in templates.
- The [browser route inventory](../tests/fixtures/ce-19.6.2/ce-web-routes.tsv) records upstream controllers, routes and JavaScript entry points for browser tests.

## Browser distribution

[GitCrab embeds the CE distribution](ce-assets.md) and serves the supported pages directly. The original scripts manage personal access tokens through GitCrab at `/-/user_settings/personal_access_tokens`. Verification uses the [profile checksums](../scripts/ce-19.6.2-profile-assets.json) and other per-feature manifests. Preserve both upstream licenses in the distribution.

The Docker build verifies the archive and exports the files listed in `release_license_files` in the [CE catalog](../src/stock_ce_assets/ce-19.6.2.json). Find the FOSS and Omnibus texts under `/usr/share/doc/gitcrab/ce/licenses/` in the image or `share/doc/gitcrab/ce/licenses/` in a Linux archive. The adjacent `provenance/` directory contains the upstream package manifest, Yarn lockfile and asset manifests. The SPDX inventories include declared dependencies, which can include build tools.

To inspect the same files locally, run `python3 scripts/package-ce.py --export-notices /path/to/new-directory`. The output directory must be new.
