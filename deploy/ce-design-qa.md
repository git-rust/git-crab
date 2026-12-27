# Paired issue design QA

The [native CE QA workflow](../.github/workflows/native-ce.yml) runs
[#213](https://github.com/git-rust/git-crab/issues/213) on a fresh runner
in the independent `design` job. Dispatch it against a reviewed commit on
`main` with the [native QA command](native-qa.md).

The job builds the candidate from the checkout. Before starting either
server it runs `bash deploy/prepare-ce-qa.sh design`, prepares the pinned
CE image and selects the matching Ruby, Bundler and GraphQL.js. The same
`browser` input controls both jobs. Each side reports the chosen browser,
either Chrome by default or Firefox on explicit request.
The CE container has an internal network with no published
ports. The driver accepts no endpoint, account or token input. Fixture
accounts are disposable and live only for this run.

The [browser cleanup check](native-qa.md#check-browser-session-cleanup)
runs before either server starts. A failed reset leaves the job red while
the upload and annotation checks still collect their own results.

For a local check of the evidence parser and the document loader syntax,
run these commands without starting either server.

```sh
python3 -B deploy/test-ce-design-qa.py
node --check deploy/ce_design_documents.cjs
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
through `bin/qa Test::Instance::All`. Its [group](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/group.rb#L28-34)
and [project](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/project.rb#L62-67)
factories default to public visibility. A private parent would prevent
subgroup creation. A regular account owns a new public QA group inside
each disposable instance for this synthetic example only. The driver
requires an HTTP origin on `127.0.0.1` with an explicit port before creating
fixtures or running the browser. The two PNG projects stay private.

Require one started and passed RSpec example with the pinned ID,
zero failures, skips, pending examples and errors outside examples. After
QA, the public project under the new group's `design-management-<8 hex digits>`
subgroup must still expose the example's `banana_sample.gif`
with a positive note count in a new design-list response. The separate API
replay uses `testfile.png`. An absent project, even due to
upstream cleanup, leaves this postcondition unverified and fails the job.

After a started example fails, the job independently reads the fresh QA
group, issue and design list with the same ordinary account.
`failed_qa_readback` records `no-project`, `no-issue`, `no-design`,
`gif-no-notes`, `gif-with-notes` or `unavailable`. This describes only
what remains visible after QA. A note count cannot establish its text
or prove the UI interaction. The example still fails and `annotated`
stays false for every failed example.

For a failed RSpec example, `qa.failure_step` identifies the innermost
known line in the pinned spec or its hooks. The `qa.failure_kind` field
classifies the exception. The [observer](ce_design_failures.rb) reads
the first exception before RSpec formats its backtrace. It keeps only
the example ID, exception class, selected source locations and two
flags in the private temporary directory. The original RSpec report
alone supplies status, counts and the evidence digest.

`qa.failure_source` identifies a single failure (`single`), the first
of multiple errors (`primary`) or a fallback to the original report
(`stock`). The corresponding `qa.failure_frame` distinguishes a pinned
`spec` or `hook` location from a stack without those locations (`other`)
or an unavailable stack (`empty`).

The group and project factories share a source line, so
`group-or-project-setup` cannot distinguish them. An unknown location
or exception class yields `unknown` in the corresponding field. These
categories do not establish the cause. No paths, stack frames, exception
text or class names are published. A failed example skips the separate
annotation readback and leaves `annotated=false`.

Accept only a zero exit with both side records showing `verified_uploads=2`,
`qa.status=passed`, `annotated=true` and verified CE cleanup. Keep the
candidate and fixture hashes, exact revisions, RSpec digests and counts.
Missing evidence, including a failed dependency setup, blocks a parity
claim. Discard the ephemeral runner, including all QA artifacts.
