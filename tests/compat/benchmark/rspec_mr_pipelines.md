# T01. Duplicate merge request pipelines

The [upstream spec](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/specs/features/api/4_verify/prevent_duplicate_mr_pipelines_spec.rb)
contains 13 QA declarations. This offline control runs their original bodies
and shared examples in four independent Ruby processes. It records definition
and inclusion lines, config digests, setting calls, pipeline sources, statuses
and the exact failure classes. It makes no HTTP requests and schedules no jobs.

Use [the native QA dependencies and F01 inventory](rspec.md). Choose a
fresh directory outside the source and inventory trees.

```sh
python3 -B tests/compat/benchmark/rspec_mr_pipelines.py \
  --ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --out "$OUT/mr-ci.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_mr_pipelines --timeout 90
```

## Expected sources on a push to an open MR

Each source case creates the MR, waits for the initial pipelines, then
commits another file to its branch. The table shows only new pipelines on
that last commit. An MR source means `merge_request_event`. A branch source
means `push`. The two-source assertions check inclusion. Single-source
cases use exact multisets and the zero case checks stable count.

| Workflow | Default | Skip branch pipelines for MRs enabled | Separate success requirement |
| --- | --- | --- | --- |
| No workflow rules | Branch | MR | MR running or mergeable |
| Allow both | Both | MR | — |
| MR only | MR | MR | MR running or mergeable |
| Branch only | Branch | None | `ci_must_pass` |
| Invalid YAML | Both | MR | — |

The three gating examples run with the skip setting and mandatory pipeline
success. The helper supplies one immediate observation per wait, a synthetic
initial pipeline list and an in-memory project creator. The pinned project
resource builds the settings requests and checks GraphQL errors. The pinned
commit resource builds each config and update request. The original waiter,
eventual matcher and spec assertions run with synthetic time. No asynchronous
scheduling, permissions, project creation or merge execution is tested here.

## Controls

| Mode | Required result |
| --- | --- |
| `expected` | All 13 pass, with running MR pipelines accepted |
| `completed` | All 13 pass, with the two running statuses replaced by `mergeable` |
| `reversed` | 11 expectation failures and two explicit upstream wait errors |
| `unsupported` | Eight settings updates stop before MR creation on GraphQL errors with HTTP 200. The other five examples pass |

Any other result blocks verification. These controls are four observations
of the same 13 declarations and contribute zero paired or product passes.

## Live prerequisites

Use fresh project fixtures with equivalent project administration rights.
The [QA project helper](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/project.rb#L339-385)
sets `projectCiCdSettingsUpdate(input: {fullPath, skipBranchPipelinesForMrs})`
and requests `ciCdSettings.skipBranchPipelinesForMrs` and `errors`.
The gating examples also update `only_allow_merge_if_pipeline_succeeds`.
For a live comparison require the requested settings to read back correctly
before opening the MR. An unavailable field or failed update blocks the
dependent examples. Record the mutation discrepancy separately. Keep the
five default-setting cases independently runnable. Use bounded real waits
and ensure a user runner cannot execute this fixture.
