# T01. CI setting required by eight MR pipeline examples

The [upstream QA project helper](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/project.rb#L339-376)
uses a GraphQL mutation for `skipBranchPipelinesForMrs`. Eight of the
[13 MR pipeline examples](rspec_mr_pipelines.md) depend on this call.
The other five use the default setting. This diagnostic verifies a
prerequisite. It does not award credit for any of the eight examples.

## Pinned CE expectations

| Observable | GitLab FOSS 19.6.2 source |
| --- | --- |
| Boolean input and project administration role | [Mutation](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/graphql/mutations/ci/project_ci_cd_settings_update.rb#L11-57) |
| The updated settings and errors together | [Payload](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/graphql/mutations/ci/project_ci_cd_settings_update.rb#L69-98) |
| Owner readback | [Project setting](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/graphql/types/ci/ci_cd_setting_type.rb#L74-79) |
| Initial false value and persistence | [Column](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L29688) and [request spec](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/graphql/mutations/ci/project_ci_cd_settings_update_spec.rb#L193-206) |

## Run

Use the [pinned QA dependencies and F01 inventory](rspec.md). Choose
fresh output files outside both checkouts and the scope directory.

```sh
b=tests/compat/benchmark
python3 -B "$b/rspec_ci_settings.py" --ce-source "$CE_CHECKOUT" \
  --scope "$SCOPE_DIR" --out "$OUT/ci-controls.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_ci_settings --timeout 90
```

The Ruby helper runs the original method on two accepted values, a transport
error, a top-level GraphQL error, a mutation error, a missing settings object
and an opposite value. The Python check extracts the original query from
the locked source blob and compares it byte for byte with the request.
The QA helper accepts both missing and incorrect values when the error
list is empty. The additional check requires the requested Boolean.

For the local diagnostic follow the [isolated server requirements](rspec_inherited_local.md).
The local probe only needs Git objects from CE and Python, Git, PostgreSQL
17 and a trusted GitCrab build on Linux. It reads no site account.

```sh
python3 -B "$b/rspec_ci_settings_local.py" --ce-source "$CE_CHECKOUT" \
  --scope "$SCOPE_DIR" --binary "$FORGE_BIN" --source-sha "$SOURCE_SHA" \
  --binary-sha256 "$BINARY_SHA256" --out "$OUT/ci-owner.json"
```

One disposable account creates an empty private project with Auto DevOps
disabled. No README or CI files are written and no runner is registered.
The probe verifies ownership and empty jobs and pipelines before and after
each phase. It first checks a known sibling Boolean on the same settings
object, reads the default, enables the target field and reads it back.
After restarting the same binary on the same port it checks the sibling
field, reads the persisted value, disables the target field and confirms
restoration. A failed owner control or incomplete fixture blocks the run.
Only fixed classifications and known field names from errors are retained.

Exit 0 means `local_match`, 1 means `difference` and 2 means `blocked` for
the server diagnostic. This probe cannot verify an actual MR pipeline,
the CE server, a transfer or performance.

## Mandatory pipeline success for three QA examples

Add `--require-success` to the local command and use a fresh output file.
Three [MR examples](rspec_mr_pipelines.md) at lines 77, 141 and 188
require both CI settings. The pinned QA project helper at
`qa/qa/resource/project.rb:379` sends a project PUT with
`only_allow_merge_if_pipeline_succeeds` and checks for HTTP 200.

With the skip setting enabled, the probe reads the default, requests
mandatory success, reads again, restarts the server and checks persistence.
It then disables mandatory success and verifies restoration before turning
off the skip setting. Each read compares the owner’s REST project with
GraphQL `onlyAllowMergeIfPipelineSucceeds` and the current skip setting.
A missing Boolean, rejected update or lost value produces a difference
even if the original skip probe succeeds. An unavailable fixture blocks
the diagnostic. The `success` section lists the three affected QA IDs.
The probe opens no MR and gives these examples no execution credit.
