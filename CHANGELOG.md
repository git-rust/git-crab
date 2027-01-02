# GitCrab changelog

Entries describe candidates until they appear in [GitHub Releases](https://github.com/git-rust/git-crab/releases).

## Unreleased

**New installation required.** Migrations 401–403 establish a [new database baseline](docs/operations.md#database-requirements). This version rejects earlier GitCrab databases. Start with an empty `public` schema in a new database and separate repository storage. Keep the original release, data and [verified backups](docs/operations.md#backup-and-restore) for recovery.

## 0.1.0-alpha.4

This alpha adds opt-in Git over SSH for Compose installations, design discussions and more checks for imported history. Use an isolated GitCrab instance for migration rehearsals. **Keep GitLab CE on its existing server.** Full compatibility, recovery under load and a two-way migration still need verification.

**Upgrading from alpha.3 applies 39 database migrations at startup.** The new migrations span 0323 through 0383 with gaps. They include changes to existing note IDs used by GraphQL, account history and project data. Stop writers and [verify an offline backup](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/docs/operations.md#backup-and-restore) before upgrading. Keep the matching repositories, keys and any external registry data. For rollback, restore the pre-upgrade snapshot to fresh volumes with alpha.3. Changing the image alone cannot reverse these migrations.

### What changed

- **Git over SSH.** Compose installations can publish a separate Git SSH listener. Follow the [SSH guide](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/deploy/git-ssh.md) to check port mappings and host keys. The release tests exercise HTTP and SSH access after container replacement and recovery. [#289](https://github.com/git-rust/git-crab/pull/289) · [#302](https://github.com/git-rust/git-crab/pull/302)
- **Projects and design reviews.** Manage project feature flags, reactions and badges. Upload design versions, annotate images and keep their discussions when exporting and importing a project. [#264](https://github.com/git-rust/git-crab/pull/264) · [#276](https://github.com/git-rust/git-crab/pull/276) · [#312](https://github.com/git-rust/git-crab/pull/312) · [#315](https://github.com/git-rust/git-crab/pull/315)
- **Imports.** Strict offline account imports can preserve source user IDs. Issue and merge request imports preserve individual discussion URLs. CI history checks report unsupported jobs and retain runner tags for completed historical builds. See the [migration guide](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/docs/migration.md) for scope and limits. [#491](https://github.com/git-rust/git-crab/pull/491) · [#495](https://github.com/git-rust/git-crab/pull/495) · [#538](https://github.com/git-rust/git-crab/pull/538) · [#546](https://github.com/git-rust/git-crab/pull/546) · [#832](https://github.com/git-rust/git-crab/pull/832)
- **Operations.** Administrators can check worker lag and fence writes during a rehearsal. The recovery tools check the frozen copy and queued work before writes resume. [Operations guide](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/docs/operations.md) · [#314](https://github.com/git-rust/git-crab/pull/314) · [#327](https://github.com/git-rust/git-crab/pull/327)

### Thanks

Thanks to [@Favisya](https://github.com/Favisya) for keeping the wiki table of contents visible when pages load out of order, fixing to-do filters and adding Markdown tables, task lists and strikethrough. [#221](https://github.com/git-rust/git-crab/pull/221) · [#243](https://github.com/git-rust/git-crab/pull/243) · [#244](https://github.com/git-rust/git-crab/pull/244)

[Verify downloads](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/docs/releasing.md#verify-a-download) · [Linux](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/docs/linux.md) · [Docker Compose](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/deploy/dockerhub.md#choose-a-published-alpha) · [Compatibility](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.4/docs/compatibility.md) · [Full diff](https://github.com/git-rust/git-crab/compare/v0.1.0-alpha.3...v0.1.0-alpha.4)

## 0.1.0-alpha.3

This release fixes GitLab CE compatibility issues in code review, project sharing, CI/CD and wiki navigation. GitLab FOSS CE 19.6.2 remains the comparison target. Full paired browser, API and Runner comparisons are still pending. Keep existing GitLab CE traffic on its current server.

**Upgrading from alpha.2 applies 16 database migrations at startup.** Migrations 0304–0311 and 0315–0322 add discussion and review data, CI resource groups and sharing rules. Migration 0319 also updates existing wiki slugs for paths containing spaces. Stop writes and [verify an offline backup](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.3/docs/operations.md#backup-and-restore) before upgrading. For rollback, restore the matching pre-upgrade database and repositories to fresh volumes with alpha.2. Include external registry data if used. Restarting the old image alone cannot reverse these migrations.

### What changed

- **Code review and discussions.** Search and sort merge requests, read full discussion threads, publish draft notes and track changes to labels, milestones and states. Commit discussions and issue note resolution now persist across requests. [#183](https://github.com/git-rust/git-crab/pull/183) · [#202](https://github.com/git-rust/git-crab/pull/202) · [#203](https://github.com/git-rust/git-crab/pull/203)
- **Repositories and wikis.** Comparisons accept unique abbreviated revisions. README links follow the selected revision. Wiki attachments, heading links and page navigation work across more paths, including pages pushed over Git. [#99](https://github.com/git-rust/git-crab/pull/99) · [#182](https://github.com/git-rust/git-crab/pull/182) · [#203](https://github.com/git-rust/git-crab/pull/203)
- **CI/CD and project access.** Jobs sharing a resource group wait their turn. Retrying a pipeline preserves manual gates. Group invitations now account for membership, access limits and expiry. [#203](https://github.com/git-rust/git-crab/pull/203)
- **Sign-in and regression tests.** Changing the language on a signed-out form no longer repeats the submission. New GraphQL tests cover artifact deletion during role changes, rollback on partial failure, deployment history and access revocation. [#100](https://github.com/git-rust/git-crab/pull/100) · [#101](https://github.com/git-rust/git-crab/pull/101) · [#102](https://github.com/git-rust/git-crab/pull/102) · [#204](https://github.com/git-rust/git-crab/pull/204) · [#205](https://github.com/git-rust/git-crab/pull/205)

Thanks to [@Favisya](https://github.com/Favisya) for the wiki and language selector fixes and for the artifact and deployment test suites.

[Verify downloads](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.3/docs/releasing.md#verify-a-download) · [Linux](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.3/docs/linux.md) · [Docker Compose](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.3/deploy/dockerhub.md#choose-a-published-alpha) · [Compatibility](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.3/docs/compatibility.md) · [Full diff](https://github.com/git-rust/git-crab/compare/v0.1.0-alpha.2...v0.1.0-alpha.3)

## 0.1.0-alpha.2

GitCrab can now plan a GitLab CE import, resume an interrupted run and check the result against the original snapshot. Use a separate test instance with disposable data. Keep production traffic on the existing server.

**Upgrading from alpha.1 applies two database migrations.** Migration 0302 adds run and checkpoint tables. Migration 0303 records account restrictions. Stop writes and [verify an offline backup](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/docs/operations.md#backup-and-restore) before upgrading. For recovery, restore the matching database and repositories to fresh volumes with the previous version. Include external registry data if used.

### What changed

- **Plan and check a migration.** `plan-migration` records the inputs and dependencies. `run-migration` resumes from checkpoints and verifies completed work. Use `audit-project-export --manifest` to reconcile records and `run-migration --verify-only` to check readiness for a rehearsal. [Migration guide](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/docs/migration.md#run-the-project-imports-together) · [#73](https://github.com/git-rust/git-crab/pull/73) · [#74](https://github.com/git-rust/git-crab/pull/74) · [#76](https://github.com/git-rust/git-crab/pull/76) · [#81](https://github.com/git-rust/git-crab/pull/81)
- **Preview imports and preserve attribution.** Previews leave the target schema, ID sequences and repositories unchanged. Use a matching schema and allow space for temporary copies. Importers validate the source instance consistently and preserve restricted authors without granting access. [#75](https://github.com/git-rust/git-crab/pull/75) · [#79](https://github.com/git-rust/git-crab/pull/79) · [#80](https://github.com/git-rust/git-crab/pull/80)
- **Rehearse recovery.** Both Linux builds exercise an upgrade from alpha.1 and independent recovery on fresh volumes, including an external container registry and a restart after interruption. [Rehearsal instructions](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/docs/operations.md#run-the-packaged-upgrade-rehearsal) · [#78](https://github.com/git-rust/git-crab/pull/78)
- **Run the CE comparison tools.** The reference lab now separates the Puma and NGINX ports. The optional [compatibility helpers](https://github.com/git-rust/git-crab-compat) moved to a submodule. Run `git submodule update --init tools/ce` before using them. GitCrab builds and runs without the submodule. [#72](https://github.com/git-rust/git-crab/pull/72) · [#77](https://github.com/git-rust/git-crab/pull/77)
- **Quality and documentation.** Updated dependencies, improved request validation, added CodeQL quality checks and Rust coverage reports, and added a [Russian README](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/README.ru.md) and screenshots. [#91](https://github.com/git-rust/git-crab/pull/91) · [#92](https://github.com/git-rust/git-crab/pull/92)

### Thanks

Special thanks to [@Favisya](https://github.com/Favisya) for making imports resumable, building the migration planning and audit tools, protecting access when importing restricted accounts, and writing the Russian README with screenshots.

[Verify downloads](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/docs/releasing.md#verify-a-download) · [Linux](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/docs/linux.md) · [Docker Compose](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/deploy/dockerhub.md#choose-a-published-alpha) · [Compatibility](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.2/docs/compatibility.md) · [Full diff](https://github.com/git-rust/git-crab/compare/v0.1.0-alpha.1...v0.1.0-alpha.2)

## 0.1.0-alpha.1

First alpha for isolated evaluation of a single-node Git server. Start with an empty PostgreSQL 17 database and disposable repositories.

- Run Git over HTTP or SSH, manage projects and groups, and try issues, merge requests and a subset of CI/CD.
- Choose a [Linux archive](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.1/docs/linux.md) or [Docker Compose](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.1/deploy/dockerhub.md) on amd64 or arm64. The embedded UI covers a subset of CE pages. The separate CE web adapter stays in the image.
- [Verify](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.1/docs/releasing.md#verify-a-download) the archives, SPDX inventories, checksums and signed provenance. Pin Compose to an index digest below.

GitLab FOSS CE 19.6.2 is the comparison target. Browser, permissions, Runner, import and recovery coverage remains partial. Keep production traffic on the existing server. Follow the [compatibility checklist](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.1/docs/compatibility.md), [upgrade and restore rehearsal](https://github.com/git-rust/git-crab/issues/41) and [migration decision](https://github.com/git-rust/git-crab/issues/55). Before upgrading, restore a backup to fresh volumes and check access and repository contents. Recover the previous application together with its matching database and files.

Maintainer and contributor — [Paul (@Ruthercode)](https://github.com/Ruthercode). See the [commit history](https://github.com/git-rust/git-crab/commits/v0.1.0-alpha.1/) and [upstream credits](https://github.com/git-rust/git-crab/blob/v0.1.0-alpha.1/docs/upstream.md).
