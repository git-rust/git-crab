# Rehearse a migration from GitLab CE

**Keep production traffic on GitLab CE.** GitCrab uses its own schema. A CE database cannot replace the GitCrab database directly. The importers cover selected data types, and a successful import alone does not establish compatibility or safe rollback.

Start [GitLab FOSS CE 19.6.2](upstream.md) and GitCrab with separate databases, repositories, signing material and synthetic data. Initialize the [GitCrab target](operations.md#database-requirements) in a new database with an empty `public` schema. Use the same project structure, roles and workloads on both systems. Work in a private directory outside the checkout, set `umask 077` and use absolute paths to the checkout's `scripts/` directory if needed. Keep exports, credentials, encryption keys and logs outside version control.

The examples use the installed `gitcrab` command. For a [local build](../CONTRIBUTING.md), substitute `target/debug/forge-server`. Set `DATABASE_URL` to the **target** PostgreSQL instance. The PostgreSQL services `ce_snapshot` and `ce_registry_snapshot` refer to separate, read-only connections to CE snapshots. Replace sample project `42`, instance `ce-lab`, owner `alice`, repository `demo` and branch `main` with your identifiers. Run `gitcrab --help` and the relevant subcommand's `--help` to check the options for your build.

## Capture a consistent source

Record the fixture and instance IDs, CE edition, version, image digest, both build revisions, enabled features and the time you stopped writes. Record each store's source, volume, capture method and checksum. Use references to private storage for configuration, certificates and keys. Include external buckets and their metadata in the same snapshot.

| Source | Verify before and after transfer |
| --- | --- |
| PostgreSQL | Accounts, group ancestry, project paths, redirects, global IDs, project-local IIDs, direct and inherited permissions, role expirations and revocations |
| Gitaly and object pools | Storage, `disk_path`, repository type, pool dependencies, object integrity, branch and tag OIDs, HEAD, wikis, snippets, forks and merge request history |
| LFS, uploads and packages | Ownership, versions, names, sizes, checksums and downloads by users with and without access |
| OCI Registry | Registry database, blobs, tags, manifests, credentials and actual layer downloads |
| CI/CD | Pipeline and job graph, owners, schedules, retention, artifacts, traces, queued jobs and external effects |
| Credentials | Owner, scope, expiration, safe identifier, public fingerprint, storage format, replacement plan and access checks |

Use `gitlab-backup create` on the disposable CE instance. Read `backup_information.yml`, check the PostgreSQL dump and Gitaly manifests and verify the project bundles with Git. Run `git fsck --strict` on a bare clone. Test a wrong CE version, a missing required store and an altered checksum before connecting to the target database. Stop if any of those inputs pass.

Rehearse the [CE restore procedure](https://gitlab.com/gitlab-org/gitlab/-/blob/v19.6.2-ee/doc/administration/backup_restore/restore_gitlab.md) on a separate matching CE instance. Transfer the CE secrets through a private channel. Stop Puma and Sidekiq on the restore target before `gitlab-backup restore`. Verify database extension ownership and availability, including `pg_trgm`, `btree_gist` and `amcheck`. Compare the sign-in page, REST responses, authenticated Git reads, `git lfs pull` and package and attachment downloads against the source. Rehearse [GitCrab backup and restore](operations.md#backup-and-restore) separately.

### Registry metadata

Determine whether the Registry stores metadata in PostgreSQL. If so, capture that database at the same write boundary as its files. A CE archive can include blobs while omitting the Registry database. For a separate database dump, use the configured read-only service.

```sh
umask 077
PGSERVICE=ce_registry_snapshot pg_dump --format=custom --no-owner --no-acl \
  --file=registry-metadata.pgdump
```

For a layout with Registry files in `registry.tar.gz` inside the CE archive, set `CE_VERSION`, `CE_ARCHIVE`, `REGISTRY_DUMP`, `CE_ARCHIVE_SHA256` and `REGISTRY_DUMP_SHA256` from the trusted manifest. Run the following read-only check in a separate Bash process. Require exit code zero.

```bash
set -euo pipefail

check_sha256() {
  local sum
  sum=$(sha256sum < "$1") || return 1
  if [[ ${sum%% *} != "$2" ]]; then
    printf '%s\n' 'Required file checksum mismatch' >&2
    return 1
  fi
}

check_sha256 "${CE_ARCHIVE:?}" "${CE_ARCHIVE_SHA256:?}"
archive_version=$(tar -xOf "$CE_ARCHIVE" backup_information.yml |
  awk '$1 == ":gitlab_version:" && NF == 2 { print $2 }')
if [[ $archive_version != "${CE_VERSION:?}" ]]; then
  printf '%s\n' 'CE version differs from the manifest' >&2
  exit 1
fi
# This layout stores the Registry files in the CE archive.
if ! tar -tf "$CE_ARCHIVE" registry.tar.gz >/dev/null 2>&1; then
  printf '%s\n' 'Missing registry.tar.gz in the CE archive' >&2
  exit 1
fi
check_sha256 "${REGISTRY_DUMP:?}" "${REGISTRY_DUMP_SHA256:?}"
```

If the Registry uses external object storage, verify a separate bucket snapshot against the manifest. Check the write boundary, configuration and encryption material independently.

### Check the snapshot and write a manifest

`plan-migration` checks the frozen snapshot before anything touches the target. It reads local files, needs no `DATABASE_URL` and keeps only the output files you name. Repository checks use temporary Git directories. Describe the snapshot in `capture.json` and place the captured files next to it or below that directory.

```json
{
  "format_version": 1,
  "source_instance": "ce-lab",
  "edition": "ce",
  "version": "19.6.2",
  "revision": "0123abcd",
  "schema_version": "20261112221109",
  "freeze": {"started_at": "2026-12-01T10:00:00Z", "ended_at": "2026-12-01T11:00:00Z"},
  "features": ["container_registry", "lfs"],
  "stores": [
    {
      "kind": "postgresql", "location": "db-1", "state": "captured",
      "captured_at": "2026-12-01T10:30:00Z",
      "files": [{"path": "db/ce.sql.gz", "size": 1024, "sha256": "..."}]
    },
    {"kind": "redis", "location": "redis-1", "state": "empty"}
  ],
  "keys": [{"name": "db_key_base", "reference": "vault:ce-lab/db_key_base"}]
}
```

Declare all twelve stores: `postgresql`, `gitaly`, `object_pools`, `lfs`, `uploads`, `packages`, `ci_artifacts`, `ci_traces`, `secure_files`, `redis`, `registry_metadata` and `registry_blobs`. Use `empty` for a store you checked, `disabled` for a feature that is off and `not_captured` if you do not know. Use opaque location IDs and keep real addresses in your notes. Record where a key is kept with `vault:`, `file:`, `env:` or `op:`. Never put its value into the file.

List namespaces and projects from the same database snapshot in `inventory.ndjson`, one object per line.

```json
{"kind":"namespace","id":1,"type":"user","path":"alice","owner_id":9}
{"kind":"project","id":42,"path":"alice/Demo.js","target_path":"alice/demo-js","namespace_id":1,"repository_bytes":1000,"relations":{"issues":{"records":12,"identities_sha256":"..."}},"records":{"lfs_objects":3,"wiki":1,"project_hooks":2},"stores":{"lfs":{"objects":3,"bytes":4096}}}
```

Put types with comparable identities under `relations`, and counts of all other types under `records`. Set `forked_from` to the source ID of the parent project. GitCrab accepts lowercase paths without dots in project names. Set `target_path` where the target path has to differ. Subgroups and projects follow a renamed namespace, and an explicit `target_path` must stay directly below the target of its namespace. Only projects and top-level groups can get a new name independently. For a personal namespace, set `owner_id` and use the local username as its target. For example, map `alice.dev` to `alice` in the account import and set `target_path` to `alice` in the inventory.

`accepted` under a relation can list `skipped` and `unsupported` records only. For `lfs_objects`, `uploads`, `generic_packages`, `npm_packages`, `secure_files` and `container_repositories`, state under `stores` how many objects the project keeps in `lfs`, `uploads`, `packages`, `secure_files` or `registry_blobs`. Fewer objects than records, or objects without records, block the plan.

```sh
umask 077
gitcrab plan-migration --capture snapshot/capture.json --inventory snapshot/inventory.ndjson \
  --output migration-manifest.json --details plan-details.json
```

The summary on standard output holds counts, sizes and digests without names or paths. A blocked plan exits nonzero, writes no manifest and names the corrective action.

```json
{
  "status": "blocked",
  "findings": [{
    "severity": "blocked",
    "code": "required_store_not_captured",
    "count": 1,
    "action": "Capture the store within the write freeze and list its files"
  }]
}
```

If any project reports `records.pipelines` greater than zero, the summary sets `status` to `needs_action` unless the plan is blocked. Its `required_preflights` array lists `ci_history_preflight_required` with the project and pipeline totals. The private `--details` file lists each affected project and its pipeline count.

In the manifest, `support.pipelines` remains `supported` because GitCrab has a CI history importer. Run [`import-ci-history --preflight`](#import-ci-history) against the prepared target with each project's export and staged files. This check requires no `--accept-finding`.

`--details` lists the affected paths and IDs and the largest files and projects. `staging_bytes` adds the snapshot, one unpacked copy of all project data and a second copy of the largest project. The same input always produces the same manifest. A manifest above 4 MiB blocks the plan, because the later commands reject it. Record `manifest_sha256` when you approve it. The [JSON schema](schemas/migration-manifest-v1.schema.json) describes the format.

The command trusts the declared versions, times and counts. It verifies file sizes and digests, and it does not read inside the archives. Compare the inventory with the source database before you approve the manifest.

## Map identities before importing related data

Maintain one mapping per `(source_instance, source_type, source_id)`. Record the target ID from the API. For issues and merge requests, also record the source and target project IDs and IIDs. Keep current and previous paths, group ancestry, membership scopes, role levels and expiration dates. Give each source instance a distinct namespace root.

1. Export accounts with [export-accounts.sql](../scripts/export-accounts.sql). Use `import-accounts --source-instance ce-lab` with the resulting NDJSON. Map known accounts with `--existing`. Check how it treats [restricted accounts](#restricted-accounts). Prepare `users.tsv` with one numeric source user ID and one existing GitCrab username per row, separated by a tab.
2. Choose a local owner. Use `import-groups` with the extracted `tree/groups` directory, `--source-root` and `--users`. Import the repositories, then apply direct project roles with `import-project-members`. Both membership importers preserve an eligible Guest at level 10 with its original expiration date. A Guest can see private project metadata but cannot read its repository. Replaying a recorded grant leaves a local revocation in place. Check [membership behavior](../tests/import_members.py) after an interrupted import, a replay and a local revocation.
3. Use [export-project-identities.sql](../scripts/export-project-identities.sql) and `prepare-export-relation` to recover IDs missing from portable exports of labels, milestones, issues and merge requests. Require an unambiguous match from the same snapshot. Import dependencies before references. Use `audit-project-export` to compare counts with surviving import records. List missing and unsupported objects separately. Before switching, run the [strict check](#check-that-nothing-was-lost).
4. Verify old and new URLs and Git refs after any transfer through `PUT /api/v4/projects/:id/transfer`. Check group redirects separately. Numeric IDs can already belong to unrelated target projects. Update clients to use the map unless you preserve the source IDs.

### Restricted accounts

`import-accounts` keeps the authors of old issues, comments and pipelines without giving them access.

| Account in the snapshot | Result on the target |
| --- | --- |
| Active user | New account without credentials |
| Active user listed in `--existing` | The named local account |
| Active external user | As above, with the external flag |
| Blocked, banned or deactivated user, bot, service account or the ghost user | Blocked account with a display name only |
| Restricted account whose name GitCrab does not accept, such as `GitLab-Security-Bot` | Reported by ID and left out |
| Restricted account with the name of a local account | The import stops |

List a restricted author in `--existing` to choose another name. The import creates that name as a blocked account or uses a local account that is already blocked. It refuses an active one. Accounts are matched by source instance and ID, never by email.

The printed mapping contains restricted authors, so the same `users.tsv` works for issues and merge requests. The member importers leave them out. The group, SSH key and deploy key importers refuse them as owners, also when an imported deploy key is added to another project. Transfer personal projects of restricted users before the freeze, because `run-migration` refuses such an owner.

Repeat the account import from the final snapshot. It blocks each local account whose source account became restricted, ends its browser sessions and stops if the account is an administrator. It never unblocks an account. An administrator does that on the target. The summary counts an account as `kept restricted` when the snapshot calls it active but an earlier import restricted it, whether or not an administrator has unblocked it since.

Several source instances can share one local account through `--existing`. If one of them restricts the account, it receives no new memberships, SSH keys or deploy keys from any of them. Its imported records keep their author.

A local block also prevents new group and project memberships, imported SSH or deploy keys, and ownership of a group or a personal repository. The account mapping remains available to attribute historical merge requests and notes. A source rename keeps the same target username. An email collision stops provisioning, including a match with another user's verified secondary address. Resolve the collision by reviewing the source instance, source user ID and target account before explicitly mapping them.

For a local rehearsal with synthetic identities, select the built server in `FORGE_BIN` and run the following commands. The tests create temporary PostgreSQL instances and use disposable credentials. The account and SSH checks repeat after restoring to fresh storage.

```sh
python3 tests/import_accounts.py --synthetic
python3 tests/import_ssh_keys.py --synthetic
cargo test --locked --test server -- --ignored restricted_accounts::
```

### Account profile example

Start with the active synthetic account `profile-a` on GitLab FOSS CE 19.6.2 and a fresh GitCrab target. Configure the libpq service `ce_snapshot` for the source and `DATABASE_URL` for the separate target. In a private working directory, set `SCRIPTS` to the absolute path of the checkout’s `scripts` directory. Run the import twice and compare the mappings.

```sh
set -eu
umask 077
psql service=ce_snapshot -XAtq -v username=profile-a -f "$SCRIPTS/export-accounts.sql" > accounts.ndjson
test -s accounts.ndjson
gitcrab import-accounts --source-instance ce-lab --source accounts.ndjson > users.tsv
gitcrab import-accounts --source-instance ce-lab --source accounts.ndjson > replay.tsv
cmp users.tsv replay.tsv
```

Profile data can identify users. Protect the snapshot and mapping files. The exporter includes saved pronunciation, LinkedIn, Twitter, Discord, Bluesky, Mastodon, GitHub and ORCID values and omits these optional keys when empty. It exports a saved editor choice as `not_set`, `plain_text_editor` or `rich_text_editor` and omits `text_editor` for missing or unknown preferences. The importer validates these values when provisioning active accounts. Replaying a previous mapping preserves local edits, so repeating an old import cannot recover fields omitted from the original snapshot.

### Accounts and credentials

Passwords, second factors and tokens stay on the source. Go through this list for the rehearsal and repeat it after the cutover and after each restore. Record names, counts and results only.

| Credential | Action | Must work | Must fail |
| --- | --- | --- | --- |
| Password and MFA | Send each active user through a new password and a new second factor | Sign-in with both factors | Sign-in as a restricted author, sign-in without the second factor |
| SSH keys | Import the public keys and compare usage and expiry | Fetch with a valid key | Expired, signing-only and revoked keys, any key of a restricted author |
| Personal access tokens | Reissue with the same scopes and an expiry date | A call within the scope | A write with a read-only token, the old token |
| OAuth applications | Register again and replace the client ID and secret | A new consent | The old secret, a revoked grant |
| Deploy keys and tokens | Import the keys and issue new tokens | A fetch from the project | A push with a read-only key, another private project |
| Runners | Register again and remove the old registration | A job with matching tags | The old runner token |

- Export public SSH keys with [export-account-ssh-keys.sql](../scripts/export-account-ssh-keys.sql). Pass `-v username=alice` to both account and key export scripts to restrict the sample. Use `import-ssh-keys` with the same `--source-instance`. Compare owner, fingerprint, creation time, use and expiration. Verify that a [valid authentication key](../tests/import_ssh_keys.py) reads the expected refs and that signing-only, expired and revoked keys cannot authenticate. Repeat after restore.
- Reissue personal access tokens on the target. CE and GitCrab use different stored token representations. Test `api`, `read_api`, `read_repository` and `write_repository` over REST and Git HTTP as the same user. Check denied writes, expired credentials, revocations and access to unrelated private projects.
- Map project and group token bots, roles and scopes. Replace integration credentials. Test rotation and revocation and verify project and group deploy token access separately for Git and packages.
- Register a new OAuth client, update the integration's client ID and secret and repeat consent. Check callback `state`, PKCE S256, single-use codes, restricted scopes, refresh and revocation.
- Drain active CI jobs or let the job tokens expire. Create a new runner with `POST /api/v4/user/runners` and register it in a separate configuration. Match tags, project scope and `run_untagged`. Test `POST /api/v4/runners/verify` with old, new and revoked credentials. Confirm the official Runner checks out the expected commit and produces the expected trace.

### Preserve public user IDs on an offline target

For a dedicated target that needs the same numeric user URLs, run
`gitcrab import-accounts --source-instance ce-lab --source accounts.ndjson --preserve-source-user-ids`.
Use the same option on every retry. By default GitCrab allocates local numbers and records a source mapping.

Stop GitCrab and its workers before using this option. It requires the exclusive maintenance lease and blocks account writes during the transaction. It preserves the source number for new users and restricted authors. Every prior or explicit mapping must already have the requested number.
Choose a valid local name with `--existing` for restricted authors without a usable name.
A collision, a mismatched mapping or an exhausted sequence stops the entire import before it emits a mapping.
Existing accounts keep their numbers. The next local allocation stays above the highest stored user ID.
This option affects the standalone account conversion command only. Direct database exchange still requires compatible schemas.

## Preview without changing the target

Commands with `--dry-run` or `--verify-target`, `audit-project-export` and `check-lfs` never create or upgrade the target schema. They require a database at exactly the schema version of the GitCrab build you run and stop with an explanation otherwise.

| Target | What to do before a preview |
| --- | --- |
| Empty database | Create the target owner with `gitcrab create-user` or restore a backup from the same build |
| GitCrab database from before migration 401 | Keep it with its original release and backups. Use a fresh target and separate repository storage |
| Compatible history starting at 401 with pending migrations | Back up the target and start the current build on an isolated copy before previewing it |
| Newer schema or a different migration checksum | Run the GitCrab version that applied it |

A preview leaves rows, ID sequences, Git refs and the repository storage unchanged when it succeeds, fails or gets killed. It copies repositories into `TMPDIR`, which needs enough free space and must be outside the source and target storage. A killed preview can leave a `forge-preview-*` directory there. Remove it by hand.

A merge request preview locks the review and comment tables until it finishes, so comments on a running server wait for it. Preview large imports with GitCrab offline.

For `import-repository --dry-run`, grant the preview role `SELECT` on `namespaces`, `projects`, `public.forge_projects` and `_sqlx_migrations`. To preserve project IDs with `--preserve-source-instance` and `--preserve-source-project-id`, also grant `SELECT` on `gitlab_repository_import_projects`. The preview checks this table for existing ID reservations.

## Preserve group IDs during a direct import

By default `import-groups` assigns local namespace IDs. To keep every source group ID, stop GitCrab and add `--preserve-source-group-ids --source-instance ce-lab` to the direct import. Use a stable label for the frozen source and retry with the same options. Record the source label and the ID map separately. This option does not change `run-migration` or assign personal namespace IDs.

Rehearse on a clean target after importing accounts. Personal namespaces and groups share the same ID space. An occupied ID, a prior import of a source ID or an ID that leaves no room for the next allocation stops the entire tree. Do not renumber a personal namespace or overwrite a remapped import. Use the normal mapping mode if the ranges overlap.

A retry verifies the tree receipt, owner access, paths and IDs, even without `--users`. The fingerprint includes the source label and the destination parent ID for a nested import. If that parent was renamed, pass its current path to `--parent`. Moving the tree to another parent invalidates the receipt. A successful retry also advances a lagging namespace sequence past the highest occupied ID. The receipt is removed if the group is deleted, so it cannot reserve a deleted ID. Keep the target offline through verification and use a clean target after deletion or conflicting receipts.

## Import a repository

Use a trusted `project.bundle` or a self-contained local bare copy. Create the owner with `gitcrab create-user alice` if needed. Store the returned credential securely. Keep GitCrab offline during writes to the target and leave PostgreSQL running.

Decide which options to apply **before** planning. Use the same identity and protection options for the plan, import and target verification.

- To preserve project ID `42`, add `--preserve-source-instance ce-lab --preserve-source-project-id 42`. Check `project_id` and `source_instance` in the plan. A conflicting ID or path stops the import. Use a clean target to rehearse ID preservation if you already imported the project with a different ID.
- For protected refs, add `--source-project 42` with `--protected-branches` and/or `--protected-tags` pointing to the relevant exports. Resolve unsupported exceptions before continuing. For deploy keys, prepare the role-only file below first.

```sh
gitcrab import-repository \
  --owner alice --name demo --source /path/to/project.bundle \
  --default-branch main --repos ./repositories --dry-run > import-plan.json
```

Compare `project`, `default_branch` and `refs` with the CE project. A new project should report `"action":"create"`. Use `jq` to carry the reviewed fingerprint into both commands.

```sh
snapshot=$(jq -er '.snapshot_sha256' import-plan.json) &&
  gitcrab import-repository \
    --owner alice --name demo --source /path/to/project.bundle \
    --default-branch main --repos ./repositories --expect-snapshot "$snapshot"
```

```sh
gitcrab import-repository \
  --owner alice --name demo --repos ./repositories \
  --verify-target --expect-snapshot "$snapshot"
```

Require `"action":"verified"`. This checks the branch and tag OIDs, Git HEAD, the database default branch and Git object integrity under the repository lock. Reuse the same snapshot to resume interrupted imports. Import related repositories with `import-wiki`, `import-snippet` and `import-forks` where applicable.

Keep the target private until you finish importing access controls and CI history. Then compare visibility and apply the appropriate value through `PUT /api/v4/projects/:id`. Test numeric and path URLs, authenticated and anonymous clones and allowed and denied pushes.

### Deploy keys and protected branches

CE project exports can omit deploy-key grants. If a branch has these grants, export the full rules from the same CE database snapshot. Use `protected-branches-roles.ndjson` for `--protected-branches` in all three repository commands above.

```sh
PGSERVICE=ce_snapshot psql -XqAt -v project_id=42 \
  -f scripts/export-project-protected-branches.sql > protected-branches-full.ndjson
jq -c '.push_access_levels |= map(select(.deploy_key_id == null))' \
  protected-branches-full.ndjson > protected-branches-roles.ndjson
```

After importing accounts and the project, import the per-project public key associations, owners, fingerprints, expiration and `can_push` settings.

```sh
PGSERVICE=ce_snapshot psql -XqAt -v project_id=42 \
  -f scripts/export-project-deploy-keys.sql > deploy-keys.ndjson
gitcrab import-deploy-keys \
  --owner alice --name demo --source-project 42 \
  --source-instance ce-lab --source deploy-keys.ndjson
```

Record source and local key IDs. Inspect `matched`, `removed` and `locally_modified` on replay. For branches with deploy-key grants, apply the full policy offline. GitCrab checks the base rules and requires each mapped key to hold a writable grant on this project.

```sh
gitcrab import-protected-branches \
  --owner alice --name demo --repos ./repositories \
  --source-project 42 --source-instance ce-lab \
  --source protected-branches-full.ndjson
```

Repeat with `--verify-target`. Recheck grants after restore using a build that supports `import-protected-branches`. Test a shared key across projects, including a read-only grant, a protected branch, a forbidden push and a revoked grant. Confirm that replay preserves local edits and revocations.

## Move files and project policies

Use the same source snapshot for Git refs, `lfs.tar.gz`, `uploads.tar.gz` and `packages.tar.gz`. Verify the repository fingerprint before moving files. Record the owner, size and SHA-256 of each source file. Compare downloaded bytes as an authorized member and confirm denial for an outsider. Repeat imports and confirm that changed files cannot overwrite verified content.

### Git LFS

A Git bundle omits the LFS policy. Save the group settings and the owner's full `GET /api/v4/projects/:id` response. A simple project listing omits the flag. Apply the settings from the extracted project export and the same API snapshot.

```sh
gitcrab import-project-policies --owner alice --name demo \
  --source-project 42 --source ./tree/project --project-api ./project.json
```

Check `fields.lfs_enabled` for a boolean source value and `matched` status. The full REST snapshot pins the effective value as a project override. It cannot distinguish an inherited result from an explicit setting. Without a project override, check the group default. Stop on a missing setting, conflicting import record or changed target value.

For `import-lfs` with the default client layout, store the object at `<first two hex digits>/<next two>/<full SHA-256>`. Shared GitLab storage uses the remaining digits as the filename. Select `--layout gitlab` and pass a project-scoped TSV from [export-lfs-manifest.sql](../scripts/export-lfs-manifest.sql) via `--manifest`. Run `check-lfs` against reachable pointers. Check [LFS transfers](../tests/server/lfs_policy.rs) as an owner, a Reporter and an outsider, including previously issued object URLs after disabling LFS or revoking access.

### Prepare a checkpoint of project files

[prepare_migration_files.py](../scripts/prepare_migration_files.py) converts local exports into the input layout for `run-migration`. Run it against a frozen, disposable CE snapshot. It needs no credentials or network access. Allow room for a second copy of the listed files. Use the SHA-256 of the capture approved at the freeze.

List `inventory.ndjson` and each `project-files/ID/metadata.json` in the PostgreSQL store of the original `capture.json`. Include every project, even one with no files. The metadata is a JSON object with `source_instance`, `project_id`, project `visibility`, optional `package_registry_access_level` and the following fields. Collect every page from the same frozen source. Use empty arrays for absent types.

| Field | Local export | Captured file under `project-files/ID/` |
| --- | --- | --- |
| `uploads` | Upload rows with the original URL secret, filename, ID, upload time and `uploaded_by` ID or user object | `uploads/UPLOAD_ID.bin` in the uploads store |
| `secure_files` | Secure-file API rows with checksum and algorithm | Authenticated downloads in `secure_files/FILE_ID.bin` in the secure-files store |
| `packages` | All package types and versions with their `files` arrays. Include Terraform modules separately if the default listing omits them. Preserve the registry `path` for nested Generic files. | `packages/FILE_ID.bin` in the packages store |
| `npm` | Object keyed by exact npm name, including the scope, with the registry's `versions` and `dist-tags` | The same package file downloads |

Keep all other project inputs in their ordinary coordinator locations. Use one opaque location per storage backend. Put counts of uploads, secure files and package versions in the project inventory and check the object totals and bytes per store. The [synthetic fixture](../scripts/test_prepare_migration_files.py) shows the shape of the input.

```sh
umask 077
python3 scripts/prepare_migration_files.py --capture frozen/capture.json \
  --approved-sha256 "$FROZEN_CAPTURE_SHA256" --output prepared --report file-report.json
gitcrab plan-migration --capture prepared/capture.json --inventory prepared/inventory.ndjson \
  --output migration-manifest.json --details plan-details.json
```

Preparation verifies the captured bytes and writes a new private directory only on success. Each `file-inventory.json` binds source project, record ID, type, visibility, owner when available, size, digest and storage location to that checkpoint. The report lists counts and bytes per package family. Installed Maven, NuGet, PyPI, Helm, Terraform and unrecognized families block preparation. The original snapshot stays unchanged. Resolve each blocker before retrying with a new report name.

For uploads, keep the frozen source directory private (0700) and each original `project-files/ID/metadata.json` private (0600). The helper writes attachment bytes to `projects/ID/uploads/UPLOAD_ID/filename` and puts the SHA-256 of that project's frozen metadata in each `uploads.ndjson` row as `source_metadata_sha256`. This keeps the URL secret out of the generated upload paths and metadata. Treat the entire snapshot as confidential. Other exported content such as issue text can still contain links.

When importing or resuming a prepared snapshot with uploads, add `--upload-metadata-root "$(realpath frozen)"` to `run-migration`. Use a resolved absolute path to the read-only frozen source, separate from the prepared snapshot. The coordinator checks the metadata digest before opening the target database. The importer rechecks it and matches the project, upload IDs and filenames to recover the original links in memory. Missing, linked or changed metadata blocks the import. Keep the source available for reimports. Planning, `--verify-only`, backup and restore do not need that directory.

Use `prepared` as the coordinator snapshot. After import, run `--verify-only` with the approved manifest and each accepted finding. Recheck old numeric upload links, both project paths after a rename, secure downloads, Generic file IDs and npm versions and tags using the protocol clients. Remove a member in the disposable rehearsal and confirm those reads fail for that member. Keep credentials, raw snapshots, reports and file inventories out of version control.

### Uploads and secure files

To import prepared uploads directly, pass both the generated upload metadata and the frozen root.

```sh
gitcrab import-uploads --owner alice --name demo --source-project 42 \
  --source prepared/projects/42/uploads --metadata prepared/projects/42/uploads.ndjson \
  --upload-metadata-root "$(realpath frozen)" --users users.tsv
```

For a legacy CE export, omit `--upload-metadata-root` and supply the extracted `uploads/` directory with paths `<secret from original URL>/<filename>`. To preserve upload IDs, add `--source-project 42 --metadata uploads.ndjson --users users.tsv`. Record `project_id`, `id`, `secret`, `filename`, `sha256`, `created_at` and `uploaded_by`. Use `GET /api/v4/projects/:id/uploads` and the original bytes. Stop on ID collisions. Check the original `/-/project/<id>/uploads/…` URLs as well as path-based URLs. Original numeric links also depend on the project ID.

For secure files, put the array from `GET /api/v4/projects/:id/secure_files` in the `secure_files` field of a JSON manifest with `source_instance` and `project_id`. Save each authenticated download as `<id>.bin` in a private directory.

```sh
gitcrab import-secure-files \
  --owner alice --name demo --source-instance ce-lab --source-project 42 \
  --source secure-files.json --files ./secure --repos ./repositories
```

Verify the original IDs and file hashes through the API. GitCrab encrypts the stored bytes. Ensure a repeat import respects local deletions.

### Generic and npm packages

Use `import-generic-packages` for the project registry NDJSON and a directory of `<source file ID>.bin` files. For npm, combine the project package list, package file records and npm metadata from one snapshot. Use one NDJSON row per `default` version.

- Include `project_id`, `id`, `creator_id`, `name`, `version`, `package_type`, `status`, `created_at`, `last_downloaded_at`, `files` and `npm`. Put the entry from `versions` in `npm.manifest` and the REST tags pointing to that version in `npm.tags`.
- Include one nonempty tarball up to 16 MiB in `files`. Record `id`, `package_id`, `path`, `file_name`, `created_at`, `size`, `file_sha256` and any available `file_sha1`. Both `path` and `file_name` must equal `<name>-<version>.tgz`. Store its bytes as `<file ID>.bin`.
- Verify `dist.shasum` and any `dist.integrity` before filling a null CE `file_sha256` with the SHA-256 of the downloaded bytes. Map creators in `users.tsv`.

```sh
gitcrab import-npm-packages \
  --owner alice --name demo --repos ./repositories \
  --source-project 42 --source-instance ce-lab --source ./npm.ndjson \
  --users ./users.tsv --files ./npm-files
```

Review the ID mappings and repeat the command. Expect `"action":"unchanged"` for each version. Verify versions, tag assignments and tarball checksums through the project's npm API.

### Container Registry

Export the project inventory from the **Rails database**. The Distribution metadata database uses a separate set of IDs. A portable project export can include the cleanup policy but omits `container_repositories`.

```sh
PGSERVICE=ce_snapshot PGOPTIONS='-c default_transaction_read_only=on -c timezone=UTC' \
  psql -XqAt -v ON_ERROR_STOP=1 -v source_project=42 > registry-repositories.ndjson <<'SQL'
SELECT jsonb_build_object(
    'project_id', project_id,
    'id', id,
    'name', name,
    'created_at', created_at AT TIME ZONE 'UTC'
)
FROM container_repositories
WHERE project_id = :'source_project'::bigint
ORDER BY id;
SQL
```

An empty `name` means the base repository. Nested repositories use relative names such as `tools/cache`. Confirm the source project ID and path against the migration plan.

```sh
gitcrab import-project-policies \
  --owner alice --name demo --source-project 42 --source ./tree/project \
  --registry-repositories ./registry-repositories.ndjson --dry-run
```

Review `source`, `matched` and `inserted` under `registry_repositories`. Repeat without `--dry-run`. GitCrab preserves IDs and creation times. A conflicting ID, relative name or timestamp aborts the transaction.

To retain a **disabled** cleanup policy, provide `container_expiration_policy.ndjson` from the project export or the full project response via `--project-api`. If you supply both, the project ID and policy must agree.

```sh
gitcrab import-project-policies \
  --owner alice --name demo --source-project 42 --source ./tree/project \
  --retain-disabled-container-expiration-policy --dry-run
```

Check `container_expiration_policy.status` before removing `--dry-run`. Only `enabled: false` is supported. The target keeps `next_run_at` as historical metadata. Compare `container_registry_access_level` from `project_feature.ndjson` or the API response against effective member and nonmember permissions. Investigate `local_value_changed` on replay before continuing.

Restore the external Registry's blobs and metadata database separately. GitCrab issues authorization tokens for the Registry. Verify the signing certificate, repository and tag lists and download manifests, configurations and layers by both tag and digest. Test an owner, a read-only Reporter, an outsider and an anonymous client. A matching tag list alone cannot prove blob availability.

Use the [nested Registry restore rehearsal](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/registry-checkpoint.md) to check a moved tag, shared layers and a deleted manifest. Keep cleanup paused until the storage check and both isolated OCI client phases pass. The offline storage verdict alone leaves client verification outstanding.

## Import project records

### Direct project grant dates

For an eligible, mapped project member, supply an optional RFC 3339 `created_at` with an explicit time zone and up to microsecond precision. A new grant or a replacement for an expired grant keeps that instant. An undated grant uses the database statement time. REST reports milliseconds. Existing active access and its original creator and date remain unchanged.

The membership receipt records the supplied instant, including whether it was absent. Replay accepts equivalent time zones and leaves local edits and revocations in place. A changed, added or removed source date requires review. Receipts from before migration 0365 have no recorded date. Replay those with the original undated input. If the source contains an explicit date that was never recorded, compare the live grant and the frozen input before proceeding. Use a clean target to rebuild the original history. Strict audit reports any mismatch with a supplied date.

### Direct group grant dates

For an eligible mapped group member, import an optional RFC 3339 `created_at` with an explicit time zone and microsecond precision or less. A fresh grant or a replacement for expired local access uses the supplied instant, falling back to the database statement time for undated input. Import keeps existing active access and its local date. The receipt records the source instant separately. The local root owner retains the grant created during group setup.

`import-groups` accepts an equivalent instant in another time zone and preserves local edits and revocations during replay. It requires review if a source instant was added, removed or changed. Receipts from before migration 0366 have no group source timestamp. For those receipts compare any dated input against the frozen export and use a clean target to rebuild the original history. Never infer the source time from the local grant.

`run-migration` also compares approved group dates against receipts and live active grants. A conflicting local grant needs review. The locally provisioned root owner's date is exempt from the live comparison.

### Webhooks

Save one `GET /api/v4/projects/:id/hooks/:hook_id` response per NDJSON line. Prepare a private JSON array of `id`, `source_url`, `target_url` and any applicable `token` and `signing_token`. Obtain the secrets separately from the REST snapshot, which only records their presence. Use test receivers and keep delivery disabled during the import.

```sh
gitcrab import-project-webhooks \
  --owner alice --name demo --source-instance ce-lab --source-project 42 \
  --source hooks.ndjson < hook-map.json
```

GitCrab checks destination URLs against its network policy. Unsupported active settings stop the batch. Confirm that replay respects target edits and deletions.

### Issues and state changes

For individual issue notes, `import-issues` preserves an exported 40-digit hexadecimal `discussion_id` through the first reply. Notes without a source ID retain the local address. Older databases keep their existing URLs. If an earlier import omitted a supplied discussion ID from its receipt, replaying the source with that ID fails the receipt check. Use a fresh target to preserve those source addresses.

Use `import-issues` with NDJSON containing original issue IDs and `--users` for the author map. Review confidential issues separately before opting in with `--include-confidential`. CE exports can omit state event IDs and the originating merge request. Match each event to the same snapshot by issue, actor, state and timestamp. Supply an explicit ID map for ambiguous matches.

For `closed` and `reopened` events, include the original `id` and `issue_id` under `resource_state_events`. Include the original `source_commit` as a full 40-digit Git object ID for commit-driven closures and explicit `null` for manual events. GitCrab records the source's statement of origin. Verify reachability separately in the repository snapshot. Require `source_merge_request_id` to be explicit `null` and `close_after_error_tracking_resolve` and `close_auto_resolve_prometheus_alert` to be `false`. Leave unknown values unknown and review the skipped counts. Never fill these fields by inference. Replaying a verified export can add commit-driven closures to existing manual-only history while preserving local note removals.

REST uses local event IDs. Map old event URLs and check ordering for equal timestamps. Backfill requires that the existing event IDs still match the old receipt and that nobody added local events. Verify that a replay avoids duplicates.

Use the issue’s REST state events to verify the recorded `source_commit`. GitCrab shows `closed` in GraphQL activity for both manual and commit-driven closures. When imported state changes share a timestamp, work item discussions use the original event ID to order them. Check mixed pages of comments and state changes separately.

### Design annotations

Pass `--design-archive` to `import-issues` with the extracted project export directory. Keep `project.design.bundle`, `lfs-objects.json`, `lfs-objects/` and the issue rows from a single snapshot. Include each design author, commenter, editor and resolver in the user map. The map assigns authorship. Grant project access separately and verify a confidential issue with both an authorized reader and a Guest.

GitCrab validates image [DiffNotes](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/import_export/project/import_export.yml#L35-42) nested under `designs[].notes` against the design path, revision, Git parent and visible file. Check both the current and original positions after re-export. Replies must share the same two positions and resolution. Equal creation times within a thread require original note IDs. The target allocates local note and discussion IDs.

Import stops on internal or system notes, nested activity events, fractional coordinates, changed revisions or inconsistent replies. Keep these records for separate review. Export of annotated issues requires the design LFS objects, unlocked discussions, recorded original coordinates and a verified Git parent. Pins created before migration 0362 remain readable. Their original coordinates were never recorded, so they block portable export.

### Merge request descriptions

`import-merge-requests` preserves an explicit empty string. A missing or null description appears as JSON `null`. New receipts distinguish these cases, so changing an empty description to null or the reverse stops replay.

Older imports stored both cases as empty text. Replay keeps local edits and cannot recover that distinction. Compare the frozen export with the restored review using strict audit. If the null flag differs, use a fresh target to preserve the original description.

### Merge request discussion addresses

`import-merge-requests` preserves an individual note's 40-digit hexadecimal `discussion_id` through the first reply. Notes without a source ID keep their generated address. Within one merge request, each individual address must be unique and separate from any thread. Older databases keep their existing URLs. If an earlier receipt omitted a supplied discussion ID, replay with that ID fails the receipt check. Use a fresh target to preserve those source addresses.

### External merge request diffs

The [isolated external history check](../.github/workflows/ce-external-review.yml)
runs manually on `main`. It uses a separate CE 19.6.2 container with
external diffs on its local filesystem. Its two regular versions are
separate from the six-version branch deletion rehearsal. This check
does not exercise S3 or another remote object store.

The pinned Rails exporter reads both objects. The driver compares their
bytes, checksums, file slices and ordered commit lists with CE REST, SQL
and the Git proposals. The driver keeps the original Rails manifest read-only.
It checks each exported timestamp against REST and allows only the exact SQL
timestamp or its millisecond truncation. The import and strict audit use a
separate manifest with the full SQL timestamps and the original object
bytes. The driver verifies the converted and restored project as author,
reviewer and outsider, before and after each replay. A missing older
version, an absent object, a bad checksum and a same-length patch
substitution with a recomputed checksum must each fail strict
reconciliation. The original files stay inside the disposable lab.

Fetch the [CE helpers](../tests/compat/README.md#set-up-the-ce-helpers) and make the exporter available on the CE host. Freeze writes to the synthetic project. Capture `merge_requests.ndjson` and export the external versions from the same snapshot on CE, with read access to its database and diff storage. Use a new output directory.

```sh
FORGE_SOURCE_PROJECT_ID=42 FORGE_EXTERNAL_DIFF_DIR=/path/to/external-diffs \
  gitlab-rails runner /path/to/git-crab/tools/ce/migration/export-project-external-diffs.rb
```

Copy `external-diffs.ndjson` and all `external-diff-*.bin` files together. The exporter selects regular versions and excludes temporary merge heads. It accepts files up to 8 MiB, including existing empty objects. File slices must cover the object in order, without gaps or overlaps. A zero-length slice can share its offset with the next file. Missing objects, incomplete reads and inconsistent slices stop the export.

CE reads the object again to render individual patches. The exporter stops if an empty change or a plain ASCII hunk differs between reads. It skips this comparison for binary, collapsed, oversized or potentially transcoded patches. Discard any partial output and retry in a new directory.

Freeze the repositories, database and diff storage together. The exporter compares the ordered commit IDs returned by Gitaly with CE’s saved metadata. It also checks the number of stored rows and the cached count when present. Before importing, compare each list with an independent inventory from the frozen repositories. A complete set of version IDs alone cannot detect a missing commit.

Prepare the repositories and user map. For forked reviews, map source project IDs to GitCrab namespace/project paths in `projects.tsv`. The actor needs Owner access to the target and read access to the mapped sources.

```sh
gitcrab import-merge-requests \
  --owner alice --name demo --source-project 42 \
  --source ./merge_requests.ndjson --users ./users.tsv \
  --projects ./projects.tsv --actor alice --repos ./repositories \
  --external-diffs ./external-diffs/external-diffs.ndjson
```

For each review in the external manifest, the highest supplied version ID must match `latest_merge_request_diff_id` in the review export when present. Both preview and import check this before writing. Use the independent inventory and strict audit to detect missing older versions or a review omitted from the manifest.

Changed content or a conflicting version ID stops the import. Repeat with the same manifest and verify zero new versions. The versions API lists local pushes first, then imported versions by descending GitLab version ID. Compare commits, diffs and permissions at `/api/v4/projects/:id/merge_requests/:iid/versions/:version_id` using the mapped project ID.

For an open or closed same-project review, GitCrab checks supplied `inline_diff_ids` and `inline_diffs` against Git before import. Add `--inline-diffs` to require that history on every row. Import reviews with external versions in a separate batch. If a single review has both inline and external versions, keep it out of the migration until all versions can be reconciled together. Splitting one review across batches cannot establish complete history.

For strict reconciliation, pass the same `--external-diffs` manifest to `audit-project-export` outside the project NDJSON directory. The audit checks the imported version set, timestamps, SHA triples, commit order, metadata and patch bytes. Later local pushes cannot replace a missing source version. A missing manifest for a declared version and an incomplete archive both stop reconciliation.

For a mapped fork with inline versions, strict audit reports
`unsupported_fork_inline_history`. A valid manual closure on that review
gets the same reason. A conflicting event still makes the source unreadable.
Keep the history in the export and stop the migration for that review.

For a closed, unmerged review, supply the full ordered `inline_diff_ids`,
`metrics.latest_closed_at` and the final `merge_request_diff` with its base,
start and head commit SHAs. The final version must match that triple and
predate or coincide with closure. The original source branch can be gone.
Each version's start and head must still be reachable through the project's
existing branches or tags at import and replay. A missing commit, a private
ref alone or an incomplete archived patch or commit list blocks this import.
Keep the source inventory independently for comparison. Never recreate
branches or publish private refs to make a review pass these checks.

A plain export with neither a diff inventory nor a latest diff ID cannot establish the complete version history. Obtain those details independently from the approved snapshot. The migration runner cannot stage a separate external diff manifest. Use the standalone commands for those projects.

To inventory review versions independently, run the following on the same
frozen CE 19.6.2 snapshot as the export. Use a read-only connection to the
source and the numeric ID of the project that receives the merge requests.

```sh
psql -XqAt -v project_id=42 -f scripts/export-review-versions.sql
```

The result contains the count and SHA-256 of the sorted `MR_ID:VERSION_ID`
lines, including externally stored versions and incoming fork reviews.
Temporary merge-head diffs are excluded. A missing project, unknown diff
type or inconsistent parent makes the command fail before printing a result.
An empty project returns zero and the digest of empty input. The count
does not establish that the commits or external files are recoverable.

### Locate missing review commits before importing

For an inline-only project, check the frozen target project's bare copy
against the [regular versions](../scripts/export-review-diffs.sql) and the
independent inventory above. Use the same CE snapshot for all three.
Use a self-contained, non-shallow SHA-1 repository with the approved branches
and tags. Verify its identity, refs and integrity first. Set `CHECKOUT` to the
absolute path of the GitCrab checkout. Use a read-only CE database role and
keep the SQL output and report in a fresh private directory outside the checkout.

Run the check separately for each target project. The subshell stops with
status 2 if either SQL export fails, before Python can read partial output.

```sh
(
  umask 077 || exit 2
  psql -XqAt -v ON_ERROR_STOP=1 -v project_id=42 \
    -f "$CHECKOUT/scripts/export-review-versions.sql" > versions.json || exit 2
  psql -XqAt -v ON_ERROR_STOP=1 -v project_id=42 \
    -f "$CHECKOUT/scripts/export-review-diffs.sql" > reviews.ndjson || exit 2
  python3 -B "$CHECKOUT/scripts/check_review_heads.py" --project 42 \
    --repository project.git --source reviews.ndjson --inventory versions.json \
    --report private-review-check.json
)
```

Exit 0 or 1 means the check completed and wrote the private report.
Exit 1 blocks the affected reviews. The report lists missing start and head
fields under `unreachable` with the MR ID, IID, version ID and SHA. It lists
incoming forks under `unsupported_fork_inline_history`. The check walks only
the target project's local branches and tags. A commit available only in the
fork is unreachable here.

For each version with both tips reachable, the check compares the exported
`base_commit_sha` with `git merge-base` on the start and head commits.
The private `base_mismatches` list identifies the MR and version, the
expected base from CE and the actual Git base (null for unrelated histories).
A mismatch blocks the entire review. A version missing a tip remains in
`unreachable` and has no merge-base result. The console prints counts only.

Exit 2 means the project check is incomplete. For example, a deleted source
branch can leave a valid fork ID, but a null or missing `source_project_id`
stops the whole check. Do not count earlier rows as verified. Discard partial
output and retry in a fresh directory after checking the snapshot. Use the
external diff procedure for mixed storage.

The console reports the number of missing start and head fields as `unreachable`.
The private `version_reachability` summary counts each version once under
`both_reachable`, `missing_start_only`, `missing_head_only` or `missing_both`.
Two versions missing the same head count separately. A fork still blocks
import even when both commits are reachable for every version.

The private report lists each affected MR once under `blocked_history`,
including all version IDs that must stay together. For the SQL export it
counts the MR's `DiffNote` records and distinct discussion IDs. If the
`notes` field is absent, both counts are unknown (`null`). An explicit
SQL null means no matching notes. The counts describe the supplied snapshot.
Check thread contents, resolution and permissions separately against CE.

Exit 0 confirms reachability and merge bases only. The identity digest covers
version IDs. Still compare the SHA triples with CE and run strict audit
to check patches, approvals, notes and restored API responses. Do not add
refs to hide a missing version.

### Check that nothing was lost

Importers skip records outside the project and records that GitCrab cannot represent, then exit successfully. `audit-project-export` without further options reports counts and also succeeds. Add `--manifest` to require an exact match between the reviewed source, the import receipts and the live rows. The command then exits nonzero on any difference that the manifest does not explain.

Write the manifest from the source, separately from the export you import. List every record type with its count and the SHA-256 of its sorted identities, one per line.

```sh
jq -r .id tree/project/issues.ndjson | LC_ALL=C sort | sha256sum
```

```json
{
  "format_version": 1,
  "projects": [{
    "source_project": 42,
    "relations": {
      "issues": {"records": 12, "identities_sha256": "..."},
      "issue_notes": {
        "records": 40, "identities_sha256": "...",
        "accepted": [{"action": "unsupported", "reason": "system_note", "count": 9}]
      }
    },
    "untracked": {"boards": 1}
  }]
}
```

| Record type | Identity |
| --- | --- |
| `labels`, `milestones`, `issues`, `merge_requests`, `project_members` | Source ID |
| `issue_notes`, `merge_request_notes`, `issue_state_events` | Source ID, or `null` if the export omits it |
| `issue_links`, `merge_request_links` | `ISSUE:label:LABEL` or `ISSUE:milestone:MILESTONE` with source IDs |
| `merge_request_approvals` | `MERGE_REQUEST:user:USER` with source IDs |
| `merge_request_diff_versions` | `MERGE_REQUEST:VERSION` with source IDs, one line per inline or external version |
| `merge_request_state_events` | Source event ID, or `null` for the standard CE export |
| `releases` | Tag |
| `release_links` | `TAG:asset:NAME` or `TAG:milestone:MILESTONE` |
| `project_policies` | Field name in the project API |

To check the complete version history, include `merge_request_diff_versions`
in the reviewed manifest. Build the count and digest from a separate CE
inventory of each merge request and its version IDs. For example, the two
lines for versions 84 and 87 of merge request 61 are `61:84` and `61:87`.
Sort the lines as strings and terminate each with a newline. The audit checks
the version set as a whole before verifying any member. Existing manifests
without this relation still compare exported versions against the imported
ones. They cannot detect a version omitted from both the export and its own
ID list before the first import.

An unknown record type is an error. `accepted` can explain only `skipped` and `unsupported` records and needs the exact count. `untracked` acknowledges export files that no importer reads.

```sh
gitcrab audit-project-export \
  --owner alice --name demo --source-project 42 --source ./tree/project \
  --users users.tsv --manifest source-manifest.json --details outcomes.ndjson
```

Add `--projects` with the mapping you used for fork merge requests. Read `reconciliation.problems` in the output.

| Action | Meaning |
| --- | --- |
| `verified` | The live row matches the source record |
| `changed` | The source changed after the import, or the live content differs |
| `locally_deleted` | The record was imported and its target is gone |
| `absent` | No import receipt. Check the reason before retrying |
| `skipped`, `unsupported` | The importer left the record out for the stated reason |

For a `source_unreadable` problem, `unmapped_user` means a required actor in the issue or merge request file has no entry in `users.tsv`. For a manual merge request closure, `missing_manual_closure_event` means the closing actor is present in metrics but the event is missing. `ambiguous_manual_closure` means the history supplied multiple events where one was required. The private `--details` file contains the parser message and the affected user or merge request ID. The audit still fails for the entire unreadable file.

For an absent merge request, `no_import_receipt` means the audit found no record of the import. Check these source problems before retrying.

| Reason | What to check |
| --- | --- |
| `invalid_inline_diff_history` | Compare the ordered `inline_diff_ids` with `inline_diffs`, the latest ID and the final commit SHAs. |
| `missing_diff_manifest` | Supply the declared versions. For external diffs, pass the same `--external-diffs` manifest to the audit and the importer. |
| `diff_version_set_differs` | Compare the highest supplied version ID for that review with the declared latest ID. Check the entire set against the stored versions. |
| `missing_or_invalid_external_diff_blob` | Check that the file is readable next to the manifest and matches its byte count and SHA-256 digest. |

If you pass an unreadable manifest file to `--external-diffs`, the audit stops before it can report per-review outcomes. After import, a mismatch with the stored versions counts as `changed`. A deleted review stays `locally_deleted`.

Keep the original `users.tsv` mapping for every approval you replay. The importer skips a voter without a mapping on first import. If a stored approval appears in the export without its mapping, both the preview and the import stop. Restore the mapping before retrying. Omitting approval history leaves earlier votes in place.

If the import receipt records deletion of the review, the strict audit reports mapped approvals in the export as `absent` with reason `parent_review_deleted`. The review receipt cannot identify which votes existed before deletion. Check the original approval records before deciding how to reconcile the missing votes.

The report holds counts, reasons and digests without titles or user names. `--details` creates a new file readable only by you with source and target IDs, target IIDs and a content digest for each record. Keep it in the private migration directory. The check compares content, authors, dates, who closed an issue, draft and squash flags, the source project of fork merge requests, note visibility, release assets and links to labels and milestones. A record that was imported from another file, source project or user mapping and is missing from this source counts as `changed` with the reason `unexpected_import_receipt`. A record with an extra link counts as `changed`, a missing link as `locally_deleted`. Compare assignees, thread resolution and diff positions by hand. Also check whether an open merge request was merged or closed on the target, because Git stores that state.

### Run the project imports together

`run-migration` reads the approved manifest and runs the existing importers in dependency order. Keep the snapshot immutable and stop GitCrab. The coordinator holds the exclusive database lease. The target stays private.

List the inputs in `capture.json` before running `plan-migration`. Include the instance-wide `accounts.ndjson`, optional `existing-accounts.tsv` and each top-level group's export in `groups/ROOT_ID/`. Place the following inputs under `projects/PROJECT_ID/`. Supply the record counts and storage totals for that project in the inventory. Each directory must contain exactly the listed files.

| Input | Purpose |
| --- | --- |
| `project.bundle` | Git repository with HEAD. The coordinator preserves the source project ID and reserves the old project path as an alias when the target path differs. |
| `tree/` | Prepared `tree/project` relations for members, labels, milestones, issues, releases, merge requests and policy fields. Fork links come from the manifest. |
| `project.json` | Optional project API response for `project_policies`. Include it when the export lacks complete policy fields. The final strict audit uses the same file. |
| `deploy-keys.ndjson`, `protected-branches.ndjson` | Role-only branch rules and deploy keys. Supply `protected-tags.ndjson` for tag rules. When keys have branch exceptions include `protected-branches-full.ndjson` as well. |
| `lfs/` | Project-local Git LFS client layout. Include only the objects for this repository. |
| `uploads.ndjson` and `uploads/` | Original attachment IDs, owners and files. [Prepared uploads](#prepare-a-checkpoint-of-project-files) use ID directories and require the frozen metadata during import. |
| `secure-files.json` and `secure/` | Secure-file inventory and authenticated downloads. |
| `generic.ndjson` and `generic-files/`, `npm.ndjson` and `npm-files/` | Package metadata and payloads named by source file ID. |
| `project.wiki.bundle` | Wiki with its original `tree/project_feature.ndjson`. |
| `snippets.ndjson` and `snippets/ID.bundle` | One private snippet per line with `id`, `project_id`, `author_id`, `title`, optional `description`, `visibility`, `created_at` and `updated_at`. |
| `registry-repositories.ndjson` | Rails repository metadata. Restore and verify blobs and access on the external registry separately. |
| `ci-variables.json` | Private project variable snapshot in the format of `import-ci-variables`. Keep permissions at 0600. |
| `schedules.ndjson` | Schedule exports with mapped owners. Use mode 0600 for this snapshot. Schedules remain disabled. |
| `ci-history.ndjson`, `ci-history-files/`, optional `pipeline-variables.json` | Terminal pipelines, job files and private historical variables. The coordinator preserves schedule, pipeline and job IDs. |

When the capture lists project bundles, `plan-migration` unpacks them one at a time into private temporary directories. Provide Git and enough temporary space for the largest unpacked bundle. The private manifest records the Gitaly location, project ID, repository type, default branch, branch and tag object IDs, reachable object count and LFS OIDs with sizes. It includes annotated tag objects and scans all reachable history, including deleted files. Supply each project's LFS objects in `lfs/aa/bb/FULL_OID`, even when projects share the same OID.

Create full SHA-1 bundles from the frozen source, with any object pools available when creating the bundles. Each bundle must pass `git fsck --strict` after unpacking into an empty repository. Supply a unique default branch for project HEAD. The coordinator blocks incremental bundles, private refs (including review-only refs), unsupported object formats and empty project bundles. Reconcile private history separately, without making private refs public. Use the standalone bare repository importer for empty projects. A wiki needs a single `main` branch and a snippet needs a single branch. Neither supports LFS.

A capture with only storage archives can still produce an inventory plan. Before running the coordinator, repeat `plan-migration` with the actual project bundles and approve the new digest. Every `run-migration` invocation, including `--plan`, verifies those files and recomputes the repository graph before opening the target database. Older manifests without this graph require a new plan.

If a project declares `merge_request_diff_versions`, the coordinator also checks the count and digest of the inline version IDs in `tree/merge_requests.ndjson` before opening the database. An empty inventory still needs the SHA-256 of empty input. Use the separate import and audit commands with `--external-diffs` for external versions.

Use the formats described in the individual importer sections. If the manifest declares a supported type but lacks the required export, inspect `remaining` in the report. A missing companion file, an unexpected byte change or a conflicting target stops the run. Prepare a corrected snapshot and a new approved manifest on a clean target when the inputs must change.

```sh
approved=$(sha256sum < migration-manifest.json | cut -d' ' -f1)
migrate() {
  gitcrab run-migration --manifest migration-manifest.json --approved-sha256 "$approved" \
    --snapshot ./snapshot --repos ./repositories --group-owner alice "$@"
}
migrate --plan
migrate --report run-1.json
migrate --verify-only --report verification.json
```

For the prepared example above, use `--snapshot ./prepared` in the function and run `migrate --upload-metadata-root "$(realpath frozen)" --report run-1.json` for the import step.

`--plan` prints the ordered steps with target paths and prerequisites without opening the database. After an interruption repeat the import with a new report name. The coordinator verifies the build, storage path, approved files, mappings, refs, aliases, grants, receipts and completed imports before starting the next step. It checks bytes as well as metadata. A change to a completed step requires investigation. Never delete checkpoints to force a retry.

If the CI import commits before the coordinator records the `pipelines` checkpoint, the first retry can report `matched` for the pipeline and `completed` for the step. The importer recognized the existing pipeline and the coordinator recorded its checkpoint. A later retry reports `resumed` for that step. Check the [recovery test](../tests/server/run_migration/stores.rs) and confirm the original job ID, ZIP, JUnit report and trace before accepting the result.

To check whether personal namespaces would occupy source group IDs, use the digest from your reviewed manifest. This optional check reads the approved account export and namespace inventory before opening the target.

```sh
gitcrab run-migration --manifest migration-manifest.json --approved-sha256 "$approved" \
  --snapshot ./snapshot --plan --check-namespace-ids
```

The check models a pristine target where GitCrab provisions all accounts in source user ID order before importing any groups. Restricted authors take a namespace ID but cannot own a personal namespace in the inventory. Existing account mappings require a separate check on a copy of the target.

The command prints only counts. `group_collisions` counts group IDs occupied by a generated personal namespace. `personal_id_changes` counts declared personal namespaces that would receive a different ID. `unlisted_accounts` counts accounts with no personal namespace in the inventory. Any positive count produces a nonzero exit. Zero counts cover only these ID checks. The command never reserves IDs or changes the import policy.

The report lists decisions from the manifest, for example webhooks that require new secrets or a fork whose parent is outside the plan. It also identifies skipped direct group memberships by source group and membership ID. For `unmapped_group_member`, review the account: its mapping may be missing, or the target keeps it blocked although the snapshot calls it active. For `restricted_group_member`, review the role or eligibility. Accepting a loss grants no access. Repeat every accepted decision on each invocation.

```sh
migrate --verify-only --report reviewed.json \
  --accept-finding fork_parent_outside_plan:alice/demo \
  --accept-finding restricted_group_member:3/10
```

Only an explicit `--verify-only` pass can set `ready_for_rehearsal` to true. It requires the current schema, an existing run, every checkpoint, successful audits, no remaining imports and an explicit decision on every finding. It never imports pending data or creates checkpoints. Keep the private report with the manifest digest. The coordinator never changes DNS, enables deliveries or directs traffic.

Project IDs, IIDs and paths from the manifest are preserved. Issues and merge requests get new global IDs. Use the receipts or `--details` to map them. A fork link needs the fork owner's access to the parent project. A merge request from a fork needs the target owner's access to the fork.

## Import CI history

Use a private, writable target project with its source ID preserved and a matching repository import record. Import accounts with the same `--source-instance`. Keep GitCrab offline and finish this step before creating new pipelines in the project.

Export pipeline, job and artifact metadata from the restored CE database into a new private file. Use the result only if `psql` exits successfully. For a full project, omit `pipeline_id` or set it to an empty string. The export checks that every job links to a pipeline and every artifact links to a job in the same project and partition. It stops before the first row with `unlinked_ci_job` or `unlinked_ci_artifact` if a link is missing. Reconcile the source snapshot before retrying.

```sh
PGSERVICE=ce_snapshot psql -XqAt -v project_id=42 \
  -f scripts/export-project-ci-history.sql > ci-history.ndjson
```

Add `-v pipeline_id=5` to select one pipeline. This skips the project-wide link checks. Run the full export before evaluating the project for migration.

For a full project, also take an independent inventory from the same frozen
CE database. The [inventory query](../scripts/export-ci-inventory.sql) reads
the three tables separately, so a missing child in the nested export still
contributes to the expected totals. Keep the result with your private
checkpoint and discard it if the query fails.

```sh
umask 077
PGSERVICE=ce_snapshot psql -XqAt -v project_id=42 \
  -f scripts/export-ci-inventory.sql > ci-inventory.json
```

Add both `--project-inventory ci-inventory.json` and
`--variables-snapshot pipeline-variables.json` to the preflight and import
commands below. This mode checks counts and ordered identity digests for
pipelines, builds, bridges and artifacts. Identities include the partition,
pipeline IID and SHA, job parent and type, and artifact parent and type.
A mismatched group blocks the batch even when its count is unchanged.
An unfinished pipeline with complete identities still contributes to the
inventory. It blocks import until work drains and you take a new snapshot.
Every pipeline needs an explicit [variable snapshot](#pipeline-variables-and-schedule-recovery).
A failed read cannot establish that the pipeline had no variables.
Keep checking artifact bytes, access and source response statuses separately.

Keep the exporter and importer at the same revision. Build records include runner tags from the job definition in `tag_list`. CE may have expanded variables into these names. Keep the file private and check who can view job metadata before import. A deleted definition instance has no recoverable tags. An inconsistent definition link stops the export with `invalid_ci_job_definition`.

GitCrab accepts up to 50 stored strings and 50 distinct names per build. It splits unquoted comma-separated entries, trims ASCII whitespace and removes blank and repeated names in first-seen order. A leading quote, embedded control character or name longer than 255 UTF-8 bytes blocks import with `unsupported_job_tags`. GitCrab leaves variable references as stored. Compare the sorted list in REST and the original distinct order in GraphQL `project.jobs`. The separate `tag` flag identifies a Git tag.

Older exports without `tag_list` still import with an empty list. Reuse the exact input files when resuming. A new export with additional tags changes the source fingerprint. Rehearse it on a fresh target.

Verify IDs, IIDs, commit SHA, state and timestamps against CE. Compare file hashes and keep job retention and file expiration separate. Stage ZIP archives (type 1), archived traces (type 3) and gzip JUnit reports (type 4) from `artifacts.tar.gz` as `<artifact ID>.bin`.

| Payload | Import limits | Check after restore |
| --- | --- | --- |
| ZIP archive | 16 MiB for the ZIP file and 65,535 entries. Preflight reads the index without expanding the entries. | Download the archive and check individual files you need. Requesting a file larger than 16 MiB uncompressed returns `413`. |
| Trace | 8 MiB per trace, including a pending log staged separately. | Compare the trace bytes with CE. |
| JUnit | 16 MiB compressed and 16 MiB expanded per report, counting all gzip members together. | Compare case totals in `test_report` and `test_report_summary` with CE. Check `suite_error` in the summary. |

GitCrab parses each gzip member as a separate XML document when serving reports. A document with more than 200,000 XML nodes triggers an XML parsing error. Across the selected jobs, each request allows 512 gzip members, 20,000 test cases and separate 32 MiB limits for compressed data, expanded data and suite names counted per case. Exceeding one of these aggregate limits returns `413`. The legacy receipt field `skipped_junit` stays at zero even when XML parsing fails.

Keep the index metadata (type 2) in the NDJSON. Preflight counts those records in `artifacts` and `skipped_metadata` without reading their payloads. You can omit their `.bin` files. Compare `skipped_metadata` in each import receipt, including replays, with the number of type 2 records.

For a ZIP or JUnit artifact with an expiration date, export the numeric lock mapping from the same pinned CE installation and include it in the checksummed snapshot. Run this read-only helper before stopping the disposable CE instance.

```sh
docker exec -i "$CE_CONTAINER" gitlab-rails runner - \
  < scripts/export-ci-artifact-locks.rb > ci-history-files/artifact-locks.json
```

GitCrab keeps the original file expiration and applies the lock at the root pipeline. Expiring files in its jobs and child pipeline must agree. Missing or unknown codes, an incompatible revision, or a protected file that would immediately lose protection to a newer result or deleted ref block import. A later successful pipeline on the same ref can release protection normally. Files with no expiration need no mapping.

- Select completed branch or tag pipelines from `api`, `push` or `schedule` and finished jobs. Require the commit to be reachable from the imported branch. A tag must resolve to that exact commit, including on replay. A branch of the same name cannot substitute for a tag.
- For scheduled history, import the schedule first with `import-ci-schedules`, the same source instance and project, and the user map. Use full branch or tag refs and `raw=false` for schedule variables. GitCrab creates disabled schedules. A missing or deleted schedule mapping blocks the initial history import.
- For parent and child pipelines, omit `pipeline_id` and export both records together. Keep `parent` and the bridge's local include path. The importer supports one child level, one bridge link and one local configuration file on the same project and ref. Re-export with the current SQL script. It requires an explicit local include in a one-element array, no strategy and default forwarding (`yaml_variables=true`, `pipeline_variables=false`). Older exports can omit strategy and forwarding overrides. The current export keeps unsupported bridge jobs visible so preflight can block them.
- To preserve original pipeline, job or schedule URLs, add `--preserve-source-ids` to the corresponding history or schedule command. Resolve any ID collisions before continuing.

```sh
gitcrab import-ci-history \
  --owner alice --name demo --repos ./repositories \
  --source-project 42 --source-instance ce-lab \
  --source ci-history.ndjson --files ./ci-history-files
```

Add `--preflight` to this command first. It requires the current schema, reads the source and staged payloads, and opens a read-only database transaction. It does not initialize keys or allocate IDs. Review the JSON counts, blockers and up to 100 numeric examples. One incomplete record can explain several blockers. For example, a missing stage and an unsupported bridge on the same job each count once. A nonzero exit means the batch cannot proceed. The normal import repeats these checks before making changes and rechecks mutable inputs while applying the batch.

For a missing or invalid staged artifact, match the example's `source_id` to the artifact in the export. Check `artifact_type`, `store`, `access` and `size` (bytes) before restaging it. A malformed record can have null values. Use the blocker counts for totals even when the report reaches its 100-example limit.

Only local storage with default artifact access is supported. Preserve restricted access by treating other access levels as blockers. A completed build needs its archived trace (artifact type 3) or an independently verified pending trace. Bridges and unstarted skipped or canceled jobs without an assigned runner need no trace.

When CE has completed a job but has yet to archive the log, verify the bytes in `builds.tar.gz` against the job trace read at the same frozen checkpoint. Save them as `<job ID>.log` beside the staged artifacts. In a separate copy of the pipeline export, add `unarchived_trace` to that job with numeric `project_id`, `partition_id`, `pipeline_id`, `job_id`, byte `size` and lowercase hex `sha256`. Keep the original export and source checksums. Missing or duplicate logs, ambiguous job IDs, changed bytes, and supplying both trace forms block import. Never substitute an empty file for a missing log. The verified trace is written in the same transaction as the job. On replay GitCrab rechecks the supplied bytes without overwriting local changes.

Compare source and target IDs and IIDs, trigger type, owner, SHA, job results, parent links, reports, traces and retention. Verify that users can read permitted history and cannot retry imported jobs. A replay must respect local deletions and avoid new jobs or webhook deliveries. Check unauthenticated downloads explicitly, since CE and GitCrab can return different denial codes.

### Pipeline variables and schedule recovery

For historical variables, take `GET /api/v4/projects/:id/pipelines/:pipeline_id/variables` from the same snapshot. Create a mode `0600` JSON array of `project_id`, `partition_id`, `pipeline_id`, `sha` and `variables`. Each variable contains `key`, `value`, `variable_type` and `raw`. Pass the file via `--variables-snapshot` together with the original NDJSON. Include only pipelines in that batch.

Record `"variables": []` only when an authorized request returns `200 OK` with `[]`. Without `--project-inventory`, preflight checks only the snapshots you supply. A missing snapshot or a `404` response leaves the source variables unverified. Reconcile pipeline IDs and response statuses against the export without logging keys or values.

GitCrab encrypts variable values and the snapshot fingerprint with the CI key. Back up that key and test rotation and restore. Confirm that an unchanged replay succeeds and a changed snapshot fails. Test REST read permissions. Historical values must stay out of Runner jobs and scheduler inputs.

After restore, compare schedule owner, ref, time zone, inputs, variables and history. Confirm that disabled schedules enqueue nothing. Enable one controlled test schedule, let it become due and verify one new pipeline on the expected SHA, the next IID and the expected job output. Check again for duplicates on the following scheduler pass.

## Freeze and validate one GitCrab node

Use the current binary on a dedicated, current GitCrab database with its own public schema and repository directory. Run as the table owner. Plan enough time and temporary PostgreSQL space for two complete scans and sorts of the rows and two reads of the stored bytes. Keep the approved origin, checkpoint, hashes and decision record with your private manifest.

1. Fence every route to the source and target. Disable service auto-restart. Drain existing HTTP, SSH and Runner requests, record running jobs and accepted deliveries, then stop the service and all CLI writers. Stop any direct database and storage writers, including replication into this database. Independently fence CE and Sidekiq, Runners, OCI registry, Pages, object stores, exports, mail and webhook receivers. A local command cannot verify those external fences. Check that running jobs cannot publish results elsewhere.
2. With the existing database and storage settings, run the following command only when those fences have been verified.

```sh
gitcrab cutover --repos "$FORGE_REPOS" freeze --public-url "$FORGE_PUBLIC_URL" --external-fences-confirmed
```

The command requires the exclusive database lease and storage lock. It waits for Git writers, installs statement guards against inserts, updates, deletes and truncation, then records a checkpoint UUID and two matching database, queue and storage scans in one transaction. If it fails, keep the external fences in place. The command reports a hold only after commit. Retrieve a lost checkpoint ID with `SELECT checkpoint FROM public.forge_cutover`. While held, restarting `serve` or running a write CLI fails before migrations, cleanup and recovery. No application write, token touch, schedule, export, package cleanup, mail or webhook delivery is permitted. An offline backup carries the hold to a restored copy.

Database monitoring, planner statistics and offline backups may continue. The database scan includes logical sequence state and excludes the three transient browser credential tables omitted by backup. Those tables are still guarded. The storage scan ignores regenerated hook launchers and empty staging directories. Never change sequences, run DDL, disable triggers or allow a separate process to mount the same storage for writes. Any changed watermark blocks validation and resume. Investigate against the approved snapshot while both sides remain fenced.

3. Assign the returned UUID to `CHECKPOINT`. Verify and start the isolated validation listener on the target.

```sh
gitcrab cutover --repos "$FORGE_REPOS" verify --checkpoint "$CHECKPOINT"
gitcrab cutover --repos "$FORGE_REPOS" validate --checkpoint "$CHECKPOINT" --listen 127.0.0.1:3030
```

The listener accepts authenticated GET and HEAD requests to `/api/v4/user`, `/api/v4/projects/:numeric_id` and the [administrator-only worker snapshot](operations.md#recognize-a-maintenance-hold) at `/api/v4/admin/worker_status`. Compare its checkpoint UUID with `CHECKPOINT` and require paused queues. Check a current credential, a revoked credential and a user without private project access. Check the returned project and Git URLs. This listener has no browser sessions, Git transports, GraphQL, LFS, uploads, package, registry, Runner or worker controls. At the isolated edge check the planned DNS answers, TLS certificate chain, redirects, callback and Registry origins against the approved manifest. Match the reported SSH host fingerprint to the pinned identity if SSH is enabled. Keep the real listeners isolated during these checks.

4. Stop the validation process and run `verify` again. Reconcile all external effects using the procedure below. Record which active administrator owns the decision and the single target authorized to accept writes. On that target only, with the old source isolated, run

```sh
gitcrab cutover --repos "$FORGE_REPOS" resume --checkpoint "$CHECKPOINT" \
  --public-url "$FORGE_PUBLIC_URL" --owner "$CUTOVER_OWNER" --source-isolated --edge-verified \
  --receipts "$PRIVATE_DIR/receipts.json"
```

The flags attest to checks performed outside GitCrab. A changed origin or checkpoint, inactive owner, missing guard or drift blocks this operation. Resume removes the database hold atomically. It does not start a service or change routing. Start the selected target with the same public origin and run the authorized probes below. Keep the old source and any other restored copies fenced.

### Reconcile jobs and deliveries

Keep the service stopped and the external fences in place. Capture the pending work and receipt history on each side under its own checkpoint. Use a private working directory outside the repositories.

```sh
umask 077
gitcrab cutover --repos "$FORGE_REPOS" effects --checkpoint "$CHECKPOINT" > "$PRIVATE_DIR/effects.json"
cp "$PRIVATE_DIR/effects.json" "$PRIVATE_DIR/receipts.json"
```

The report orders records by destination class, queue ID and part. `source_id` is the event UUID for hooks, the message or job ID for notifications and jobs, or the schedule ID and occurrence. The part identifies a recipient within an integration event. Compare this identity, object, state and digest to the corresponding source record and private sink logs. A `wire` SHA-256 covers the exact outbound body. A `queue` digest covers the stored work before rendering. Keep these separate. Before this feature was installed, the server did not retain the exact bytes for previously attempted webhooks and mail. Use the original private journals and receiver records for that history.

In `receipts.json` preserve each record and its order. Replace its `receiver` value according to the table. Use independent evidence from the isolated receiver or Runner. Record the evidence and operator approval alongside the report. The CLI checks identity and digest correspondence. It cannot authenticate a receiver's logs.

| State | Required evidence and action |
| --- | --- |
| `scheduled`, `retry` | Use `release` after confirming the work has not run elsewhere. Compare the due time and job ID with the source. |
| `in_flight` | Use `accounted` after stopping the old Runner and accounting for its output. The original job remains in place. |
| `uncertain` | Use `accepted` only for an exact match of ID and outbound digest. This suppresses the matching queue item or recipient. Use `not_received` only for a confirmed negative. Remaining queue rows become eligible again. A hook whose queue row is already gone is recorded as failed and requires an explicit manual resend from its journal. |
| `delivered`, `failed` | Verify the recorded acknowledgement or rejection. Leave `receiver` null. |

Each non-null `receiver` is an object containing `destination`, `queue_id`, `part`, `source_id`, `payload_sha256` and `outcome`. The first five fields must match the effect. Do not copy a receipt between events. If any identity, content or outcome is unknown, keep both sides fenced. On a rollback to an older checkpoint, compare against all later acknowledgements before approving any release. Reconcile already executed jobs and scheduled work on an isolated authoritative copy before resuming. Never clear a queue or overwrite the checkpoint to force a match.

The command requires the complete receipts file if any work is pending or uncertain. It compares all entries before applying decisions in the same transaction that removes the hold. It never contacts an external recipient. A rejected file leaves the checkpoint intact. Re-run the export, compare the rejected evidence and repeat resume with the corrected file.

Queued project and system hooks retain their idempotency key and wire digest across an interrupted handoff. A receiver must deduplicate by that key. Thread and integration mail use a separate durable claim before invoking sendmail. A positive handoff records delivery and an explicit rejection follows the bounded retry policy. A timeout, signal or interrupted commit parks that message until reconciliation. Password resets and other synchronous mail have no replay queue. Fence their transports independently. Keep external chat and issue-tracker services isolated until their own receiver histories have been checked.

## Compare effective access

Use a disposable private project in nested groups. Map anonymous, outsider, direct Guest, inherited Reporter, direct Developer, direct Maintainer, inherited Owner and blocked identities to the aliases printed by the plan. Include a normal issue with an internal note and a separate confidential issue. Preserve the baseline before changing membership, and replay the same mutations on each independent copy.

```sh
python3 scripts/compare-effective-access.py --plan
python3 scripts/compare-effective-access.py --source ce.json --converted converted.json --restored restored.json
```

Record one JSON document per phase with `provider` set to `gitlab-foss-19.6.2` for the source and `gitcrab` for each target, plus an `observations` array. Use each plan row exactly once and add the following fields.

| Field | Observation |
| --- | --- |
| `actual` | `allow` or `deny` based on access to the intended object. A GraphQL null can represent denial even at HTTP 200. |
| `status` | Numeric HTTP status or Git process exit code. Investigate transport and server failures separately. |
| `representation` | Use `object` for JSON, `bytes` for downloads, `refs` for Git, `html` for cookie requests, `dom` for browser actions and `empty` for a verified 204 write. Use `masked` for a GraphQL null, `login` for a sign-in prompt and `denied` for rejected requests. For protected tag creation, record a 201 object on success or a 403 refusal. Accept a 400 refusal only if the response identifies the protection rule. |
| `effect` | `visible` or `hidden` for reads. For writes, verify `persisted` or `unchanged` from an independent account. |
| `observer` | Alias of the independent reader for writes, otherwise JSON null. |

Keep credentials, cookies, URLs, payloads and private client logs out of the evidence. Reuse the previously issued session, token, deploy key and LFS URL for the denial probes. Exercise protected branches and tags with both Developer and Maintainer accounts. Remove the Developer grant before a second write and retry the unchanged membership import. Expire the Guest grant and transfer the project outside the Reporter’s group. Confirm direct Maintainer access survives. On the source, check the unchanged membership export after revocation without reapplying grants.

The comparator blocks incomplete coverage, unexpected access, unexplained denials, inconsistent effects and inconclusive responses. It reports status and representation differences separately. Review the provenance of each capture independently.

The local `migration_rehearsal::access::compares_converted_and_independently_restored_access` server test runs these probes against real local transports, including a cookie-based web request. Set `FORGE_ACCESS_EVIDENCE_DIR` to a new directory outside the checkout to retain sanitized local rows. Use `--local --converted converted.json --restored restored.json` for that comparison. Local evidence omits rendered-browser rows. Candidate approval requires independent CE evidence and all browser observations for each phase.

### Three-phase access comparison

Run [Isolated CE access comparison](../.github/workflows/ce-access.yml)
manually on `main` on a GitHub-hosted worker. The
[driver](../qa/ce_access.py) requires four native access regressions,
including migration of direct, inherited and restricted memberships.
It creates seven ordinary accounts on fresh pinned CE and also probes
an anonymous client. A separate administrator provisions credentials
and blocks one previously active Developer. The driver exports the
account states, nested groups, direct grants, private repository,
confidential issue, internal note and Generic package. CE records the creator
as Owner in both groups. Only the parent group has a direct Reporter grant.
Both users inherit project access. CE gives the Guest a direct grant with
an expiration date. Each target must show the imported Guest at level 10
with the same date before the driver exercises the private project.

The fixture sets `public_jobs=false` on CE and checks the returned setting.
The Guest must be denied the archive, while Reporter and higher roles must
receive its exact bytes. This check covers private jobs only. It cannot
establish that the import preserves a project's CI visibility settings or
that projects with public jobs retain the same access.

The driver compares the original creation times of the direct Guest,
Developer and Maintainer grants with the REST responses in all three
phases. It exports UTC microseconds and checks the millisecond values
returned by the API. CE identifies the Owner who made the grants. The
export omits grantor identities, so imported memberships must leave
`created_by` absent. This check cannot prove grantor preservation.
The Owner checks the Reporter's original grant time on the parent group,
nested group and project in each phase. Both group responses must also
keep the profile link. An outsider must be denied the private member details.
These checks do not increase the access decision count.

The source, converted repository and independently restored backup
must each supply 92 decisions. All eight actors probe REST project and issue data,
the internal note, GraphQL visibility, Git HTTP refs, package bytes, a
Git LFS object and the archive from a synthetic tag pipeline. The hosted
worker uses `git-lfs` to publish the object and the coordinator protocol
to upload the archive. The driver checks that a temporary LFS credential
issued by CE names the same user and discards it. Each actor uses their
own credentials against the same unsigned path. No job script runs. The driver exports the protected
branch and tag rules, tries writes as Developer and Maintainer and checks
each resulting ref as Owner. After moving the project to another private
group, it checks that the Reporter loses inherited access and the
Maintainer keeps direct access.

A Maintainer registers a read-only deploy key on CE. Only the public grant is
imported. Each phase pins the SSH host key, verifies the same main ref, rejects
a push, checks the destination as Owner and revokes the grant. GitCrab then
retries the key import offline at the transferred path. A new SSH listener must
still reject the key.

In Chromium each actor opens the same private overview in a separate
browser context. Active sessions must identify the expected user. A
visible project must show the exact project name, path and ID. The
blocked account retries its previously valid cookie. The Developer
revisits the project in the same authenticated context after revocation
and replay. A blank page or a failed navigation stops the run.

The Developer checks a read-only token, its revocation, issue creation
before and after membership removal, and the original credential after
membership replay. The read-only token must first identify the Developer
at `GET /user` and then return 401 after revocation and each membership
retry. The original credential must still identify the same account.
After removal, the Developer retries the same LFS
download URL and requests the private tree with the original session
cookie. The Owner independently checks persisted writes.

CE expires the original Guest grant with
[`RemoveExpiredMembersWorker`](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/workers/remove_expired_members_worker.rb).
As in [the pinned worker test](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/workers/remove_expired_members_worker_spec.rb),
`travel_to` moves only the Rails runner process past expiry. The worker must
select just this grant and leave all other membership IDs intact. In each
disposable GitCrab database the driver ages just the matching imported
grant by changing its expiry date. The original receipt stays intact.
This tests access after expiry, without measuring cron scheduling delays.

The Guest token must still identify its holder and lose project access
both before and after replay. The source rechecks the unchanged membership
export. Both targets retry the import. The backup precedes these mutations.

After verified cleanup and a complete comparison, the driver prints 276
contract-checked observations with fixed aliases. It separates authorization
failures from status and representation differences. Any missing row or
other blocker fails the workflow. Failed comparisons print only summary
counts. A workflow definition alone supplies no CE result.

Run `python3 -B qa/test-ce-access.py` and
`python3 -B qa/test-ce-ci-history.py` for the offline controls.
Use `python3 -B qa/test-ce-access-browser.py` with Playwright and
Chromium to test the rendered checks against synthetic pages.
These commands supply no live access evidence.

## Rehearse cutover and rollback

1. **Verify the restored target.** Run `verify-backup --git-fsck` and [restore with the release that created the snapshot](operations.md#backup-and-restore) into a fresh PostgreSQL database and repository directory. Recheck IDs, paths, redirects, permissions, revoked credentials, Git refs, files and registry digests. Account for every skipped object. Stop if any mandatory item is missing.
2. **Freeze source writes.** Stop new writes over the UI, REST, GraphQL, Git HTTP and SSH, LFS, registries and packages. Pause Runner pickup, mail, schedules, webhooks and background writers. Drain or account for every request and job. Verify denials and stable final identifiers and checksums on two reads. Keep the final database snapshot, storage and decryption material together. Prevent concurrent writers.
3. **Switch the test address with writes closed.** Check DNS, TLS, SSH host identity, clone URLs, OAuth callbacks and Registry origin. Isolate the old services and storage. Repeat the [browser and API checks](../tests/compat/README.md), Git reads, authorized file downloads and denied operations. Open controlled test writes on GitCrab only after these pass.
4. **Roll back before any target write.** Block GitCrab access and prove it committed no writes. Reconcile IDs, refs and pending work before reopening CE. Test client reads and writes on CE.
5. **Roll back after a possible target write.** Keep CE isolated. Freeze GitCrab and preserve its state. Reconcile every acknowledged write, including test writes, using request IDs, actors, receipts, checksums, refs and external deliveries. Replay only verified missing effects into an isolated CE copy. Stop on conflicts, uncertain deliveries or stale access. Check database durability, roles and actual object bytes before resuming traffic. If neither copy is authoritative, keep both closed.

Measure downtime through the first successful client reads and writes. Measure recovery from failure to verified service and require zero lost acknowledgments. For the [CE replacement rehearsal](ce-rehearsal.md#scope-for-the-next-run), apply the 600,000 ms limit separately to every continuous transfer and rollback window.

After functional checks, repeat the same synthetic workload on equal CPU and memory limits before and after the two-way exchange. Confirm opposite source identities and matching manifests for the second round. Report direct schema checks separately from conversion. For equal completed work in each round require GitCrab p95 latency, CI queue p95, CPU time and mean and peak proportional set size to stay at or below CE. Require at least CE's successful throughput. Record disk and network I/O separately. Missing coverage, data loss, unintended access or duplicate effects block acceptance.


### Rollback evidence

Run both [isolated CE jobs](../CONTRIBUTING.md#integration-and-browser-tests) on fresh labs. The first preserves the one-project crash replay, pipeline cancellation and idempotent webhook retry. The second uses separate synthetic project checkpoints with the same issue and merge request IIDs. Its independent client records project ID and path, authenticated actor, operation order, prior state, observed results and response loss. A receiver records each external event ID and the digest of the bytes it accepted. The client tests a switch back before any business write, then a crash after a grant change, branch deletion, package and LFS uploads, a new branch, a merge request and an issue. It loses both the second issue response and one delivery acknowledgement.

Before changing the archived destination, the replay checks every observed object against its checkpoint and confirmed state. It applies only missing operations, refuses divergent records and never generates a second external delivery. A second comparison must produce an empty plan. The test verifies a fresh authenticated write and read at the same client endpoint and reports elapsed milliseconds to verified recovery.

This replay supports only its named synthetic operations. It is not a general reverse converter. A missing operation, stale journal, uncertain identity, unverified receiver receipt, divergent edit, failed cleanup or nonzero lost acknowledgement count blocks release. Outside this lab, require independent source and target checkpoint IDs, exact version and access mappings, reconciled receiver histories, proof of exclusive write ownership, a verified external storage inventory, and client probes through the real isolated edge including DNS, TLS and SSH. Compare the measured recovery time to the approved downtime budget. Preserve these records privately. Publish only test counts, digests and timings.

## Disposable CE account and history import

Run [Isolated CE import and restore](../.github/workflows/ce-import.yml)
manually on `main`. There are no endpoint, account or credential inputs.
The [lab](../qa/ce_lab.py) verifies the pinned CE 19.6.2 image and
revision, creates two test accounts including the initial administrator,
and publishes no container ports. The source server, volumes and network
are removed before the candidate starts. A cleanup failure stops the run.

The [fixture](../qa/ce_import.py) exports one ordinary account with
`scripts/export-accounts.sql` before and after the administrator blocks it.
Two private projects have distinct confidential issues with the same IID.
The author adds an internal note to the first issue and closes it
manually. The administrator pushes a commit through the CE Commits API
to the second project's default branch using `Closes #<iid>`. The job
waits for both the closed issue and its state event. It checks the
closing user and the exact commit SHA against the branch tip, CE REST
and SQL. The administrator creates an internal note through the Notes API
with the exact timestamp of that closure event from a read-only query.
Both readers compare the note and event timestamps on CE. The SQL export
must preserve the tie at microsecond precision, and GitCrab must return
both records with the same timestamp and actor after restore and replay.
This scenario transfers the event origin only. The repositories
are outside the scope of this issue import. Each issue
has a project label and a project milestone. The milestones share an IID
but have distinct titles and IDs. The first project also supplies a Generic
package with a known payload. All records come from this disposable source.
Before import, the job matches the SQL
issue, note and closure event to the administrator's CE REST reads by ID.
It finds each internal note in the CE discussion list and matches its
discussion ID to SQL. Both the administrator and the author must be able
to open that address and read the same single note. Anonymous requests
and reads with the blocked account must fail.
It checks the authors, parent links, visibility, closure origin and dates
at REST millisecond precision. The import uses the original SQL timestamps.
The capture excludes primary email and credentials. It is a scoped
rehearsal, with separate read-only SQL snapshots
for the account transitions and the issue histories. It does not attest
to a production write freeze.

The [deleted-branch MR check](../qa/ce_review_history.py) compares two
proposals with the same project-local IID and distinct global IDs. The
Developer pushes the first proposal in the first project. For the second,
the Developer forks the second private project and pushes to the fork.
The check verifies its parent, default branch and tip before cloning.
The MR belongs to the upstream project, where both readers inspect it.

For each MR the Developer rewrites the proposal with a Git lease. The
administrator comments on the added line of the new version, the Developer
replies and the administrator resolves the thread and closes the MR.
After branch deletion, the default branch and tags must remain unchanged
in both the upstream project and any fork.
Compare the two versions with the [regular diff inventory](../scripts/export-review-diffs.sql)
and CE REST, including SHA triples, commit identities and patch bytes.
Verify closure metrics independently of state events. Both readers open
the original discussion address. Compare the order, authors, timestamps,
text and resolver of both notes with SQL. Both readers must see ordinary
notes in the private project. Reject internal notes and any resolution
attributed to a push. For each note, require matching, nonempty original
and current SQL position strings. These are opaque Ruby YAML values.
The check uses CE REST to compare the line and SHA triple with the
rewritten version. Anonymous and blocked readers must lose access to
all six endpoints per MR.

After branch deletion the check fetches each target project's branches
and tags into an empty bare repository. It checks the two SQL version
IDs against the independent inventory. Both start commits must remain
reachable and both proposal heads must be unreachable in each target.
The private record binds each missing SHA to its target project, source
project, MR ID, IID and version. The bundle contains only the default branch.

The `ce.review_unretained` record lists both histories, both resolved
threads and all four notes under `not_imported`. No branch or tag
retains the rewritten commits. After CE cleanup, the
[rejection check](../qa/ce_review_blockers.py) creates two empty private
review targets from those bundles and a fork owned by the mapped author.
The same-project import must name the first unreachable version. The fork
must report unsupported inline history. Both previews and writes must
fail, and strict reconciliation must confirm the expected outcome.
The check repeats after restoring an independent database and repositories.
It checks the database for partial records and confirms both readers see
empty MR lists. The outsider must receive 404.

Only the final report classifies all six regular versions. Two must survive
restore and four must have explicit blockers. None may remain unclassified.
The report contains counts only. The private evidence is deleted with the lab.

In a third private project the Developer pushes one commit, then replaces
it with two commits in a single force-push. CE tags the two version tips
as `review-first` and `review-last`. After branch deletion the rehearsal
fetches only `main` and those tags into an empty repository. It verifies
all three refs and runs `git fsck --strict --full` before creating the bundle.
Before closing the MR, the reviewer approves the exact rewritten
head. The check matches the SQL approval to the project, MR and final
patch and compares the reviewer and timestamp with both CE readers.
Before mapping users, the job checks the project ID, MR ID and IID,
author and reviewer IDs, closure event ID, discussion ID and ordered
note IDs against values captured independently from CE.
After source cleanup a fresh GitCrab cluster imports the repository,
closed MR, both versions, resolved discussion, historical approval and
the manual closure event. Both readers compare the closing account,
event list and event detail against the private audit identity map.
The event time and the closure metric keep their original timestamps.

The CE 19.6.2 project export omits the state event ID, parent IDs and
source MR ID. GitCrab keeps the MR and reports each such event as
`unsupported` with reason `incomplete_provenance`. The metric alone
cannot identify a verified event. A strict audit requires an explicit
exception for the exact number of omitted events.

To preserve one manual close of a same-project MR, supply a
`resource_state_events` entry
from the same snapshot as `metrics.latest_closed_by_id` and
`metrics.latest_closed_at`. Keep the original `id`, `merge_request_id`,
`user_id`, `created_at` and `state` (`closed`). The actor must match the
metric. Supply explicit nulls for `issue_id`, `source_commit` and
`source_merge_request_id`. Both `close_after_error_tracking_resolve` and
`close_auto_resolve_prometheus_alert` must be false. Include its source ID under
`merge_request_state_events` in the strict manifest. An older archive
without this evidence leaves attribution unknown. An unchanged archive
can receive the missing proof once. Conflicting evidence, multiple events
and replays after local event deletion stop the import.

The check uses the REST positions only when the original and current
SQL position columns match. With the MR still present, strict reconciliation
must reject a missing version, an older patch changed without changing its
length, a second closure event and an unmapped closing actor. The author
and reviewer read the versions one per page and check the empty final page.
They read versions, notes and approval again after replay, backup and restore,
before any repairing write and after another replay. Both GitCrab
approval endpoints must show the same reviewer and timestamp. Only the
reviewer sees `user_has_approved: true`, and neither reader can approve
the closed MR. Both readers compare each version's commits, newest first,
with the separate CE REST capture. For every commit they check the ID,
parent IDs, title, author name and both author and committer timestamps.
They also check the mapped IDs of the MR author, note authors and
resolver, and the original resolution time.
On each server, both readers open the original discussion ID. The note
list must match the two comments in the resolved thread, in order. Each
direct GET must return the corresponding note using that server's note ID.
On GitCrab the outsider must still get 404 and the deleted branch
must stay absent. The `tagged_control`
result covers only this same-project case. It does not establish that
fork or unreferenced revisions can be migrated.

On the restored copy with active accounts, the reviewer removes the internal
note from the first confidential issue. Replaying both project exports must
leave that note absent and the second issue's note unchanged for both
readers. The outsider must still receive 404.

After both account snapshots, CE creates a separate active user with
a read-only API token. The check verifies the identity and empty project
membership list before and after the private reads. The `ce.outsider`
stage requires 403 or 404 for six issue endpoints and 22 MR
endpoints, including the tagged notes and approval. A 401 fails the check. This
user stays on the disposable CE instance and outside the exported
account inventory.

The job runs `tests/import_accounts.py --ce-snapshot` before the exact
`import_accounts::imports_account_snapshot_membership_and_restored_git_access`
test. The [additional checks](../tests/server/import_accounts/ce.rs) run
only with the private fixture directory supplied by this workflow. The
workflow requires ten checkpoints. Before the account is blocked, the
test restores a fresh copy. The author and owner must read both original
internal notes and their discussions before and after replay. The
`active-restored` checkpoint records this result. The other checkpoints
cover a missing package file, active access, blocked access, stale
inventory replay, restore after blocking, issue assignments, internal
discussion addresses, commit closure and replay on the blocked copy.
At every checkpoint that reads issues,
the owner checks the manual and commit closure event details and opens
the original CE discussion ID under the mapped project and issue IID.
The author must see the same note until blocked. The outsider must never
gain access. Before any replay can replace records,
it checks the restored data directly. At each read, a strict
`audit-project-export` compares the source issue, internal note, closure
event, label, milestone and both links to their live records. The REST
checks include label name and color, milestone IID, state and dates, and
the current assignments on the issue. The test matches the private identity map
to the REST IDs and checks authors, closure origin, dates, outsider denial
and package bytes by numeric project ID and renamed project path. Source
and target issue database IDs can differ. The final report includes
`active_restored` for the author check and `ce_outsider_denied_reads` for
the 28 source denials. It requires all ten checkpoints and the complete
`tagged_control` result before printing the revisions and binary digest.
The runner retains no raw fixture or credential artifacts.

Run `python3 -B qa/test-ce-import.py` for offline guard tests. These
controls alone provide no CE evidence. This scenario does not cover past
label or milestone changes, group metadata, import of fork reviews, SSH
rotation, upload and secure-file extraction, npm, or an
installation-wide access matrix.

### Tag pipeline and archived output

[Isolated CE tag pipeline import](../.github/workflows/ce-ci-history.yml)
is an independent manual workflow on `main`. Its
[driver](../qa/ce_ci_history.py) first requires the native CI history
regression to pass. It creates a private branch and tag with the same name
on different commits in a fresh pinned CE lab. The coordinator client
claims one job and uploads a known trace, ZIP archive and gzip JUnit
report. The archive expires after three days and the report after four.
The local Linux container and the driver share a clock. For each file,
subtracting its requested lifetime from the CE expiry must yield a time
within that upload's request and response window, allowing one microsecond
for SQL precision. The job expiry must match the last upload. No external
runner, shell executor or user-supplied script runs. The job compares the API
payloads with the SQL snapshot, captures the Git bundle and records
the installed artifact lock codes. An unarchived trace is reported to
the importer as a staged log with its own digest.

After saving that checkpoint, the [inventory check](../qa/ce_ci_inventory.py)
creates a second tag with an unclaimed build and a manual bridge. It
compares both pipelines and all three jobs with the independent project
inventory. Each variables request must return `200 OK` with `[]`. The
driver repeats the nested export to detect changes during capture.

The `full_project` report covers three read-only refusals. The complete
export must account for both unfinished jobs and the unsupported bridge
strategy. Omitting the second variable snapshot must add a missing-snapshot
error. Using only the first pipeline with the second inventory must expose
the missing pipeline, build and bridge. Target row counts and both ID
sequences must stay unchanged. Only the earlier checkpoint is imported.

The target must reject the missing ZIP in read-only preflight, accept
the complete capture and leave job and delivery counts unchanged in
both checks. The workflow verifies one imported job, the original
project, pipeline and job URLs, tag SHA, trace, ZIP and JUnit bytes,
outsider denial and rejection of retries and manual execution. On both
servers, a signed-in non-member must be able to read their own profile and
receive 404 for the private pipeline, pipeline variables, job list, job,
ZIP, report and trace.
Anonymous reads of each must return 401, 403 or 404. The driver compares
each file's expiry with the original SQL snapshot. The job must refer
to the correct pipeline and retain its status, stage, timestamps and
artifact expiry. The driver reads the imported state before replay, then
restarts the server to repeat the checks after replay. It performs both
checks again on a fresh restore so reimport cannot hide lost data. The
summary counts skipped index records separately.

This tag pipeline has no pipeline variables. CE must return `200 OK` with
`[]` when the owner reads them. A `404` stops the capture. Both preflight
reports must count one variable snapshot. GitCrab can return `[]` even
when the snapshot is missing, so the driver also checks for its encrypted
fingerprint in the import receipt before and after replay, including
after restore.

On GitCrab, the owner also reads `test_report` and `test_report_summary`
at each checkpoint. The single passing case must match the uploaded
JUnit fixture, and the summary must identify the original job. Both
endpoints must deny the signed-in non-member and anonymous reader.

After capture on CE and after restore on GitCrab, the owner deletes the
job artifacts. The ZIP and JUnit report must both return 404 while the
trace remains readable. A final replay on GitCrab must preserve this
deletion. Both GitCrab report endpoints must show zero cases and empty
suite lists after deletion and again after replay. These checks cover
one imported tag pipeline. Bridge import, nonempty variable snapshots and
automatic cleanup at expiry need separate runs.
Use `python3 -B qa/test-ce-ci-history.py` for offline failure controls.

The [CE 19.6.2 rehearsal on GitCrab `15c89158`](https://github.com/git-rust/git-crab/actions/runs/51999307278/job/160775520060)
preserved one ZIP and one trace through restore. Verifying JUnit bytes
from CE remains [open](https://github.com/git-rust/git-crab/issues/32).

In a separate [PostgreSQL test on GitCrab `94f65e4a`](https://github.com/git-rust/git-crab/actions/runs/52060101028/job/160973554876),
a Reporter downloaded the synthetic ZIP, JUnit report and trace after
restore. A non-member received 404 for all three. For a new job at the
same commit, the [coordinator response](https://github.com/git-rust/git-crab/blob/94f65e4a731f61a696ea8958f2e1068a6aaab239/tests/server/ci_history_import.rs#L1158-L1206)
included the current variable and excluded the historical key and value
from its variables. The test inspected the assignment without running the job.

### Private uploads, secure files and packages

Run [Isolated CE project file import](../.github/workflows/ce-package-import.yml)
manually on `main`. Its [driver](../qa/ce_package_import.py) requires
the native upload recovery and npm import regressions before opening
a fresh pinned CE lab. It creates a private project, two same-name
attachments, one secure file, one Generic package and two npm versions
with different tags. All six downloads must match the original bytes.
The sole publishing account supplies ownership where the API omits it.
The private checkpoint covers the lab's bounded API read window. No other
client writes files during capture. It cannot certify a production
freeze or inventory other projects and storage backends.

After CE cleanup the workflow imports the prepared files under the
original numeric project ID. The first npm import lacks its last staged
tarball and must leave no npm records. A new process retries with the
original bytes. The workflow repeats all imports, renames the project
and restores a backup to a fresh cluster. With the frozen and prepared
inputs moved aside, the owner must read all files and install both npm
versions while the former member remains denied. Only then can replay
begin. Secure file replay must fail while the key is withheld. Package and
file mappings must survive replay.

The workflow checks a second account on CE, the renamed candidate and
the restored copy. On each server the account must be denied before
joining, read every file as Maintainer, then lose access to the same
URLs on removal while its token remains valid and the owner can still read.
GitCrab also checks numeric web links and both project paths. Each npm
install uses an empty cache and disables lifecycle scripts. The final
replay checks that a deleted attachment and secure file stay deleted
and the other attachment still works.

Run `python3 -B qa/test-ce-package-import.py` and
`python3 -B scripts/test_prepare_migration_files.py` for offline failure
controls. Only the manual job can supply the paired evidence. It prints
counts and revision information, and keeps no raw file artifacts.

### Private project Runner rehearsal

Run [Isolated CE project Runner](../.github/workflows/ce-runner.yml)
manually on `main` on a GitHub-hosted Linux worker. It accepts no inputs.
The [driver](../qa/ce_runner.py) requires exactly one native pass for
each of `ci_history_import::preserves_imported_ci_history_and_artifact_permissions`
and `run_migration::stores::push::one_push_after_import_survives_restart_without_delivery_or_job_replay`.
These regressions check archived data and interrupted trace upload
using the coordinator protocol.

The independent client check builds an image containing the official
Linux amd64 Runner 19.6.0, revision `9e4c6b50`. The [gate](../qa/runner_gate.py)
pins the binary SHA-256 and Python image. Each shell execution gets a
fresh unprivileged container with no network, host mounts or Docker socket.
The filesystem is read-only except for temporary storage. A loopback
[adapter](../qa/runner_box.py) forwards framed requests over the
container's standard streams. The host allows only the lab coordinator,
the fixed project's Git reads and the expected job and artifact routes.
It checks the assigned project, pipeline, commit, job, protected branch,
masked variable and literal commands before passing a job to the Runner.
Any mismatch blocks the run. Never supply another repository or runner.

The [tag history fixture](../qa/ce_ci_history.py) first creates
the private `root/tag-history` project on pinned CE. A coordinator
client completes its tag pipeline with a synthetic trace and ZIP. No
executor runs that job. The driver saves the bundle and history, replaces
the tag configuration with the two trusted scripts and pushes that
commit once on CE and once after importing the bundle and CI history
into GitCrab.
Each side drains and revokes an idle project runner. With the producer
pending and its dependents still waiting, the driver checks that neither
an unrelated project nor a mismatched tag can claim it. It then registers
a matching replacement. A producer checks
out the pushed SHA and publishes it as an artifact. Its dependent consumer
must download the same ZIP in a separate container. The driver compares
the payload and traces, checks masking and outsider denial, and cancels
the untagged job. For each producer the adapter closes one connection
after the coordinator accepts the first nonempty trace upload. The
Runner must retry the same bytes. An overlapping retry must resume
from the coordinator's stored cursor. The driver checks the SHA-256
of each accepted trace against the raw job log, including after restart.
Each isolated loopback receiver must see one authenticated push to
protected `main`, from the archived SHA to the new SHA. The checkout SHA
and the only commit in the payload must both match the new SHA.
Before creating the CE hook, the lab verifies the saved restriction to
the receiver's exact address and port. It waits one configured application
settings cache interval plus one second for Puma and Sidekiq to expire
their process-local copies. The lab accepts intervals of 1 to 120 seconds.
After creating or updating a hook, the driver reads it back and checks
the receiver URL, ID and event flags. The `hook.create` marker reports
the HTTP status. For a recognized [CE 19.6.2 validation error](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/services/web_hooks/create_service_spec.rb#L60-116)
on HTTP 422, it also reports a fixed `validation` label (`url`, `branch_filter`,
`project` or `custom_headers`). The response body stays private. Creation runs
once per side. An unconfirmed subscription stops the rehearsal before the push.

On GitCrab a hook subscribes to job and pipeline events for the initial
history import and the replay after the live push. It subscribes only to
pushes during the live run. The server stops before each import. The
driver checks that the queues stay empty, the archived job cannot retry,
and CE rejects both the drained registration and the worker registration
when revoked. GitCrab must reject both registrations after import and
again after restart. The same push, hook and delivery records must survive
replay and restart. The driver matches the pipeline's push receipt, project,
branch and commit range to the stored delivery and reports only counts.
The restart must also preserve the job IDs, statuses,
project and pipeline IDs, stages, tags, trace digests and artifact digests.
On CE, after conversion and after restart, both the job list and the owner's
job detail must show the untagged job as canceled with no start time,
Runner or Runner manager. The non-member must read their own profile and
receive 404 for that job. The `archived_tag` report covers the single
historical job. The top-level pipeline, job, delivery and trace recovery
counts cover only the two new pushes. The converted inventory includes
both pipelines and all four jobs.

Use `python3 -B qa/test-ce-ci-history.py` and
`python3 -B qa/test-ce-runner.py` for offline controls. They
cannot establish that the real executor or webhook worked. A successful
manual run covers the fixed repository conversion and client sequence.
The interruption affects the upload connection while the Runner process
stays alive. Process recovery and migration of an existing installation's
Runner configuration remain unverified.
