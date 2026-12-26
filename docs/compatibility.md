# GitCrab feature and compatibility checklist

**You can try GitCrab on an empty instance. Keep production traffic on GitLab CE.** GitCrab uses a different database schema. Mounting a CE database in the GitCrab container will not perform a migration. Start with the [migration rehearsal](migration.md).

**[0.1.0-alpha.3](../CHANGELOG.md).** The [release notes](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.3) link the verified build and Quality runs. See the [release checklist](releasing.md) for verification. The results below apply to their linked revisions. Full paired CE, browser and Runner comparisons remain pending.

The comparison target is [GitLab FOSS CE 19.6.2](upstream.md). A checked box covers only the action described. An open box names a gap or a planned comparison for the CE replacement effort. The [server test suite](https://github.com/git-rust/git-crab/actions/runs/49727416237/job/153185164676) runs against GitCrab with PostgreSQL. Only a paired run can establish that CE behaves the same way.

| Decision | Current status |
| --- | --- |
| New single-node instance | Ready for evaluation with disposable data |
| Same screens and actions as CE | Partial. See the [browser and API gaps](#4-browser-and-api-compatibility) |
| Replace a running CE server | Blocked. See the [migration checks](#6-migration-decision) |

## 1. Installation and storage

- [x] **[v0.1.0-alpha.1](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.1).** Both Linux amd64 and arm64 passed [the image and archive tests](https://github.com/git-rust/git-crab/actions/runs/50696706655). The [test](../deploy/test-image.sh) checks readiness, loads the sign-in form, creates a user and project, pushes over HTTP, replaces the containers and reads back the same commit.
- [x] **Private services.** [Host Compose](../compose.host.yaml) keeps PostgreSQL off public ports and binds the app to loopback. The app has a 512 MiB limit and PostgreSQL has 320 MiB by default.
- [ ] **Capacity.** Measure a representative workload on the target hardware. Memory limits alone cannot predict how many concurrent users the host will support.
- [x] **Upgrade rehearsal.** On [amd64 and arm64](https://github.com/git-rust/git-crab/actions/runs/51145050399), the [packaged rehearsal](operations.md#run-the-packaged-upgrade-rehearsal) upgraded synthetic data from alpha.1 and independently restored the previous version on fresh volumes. Rehearse on an isolated copy of your own data before an upgrade.

## 2. Accounts, groups and access

- [x] [Sign-in locks](../tests/server/login_locks.rs), [MFA recovery](../tests/server/mfa_session.rs) and [administrator grants](../tests/server/admin_instance.rs) have server tests, including concurrent use of the same recovery code.
- [x] [Group moves](../tests/server/group_lifecycle.rs), [membership removal](../tests/server/group_membership.rs) and [project visibility](../tests/server/project_visibility.rs) have tests for how access changes.
- [ ] Replay grant, expiry, revocation and account blocking before and after transfer. Compare browser, API, Git and package access for owners, members and outsiders. Any unauthorized read or write blocks migration.
- [ ] Reissue personal access tokens, reconnect OAuth clients and register runners using the [credential migration steps](migration.md#accounts-and-credentials). Existing CE credentials cannot all be reused unchanged.

## 3. Repositories, planning and review

- [x] GitCrab checks [protected branches and commit history](../tests/server/repository_access.rs), [SSH deploy keys](../tests/server/deploy_keys.rs) and [LFS permissions](../tests/server/lfs_policy.rs). The Docker Hub quick start exposes HTTP only. Git SSH needs a separate listener.
- [x] [Issue edits](../tests/server/work_item_routes.rs), [internal notes](../tests/server/internal_issue_notes.rs), [project and group boards](../tests/server/project_boards.rs), [work item state](../tests/server/work_item_widgets.rs) and [snippet history](../tests/server/snippets.rs) have tests for selected roles and actions.
- [x] [Merge request visibility](../tests/server/merge_request_visibility.rs) and [review versions](../tests/server/merge_request_versions.rs) have tests that include updates after import.
- [ ] Compare forks, protected refs, approvals, merge conflicts, wiki history, milestones, search filters and file downloads against CE. Check object IDs and bytes after edits, deletions and restarts.

## 4. Browser and API compatibility

- [x] The default binary and image include [GitLab CE 19.6.2 browser assets](ce-assets.md). Run `npm --prefix frontend run verify` to check the release files and dependencies for every entry point in the [route inventory](../tests/fixtures/ce-19.6.2/ce-web-routes.tsv).
- [x] The server handles selected [private project queries](../tests/server/graphql_browser.rs) and [release asset actions](../tests/server/release_assets.rs).
- [ ] Compare [desktop and mobile captures](../tests/visual/README.md) with the pinned CE version. The inventory identifies the upstream page behind each supported workflow. Its coverage excludes CE features without a GitCrab counterpart. Check navigation and persisted changes for empty, populated and denied states.
- [ ] Run [REST, GraphQL and upstream QA comparisons](../tests/compat/README.md) against both systems. The [pinned inventory](../tests/fixtures/ce-19.6.2/) contains 1,544 REST routes, 991 GraphQL operations, 953 root fields and 368 QA examples. An endpoint returning HTTP 200 can still expose the wrong fields or permissions.

### Bulk merge request edits

The project list submits global merge request IDs. GitCrab requires
Developer access and checks the entire selection before writing. A
Developer can change the state of their own requests. Closing or reopening
another author’s request requires Maintainer access. Duplicate, foreign and
historical IDs fail the selection.

The pinned CE [bulk service](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/services/issuable/bulk_update_service.rb#L73-108)
processes authorized requests individually. Its [update service](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/services/issuable_base_service.rb#L317-353)
changes [state and subscription](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/services/issuable_base_service.rb#L479-509)
before saving metadata. [Explicit subscription choices](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/models/concerns/subscribable.rb#L76-88)
survive later assignment changes. On success the [controller](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/controllers/concerns/issuable_actions.rb#L139-148)
returns HTTP 200 and a JSON `notice` with the count.

GitCrab processes the selection in IID order and stops at the first
failed edit. Earlier commits remain in place. If reopening fails because
a branch disappeared, the failed request keeps its original subscription
and metadata. A later metadata error can leave state or subscription changes
in place. Inspect each selected request before retrying. CE can skip
unauthorized items and continue after certain callback failures.

- [ ] Compare the [server cases](../tests/server/merge_request_bulk.rs)
  and [browser interaction](../tests/merge_request_bulk.py) on both builds.
  The source comparison leaves runtime and failure-response parity open.

### Merge request rebase

`PUT /api/v4/projects/:id/merge_requests/:iid/rebase` queues a same-project rebase.
Poll the merge request with `include_rebase_in_progress=true` until
`rebase_in_progress` is false and check `merge_error`. A conflict or a changed
branch leaves the competing update intact. Retry after inspecting both tips.
`skip_ci=true` suppresses pipelines for this publication. An already-current
source needs no new commit. Protected sources require both push and force-push access.

- [x] [Paired rebase run](https://github.com/git-rust/git-crab/actions/runs/51962018157/job/160657209051) on GitLab FOSS CE 19.6.2 and [GitCrab `c783f17`](https://github.com/git-rust/git-crab/commit/c783f17c95ab83dca5e4e9f4dd1ac5b431fa10ae) passed 4/4 checkpoints on each side. Both private projects returned 404 to the outsider and 202 with `rebase_in_progress=true` to the owner. After polling, the clean replay had no merge error, a new head with the target as its only parent, matching author metadata and file contents, and the expected version head and base. The conflicting replay reported a rebase error and preserved both tips.
- [ ] Repeat the [expanded test](../tests/server/merge_request_versions/rebase.rs) with `python3 -B deploy/ce_profiles.py rebase` in the [isolated lab](../tests/compat/README.md#manual-isolated-profiles). It requires six checkpoints per side and adds complete tree, version, denied-ref and pipeline checks. The [pinned CE endpoint](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/merge_requests.rb#L1034-1064) declares one optional Boolean, `skip_ci`. The four-checkpoint run sent `true` in JSON without a CI configuration. Pipeline counts with CI enabled, option defaults, query parameters and rate limits remain unverified against CE.
- [ ] Compare protected sources, restarts, concurrent pushes, retries, approvals and cold and warm runs with CE. The route inventory lists test clients only. GitCrab rejects fork and imported-history rebases. Use a local rebase for non-linear histories or more than 256 commits.

## 5. CI/CD, publishing and integrations

- [x] Tests exercise [CI includes](../tests/server/ci_include_rules.rs), [job artifacts and JUnit reports](../tests/server/ci_junit_artifacts.rs), [deployment controls](../tests/server/ci_forward_deployments.rs) and the [Pages lifecycle](../tests/server/pages.rs).
- [x] Selected [NuGet operations](../tests/server/package_nuget.rs), [Composer and Terraform packages](../tests/server/package_registry.rs) and [registry metadata and grants](../tests/server/registry_repositories.rs) have server tests.
- [x] The [webhook queue](../tests/server/webhook_queue.rs) and [notification mail](../tests/server/notification_mail.rs) have recovery and duplicate-delivery checks.
- [ ] Run the official Runner through a push, pipeline, job log, artifact download and deployment on both systems. Exercise Pages with a working host, OCI uploads and pulls with an external registry, and webhook and mail retries with test receivers. Check pending work after the exchange.

## 6. Migration decision

- [x] [Portable exports](../tests/server/portable_export.rs) can resume after a restart. The server checks access again before download. The [import guide](migration.md) covers selected data types and their prerequisites.
- [ ] **Direct exchange is blocked by schema differences.** Record direct startup and conversion results separately in each direction. Keep originals isolated. Never run these checks against live data.
- [ ] Follow the [candidate scope and recorded blockers](ce-rehearsal.md). Complete [one paired benchmark](../tools/e8/exchange.md) on synthetic data. Run CE and GitCrab in parallel, exchange their databases with matching storage, then repeat the same operations. Verify the other system's writes, IDs, files and deletions before creating new data.
- [ ] Require zero lost data, access errors, failed samples and unexplained UI differences. Reconcile all required contracts in both rounds. Report skipped and missing cases separately.
- [ ] For equal workloads require p95 latency, CI queue p95, CPU time, mean and peak PSS memory no higher than CE, and throughput no lower. Report disk and network traffic separately.
- [ ] Rehearse rollback after new writes, including the [separate crash replay](../CONTRIBUTING.md#integration-and-browser-tests). The routine Quality run skips that CE-dependent test.

## Outside this release target

- GitLab Enterprise Edition features and GitLab.com hosted services fall outside the pinned FOSS CE reference.
- This checklist covers a single node. Multi-node high availability and automatic failover need a separate design and acceptance criteria.
- A production cutover, automatic conversion of every CE credential and a full CE installation on the application host are outside the Docker Hub installation procedure.

When updating a checkbox, link the exact release and test that exercised the action. Record the role and any remaining differences. Keep private datasets, logs, credentials and generated reports outside the repository.
