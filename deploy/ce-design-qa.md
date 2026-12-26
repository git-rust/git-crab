# Paired issue design QA

Run [#213](https://github.com/git-rust/git-crab/issues/213) as a separate
manual job in the isolated CE compatibility workflow after integrating
`deploy/ce_lab.py`. Use a fresh Linux runner, `contents: read`, trusted
`main`, `workflow_dispatch` and checkout without persisted credentials.
Use the same locked candidate build and PostgreSQL path as the other
profiles. No endpoint, account or token input is needed.

## Prepare dependencies before starting either server

Use the GitLab FOSS CE revision below, Node, Chromium with the matching
ChromeDriver, and the Ruby and Bundler versions required by the pinned
`qa/Gemfile.lock`. Put `ruby`, `bundle`, Chrome and `chromedriver` on
`PATH`. Use a runner with enough space for a second local checkout. The
source needs all blobs for the QA checkout and GraphQL fragments.

```sh
set -eu
umask 077
work="$RUNNER_TEMP/paired-design"
pin=1d622aeef067af01274e9569ac3760c8c15c7e1d
mkdir "$work"
git init -q "$work/source"
git -C "$work/source" fetch --no-tags --depth=1 https://gitlab.com/gitlab-org/gitlab-foss.git "$pin"
git -C "$work/source" checkout --detach "$pin"
test "$(git -C "$work/source" rev-parse HEAD)" = "$pin"
npm install --prefix "$work" --ignore-scripts --no-audit --no-fund --save-exact graphql@16.11.0
(cd "$work/source/qa" && BUNDLE_PATH="$work/gems" BUNDLE_FROZEN=true bundle install)
python3 -B deploy/test-ce-design-qa.py
node --check deploy/ce_design_documents.cjs
```

Preload the CE image pinned in `deploy/ce_lab.py`. Run the following step
with loopback and the internal CE bridge available and external egress
blocked. Retain only the redacted workflow output.

```sh
export PATH="/usr/lib/postgresql/16/bin:$PATH"
python3 -B deploy/ce_design_qa.py
```

## Read the evidence

Each side needs two distinct private README projects. For each new issue
the original list operation must return zero files before upload. The
multipart mutation uses the 36,978-byte upstream PNG and the original
document with its fragments. A fresh query must return the same design
ID and filename immediately and again after one second. The API runs
use the disposable GitCrab owner and CE's built-in owner.

Separately, each side runs the unmodified
[upstream annotation example](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/specs/features/browser_ui/2_plan/design_management/add_design_content_spec.rb#L20-30)
through `bin/qa Test::Instance::All`. A regular account owns a fresh private
QA group. Require one started and passed RSpec example with the pinned ID,
zero failures, skips, pending examples and errors outside examples. After
QA, the group's project must still expose the example's `banana_sample.gif`
with a positive note count in a new design-list response. The separate API
replay uses `testfile.png`. An absent project, even due to
upstream cleanup, leaves this postcondition unverified and fails the job.

Accept only a zero exit with both side records showing `verified_uploads=2`,
`qa.status=passed`, `annotated=true` and verified CE cleanup. Keep the
candidate and fixture hashes, exact revisions, RSpec digests and counts.
Missing evidence, including a failed dependency setup, blocks a parity
claim. Discard the ephemeral runner, including all QA artifacts.
