# GitCrab cleanup and compatibility plan

**Replacing a running GitLab CE instance is blocked.** Keep production traffic and data on CE.
The [compatibility checklist](docs/compatibility.md) distinguishes a fresh installation from a migration.
The [cleanup tracker](https://github.com/git-rust/git-crab/issues/1369) links the work below.
The [earlier audit and test log](https://github.com/git-rust/git-crab/blob/f8b8b7d0a62777d549a9566208ebaf1425e0fc52/CLEANUP_PLAN.md) records results by revision.

## Project map

| Area | Entry points and boundaries |
| --- | --- |
| Server | [src/main.rs](src/main.rs) starts the Rust CLI and Tokio services. Preserve the installed `gitcrab` command, `forge-server` target and `FORGE_*` settings. |
| Storage and recovery | [src/schema.rs](src/schema.rs) validates the SQLx ledger before applying PostgreSQL migrations. Preserve applied checksums and add new migrations. Keep import, storage recovery and rollback checks in the server repository. |
| API and UI | [src/access.rs](src/access.rs) and [src/v4/](src/v4/) cover access, REST and GraphQL. Recheck mutable permissions under the write lock or transaction. [src/web.rs](src/web.rs) serves pages with embedded assets from [web/](web/). [Frontend tools](tools/frontend/README.md) verify their sources. |
| Packaging | [compose.yaml](compose.yaml) starts the local stack. [deploy/](deploy/) holds installation, Compose overrides and release tools. The [CE adapters](https://github.com/git-rust/git-crab-compat/tree/ea7ffe79a83e80c2ec2e330b77712c47209e853a/interop) live in the optional `tools/ce` submodule. |
| Verification | [tests/server/](tests/server/) covers server regressions. [qa/](qa/) holds test harnesses and [GitLab QA](qa/gitlab_e2e/README.md). [git-crab-compat](https://github.com/git-rust/git-crab-compat/tree/main/benchmark) owns the benchmark and cloud infrastructure. Keep the server build independent of the pinned `tools/ce` checkout. |

## Work queue

| Status | Priority and evidence |
| --- | --- |
| DONE | Phase 1 covered [migration history](https://github.com/git-rust/git-crab/issues/1370), [CI import preflight](https://github.com/git-rust/git-crab/issues/1368), [Git errors](https://github.com/git-rust/git-crab/issues/1367) and [benchmark separation](https://github.com/git-rust/git-crab/issues/1384). Preserve the distinction between an empty repository and a failed Git read. |
| DONE | [Layout #1409](https://github.com/git-rust/git-crab/issues/1409) closed after [#1410](https://github.com/git-rust/git-crab/pull/1410) and [#1424](https://github.com/git-rust/git-crab/pull/1424) merged. [Compat #98](https://github.com/git-rust/git-crab-compat/pull/98) updated the paths and the [adapter move](https://github.com/git-rust/git-crab-compat/pull/113) retained all 50 Rust tests. [Compat #99](https://github.com/git-rust/git-crab-compat/issues/99) tracks the additional [provenance check](https://github.com/git-rust/git-crab/pull/1429). |
| IN_PROGRESS | [Original GitLab QA #1403](https://github.com/git-rust/git-crab/issues/1403#issuecomment-8238515619) paired first outcomes for 368 RSpec IDs. [#1416](https://github.com/git-rust/git-crab/issues/1416) indexes cases where CE passed and GitCrab failed. Record actual starts, setup failures, blocked cases and retries separately for each target. [#1406](https://github.com/git-rust/git-crab/pull/1406) shipped the upstream runner. The [layout](https://github.com/git-rust/git-crab/actions/runs/52867564328) and [adapter](https://github.com/git-rust/git-crab/actions/runs/53158602407) runs had identical first statuses for all 296 selected IDs. Both reported a shard problem. Distinguish [RSpec errors outside examples](qa/gitlab_e2e/README.md) from lab cleanup failures and preserve historical results. |
| IN_PROGRESS | [GitCrab 650070f3 and CE 1d622aee](https://github.com/git-rust/git-crab-compat/actions/runs/53206957531/job/164766765583) matched 35/35 diagnostics across REST, translated Users cases, Git HTTP and Chromium. Like the [earlier run](https://github.com/git-rust/git-crab-compat/actions/runs/52876892214/job/163695806148) on [cf375b7b](https://github.com/git-rust/git-crab/pull/1402), these earn zero behavioral passes. Recheck [web changes](https://github.com/git-rust/git-crab/pull/1182) and [REST](https://github.com/git-rust/git-crab-compat/issues/31) for allowed and denied roles. [Client coverage](https://github.com/git-rust/git-crab-compat/issues/92), [GraphQL](https://github.com/git-rust/git-crab-compat/issues/32) and [browser checks](https://github.com/git-rust/git-crab-compat/issues/33) remain open. |
| BLOCKED | [Direct database exchange](https://github.com/git-rust/git-crab-compat/actions/runs/53210165094/job/164776940037) on GitCrab 650070f3 and CE 1d622aee matched 119/130 initial comparisons, up from [118/130](https://github.com/git-rust/git-crab/issues/22#issuecomment-8288482954). [Both receivers failed to start](https://github.com/git-rust/git-crab/issues/1442) on the exchanged copies, blocking all 120 replay comparisons. Keep independent references for each direction. |
| TODO | [Split the remaining compatibility tests](https://github.com/git-rust/git-crab-compat/issues/94) by consumer. Keep server fixtures, including GraphQL documents used at compile time. Verify callers before moving shared files. |
| BLOCKED | Full replacement requires [all 56 readiness checks](https://github.com/git-rust/git-crab-compat/issues/73). Round A awaits complete scenario coverage and a verified candidate. The [earlier rehearsal](docs/ce-rehearsal.md) found incompatible database schemas. |

## How to verify a change

- Start each task on a clean branch named for the work, such as `ci/gitlab-e2e` or `refactor/repository-layout`. Limit parallel work to eight disjoint scopes with one owner for shared manifests and lockfiles. Reproduce the failure, add a regression test and make the smallest fix. Preserve failing tests and diagnostics.
- Run the [contributor checks](CONTRIBUTING.md) and [audit checks](docs/AUDIT_SETUP.md#routine-checks). Run Rust builds and tests sequentially with `CARGO_BUILD_JOBS=2`. Prepare the [pinned adapters](CONTRIBUTING.md) and check all four packages with [scripts/check-rust](scripts/check-rust) before integration.
- Update the status here. Record the SHA, PR, commands, test counts by outcome and remaining risks in the issue. [Report confirmed server differences](https://github.com/git-rust/git-crab/issues/new?template=compatibility.yml) with both revisions, role, steps and redacted results. Follow the [private reporting policy](SECURITY.md) for security issues. Track measurement errors in [compat](https://github.com/git-rust/git-crab-compat/issues/21).
- Prefer a local Linux VM. Only a [new release publication](.github/workflows/dockerhub.yml) may trigger the [Vultr benchmark](https://github.com/git-rust/git-crab-compat/issues/87). Retrying an existing release does not authorize another rental.

## Repository API checks

The [earlier diagnostic](https://github.com/git-rust/git-crab-compat/actions/runs/52823835178/job/163516094648) matched 25 of 30 REST cases after [#1399](https://github.com/git-rust/git-crab/pull/1399).
[#1402](https://github.com/git-rust/git-crab/pull/1402) fixed [nonpositive branch pages](https://github.com/git-rust/git-crab/issues/1400) and [four missing-commit responses](https://github.com/git-rust/git-crab/issues/1401).
The [paired repeat](https://github.com/git-rust/git-crab-compat/issues/92#issuecomment-8286191175) matched all 30 cases on `cf375b7b`, which has the same tree as `774cc11a`.
The REST ledger contains 104 observations and 520 blocked records. These checks give no round A credit.

## Compatibility Ready criteria

1. Pin one GitCrab build, [GitLab FOSS CE 19.6.2](docs/upstream.md), the benchmark and client versions. Run round A on isolated Linux x86_64 hosts with equal limits and synthetic data. Count all mandatory scenarios and gaps, including blocked cases, in `N`. Count verified matches in `P`. Require `P = N > 0` without pooling attempts.
2. Freeze writes. From independent, restorable copies of A, test direct database exchange and conversion in both directions with matching storage and keys. A failed direct boot blocks that replay. Verify inherited data, deletions, rights and side effects before new writes. Repeat the workload in both B runs and verify persistence after restart.
3. [Rehearse lossless rollback](https://github.com/git-rust/git-crab-compat/issues/66) before writes, after acknowledgement and after a lost response. Each continuous transfer or rollback window through verified write recovery must be at most 600,000 ms.
4. Compare the [performance profile](https://github.com/git-rust/git-crab-compat/issues/65) against the [migration criteria](docs/compatibility.md#6-migration-decision). Independently recompute and [publish redacted verdicts](https://github.com/git-rust/git-crab-compat/issues/72) for fresh installation, selective migration, direct exchange and full replacement. Missing evidence, data loss, incorrect access or unexplained differences block replacement.
