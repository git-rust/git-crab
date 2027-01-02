# Operate GitCrab

Use [Docker Hub](../deploy/dockerhub.md) for a prebuilt image or [the host deployment guide](../deploy/README.md) for an HTTPS proxy. In the native command examples, replace `gitcrab` with `target/debug/gitcrab` if you [built it locally](../README.md). Keep test installations separate from production data. See [migration from GitLab CE](migration.md) for the import procedure.

## Database requirements

For a new installation, use a fresh PostgreSQL database with `public` as the current, empty schema and a separate repository directory.

Migrations 401–403 establish the baseline schema, integrity constraints and initial settings. [Migration 404](upstream.md#application-settings-schema) creates an empty `application_settings` table. [Migration 405](../migrations/0405_project_references.sql) changes `project_id` in `badges`, `deploy_tokens`, `pages_deployments` and `snippets` to reference the numeric `projects.id`. [Migration 406](../migrations/0406_project_group_links.sql) does the same for `project_group_links` and [migration 407](../migrations/0407_integration_project_id.sql) for `integrations`. Group integrations keep a null `project_id`. Repository storage keeps its UUIDs.

[Migration 408](../migrations/0408_issue_projects.sql) adds a numeric `issues.project_id` and keeps the project UUID in `project_storage_id`. On `INSERT`, supply either ID and PostgreSQL fills in the other. An `UPDATE` that changes the project must set both IDs together. Both must identify the same project. UUID clients can use the `forge_issues` view, which exposes `project_storage_id` as `project_id`.

[Migration 409](../migrations/0409_feature_gates.sql) creates an empty `public.feature_gates` table with the GitLab CE 19.6.2 schema. GitCrab stores project feature flags separately and leaves them unchanged.

[Migration 410](../migrations/0410_namespace_settings.sql) requires `pg_trgm` in `public` for the index on `compliance_management_frameworks`. It blocks writes to `namespaces` while copying settings into `namespace_settings`. Each namespace needs both `created_at` and `updated_at`. An unknown `jobs_to_be_done` value stops the migration.

Synchronization runs only from `namespaces` to `namespace_settings`. For users and groups, the trigger copies new rows and propagates changes to `archived`, `default_branch_name`, `allow_mfa_for_subgroups`, `setup_for_company` and `jobs_to_be_done`.

Direct edits to `namespace_settings` leave the corresponding fields in `namespaces` unchanged. The Groups API reads `default_branch_name` from `namespace_settings`. Omitting `default_branch` on update preserves that value. Sending `null` clears it.

[Migration 411](../migrations/0411_group_archived.sql) changes `forge_group_archived` to read `namespace_settings.archived` for the group and its ancestors. If any of those rows is missing, the function treats the group as archived to block writes.

[Migration 412](../migrations/0412_namespace_details.sql) copies timestamps, descriptions and deletion marks from `namespaces` into `namespace_details`. A trigger copies new namespaces and subsequent changes to the description and deletion mark. GitCrab still schedules purges from `namespaces.deletion_marked_at`. Editing `namespace_details.deletion_scheduled_at` alone cannot trigger a purge.

The Groups API and dashboard read group descriptions from `namespace_details`. A group update that changes the stored text clears `description_html` and `cached_markdown_version`. Omitting the description or resubmitting the same text preserves both.

[Migration 413](../migrations/0413_project_namespaces.sql) assigns each project a unique `projects.project_namespace_id`. The parent `projects.namespace_id` identifies the owning user or group. Transfers change the parent and preserve the project namespace ID. Project namespaces have `namespace_details` rows. Only user and group namespaces have `namespace_settings` rows.

Let GitCrab allocate the ID and update the namespace through the project. Supplying an ID on insert or reassigning it fails. Deleting a project namespace directly cascades to the project.

[Migration 414](../migrations/0414_features.sql) creates an empty `public.features` table with a unique key for each feature. It preserves existing `feature_gates` rows and their ID sequence.

[Migration 415](../migrations/0415_issue_namespaces.sql) fills `issues.namespace_id` from `projects.project_namespace_id`. Each issue requires a project. GitCrab rejects group-only issues and conflicting namespace IDs. Transferring a project preserves its issues’ namespace ID. Moving an issue to a different project updates that ID.

Databases from before migration 401 have no in-place upgrade path. Keep the original release, database, repositories and [verified backups](#backup-and-restore) together. If startup rejects the schema, check `DATABASE_URL` and the selected volumes. Never clear a database or edit `public._sqlx_migrations` to force startup.

On restart, GitCrab checks the applied versions and checksums. A compatible build preserves that history and applies only pending migrations. If any of migrations 405–408, 410, 412–413 or 415 are pending, [schedule offline maintenance](../deploy/README.md#upgrade-an-existing-host) before restarting.

## Build a local instance

Follow [Build with Compose](../README.md#build-with-compose) from the checkout
root. To change the loopback ports before startup, set `FORGE_HTTPS_PORT` or
`FORGE_SSH_PORT` in `.env`. Run `docker compose ps` to inspect the services.

Once Caddy has generated its local certificate, copy the public CA and check readiness. Adjust the URL if you changed the port.

```sh
docker compose exec -T proxy \
  cat /data/caddy/pki/authorities/local/root.crt > forge-local-ca.crt
curl --fail --cacert forge-local-ca.crt https://localhost:3443/health/ready
docker compose exec -T app gitcrab create-user alice
```

Trust this CA in your test browser and point Git at it with `GIT_SSL_CAINFO` or `http.sslCAInfo`. The default build includes the [GitLab CE frontend](ce-assets.md).

## Sign-in and credentials

Save the token from `create-user` in a secret store for API access and Git over HTTP. To replace an account's legacy token, run `gitcrab rotate-token alice` against the same `DATABASE_URL`. The old token stops working. Capture the replacement from standard output without logging it.

For browser sign-in, set a password of 12 to 1,024 UTF-8 bytes. Changing the password revokes the user's web sessions and remembered logins. In Bash, run the following commands and open `/users/sign_in`.

```bash
read -rs -p 'Browser password for alice ' password
printf '\n'
printf '%s\n' "$password" | docker compose exec -T app gitcrab set-password alice
unset password
```

For a native process, run `gitcrab set-password alice` on the right side of the pipe. Use the same executable and database as the running server.

To investigate a password login, match the response's `X-Request-Id` with the `correlation_id` in the `password_login` JSON event on standard error. Check the UTC time and `outcome`. Restrict access to logs and keep credentials, cookies and raw request bodies out of incident reports.

## Keep existing Compose volumes

Reuse volumes only when the build supports the [installed schema](#database-requirements).
Run Compose from the checkout root. Keep the same project name, environment
files and database password. Check the original name with `docker compose ls --all`.
If the directory name changes, pass `-p` with that name on every command.
Keep an existing `COMPOSE_PROJECT_NAME` or `-p` override. The project name
determines the prefixes of `database`, `repositories` and, with Caddy, `caddy_data`.
The `down --volumes` option deletes these volumes.

| Mode | Old command or option | Replacement |
| --- | --- | --- |
| Checkout build | `docker compose -f compose.native.yaml up --build -d` | `docker compose up --build -d --wait` |
| Published image | `docker compose -f compose.hub.yaml` | `docker compose --project-directory . -f deploy/compose/hub.yaml` |
| Installed host | `docker compose -p gitcrab -f compose.host.yaml` | `docker compose -p gitcrab --project-directory . -f deploy/compose/host.yaml` |
| Optional overlays | `-f compose.NAME.yaml` | Append `-f deploy/compose/NAME.yaml` after the base file |

Use the same overlays in the same order. For a published image, `hub-ssh`
adds [Git SSH](../deploy/git-ssh.md) and `ce-assets` mounts [external assets](ce-assets.md).
Hosts use `host-ssh` or `host-trial` (registration and Git SSH), plus
`host-assets` for external assets. Keep the host arguments
`--env-file /etc/gitcrab/host.env --env-file revision.env` and
[update the installed deployment command](../deploy/README.md#upgrade-an-existing-host)
before redeploying. If you saved the published image configuration as
`compose.yaml` in a separate directory, keep that file and project name.

[Back up first](#backup-and-restore). Compare the volume names in
`docker volume ls` before and after the restart. Check an existing project,
its Git refs and permissions [before resuming writes](#verify-an-upgrade-or-recovery).

## Monitor availability

| Probe | What to check |
| --- | --- |
| `/health` or `/-/liveness` | An HTTP 200 confirms that the process responds. |
| `/health/ready` or `/-/readiness` | Require HTTP 200 with `database` and `storage` both true. HTTP 503 identifies a failed database query or repository storage write. |
| `/-/health` | A direct loopback request returns `GitLab OK`. Other TCP peers receive 404. |

Check readiness through the public route and on the host. When the deployment sets `GITCRAB_REVISION`, compare the `x-gitcrab-revision` response header with the release commit. For Prometheus, configure separate [Blackbox Exporter](https://github.com/prometheus/blackbox_exporter) probes for readiness and liveness. Disable redirects and alert on non-200 responses and connection failures.

If GitCrab loses its PostgreSQL maintenance connection, the process exits. Restore database access and check GitCrab after restart. For a planned database switch, stop writes and confirm the replica replayed the primary's last flushed WAL position before promotion. Fence the old primary, point `DATABASE_URL` at the new primary and keep the matching repository storage. Check recently acknowledged writes and Git refs before reopening access. An asynchronous replica may lack committed writes.

### Monitor worker progress

An instance administrator can read `GET /api/v4/admin/worker_status` with an API credential. Poll every 30 seconds. The public probes keep their existing responses. Use the same synthetic correlation ID in your monitoring system for related alerts. Do not copy tokens, URLs, job output or project names into alert labels.

The snapshot includes the phase, sample time, most recent database lease check and occupied Git transfer slots. Each queue reports depth, oldest pending age, retries, terminal failures, successful cycle time, cycle errors, unresolved delivery claims and a state. Timestamps are Unix seconds. A null successful cycle time means no cycle has succeeded since startup. Cycles measure the worker loop. A successful poll can still leave an individual delivery unresolved.

| Queue | Work counted | No successful cycle for |
| --- | --- | --- |
| `push` | Pending and prepared Git receipts | 180 seconds |
| `ci` | Pending Runner jobs, plus running jobs in the separate `running` field | 90 seconds |
| `ci_child`, `ci_merge_request` | Pending child triggers and unfinished merge request pipeline requests | 120 seconds |
| `ci_delayed`, `schedule` | Due delayed jobs eligible for another attempt and active schedules past their next run | 90 seconds |
| `webhook`, `system_webhook`, `mail`, `integration` | Pending project hooks, system hooks, thread notifications and integration deliveries, including retry backoff | 60 seconds |
| `rebase` | Open merge request rebase requests | 120 seconds |
| `export`, `housekeeping` | Unfinished exports and due repository maintenance tasks | 300 seconds |
| `removal`, `package_cleanup`, `registry_cleanup` | Committed repository removals, due package and file deletions, and due container repository cleanups | 180 seconds |

- `starting` covers the first cycle. `idle` means a recent cycle found no backlog. `pending` covers queued work and recent delivery claims. `running` identifies executing CI jobs when no Runner jobs are waiting. `disabled` identifies container registry cleanup without a configured signer and API endpoint. `partial` means an incomplete scan found no pending work.
- `stalled` means the worker exceeded the cycle limit above or eligible work has waited longer than 300 seconds. `runner_wait` identifies pending Runner work older than 300 seconds while CI cleanup runs. Delivery age starts at its next attempt time, including retry backoff. Manual jobs and future schedules are excluded.
- `uncertain` counts outbound claims without confirmed outcomes, including in-flight handoffs and records whose queue row is gone. It can overlap depth. `oldest_uncertain_age_seconds` measures the oldest claim. After 60 seconds, `reconcile` signals a potential lost acknowledgement. A failed worker heartbeat takes precedence. For integrations these outcome fields cover mail handoffs only.
- Cycle errors and push retries count unsuccessful passes since startup. Git receipts remain retryable. Delivery retries and delayed job denials describe queued work. CI retries and final failures cover the latest 1,000 attempts. Hook failures count non-2xx outcomes in the latest 1,000 events. Export and mail failures cover the latest 1,000 completed exports or highest 1,000 delivery IDs per destination. Rebases sample 1,000 review records. Windows can change in either direction. Queues without recorded terminal outcomes report zero.
- Operators share a two-second sample. Each SQL statement has a 750 ms budget. Pending, running and uncertain counts each sample up to 1,001 entries per queue. The disk scan stops after 2,048 directory entries. With `truncated=true`, counts and ages are lower bounds. HTTP 503 on this endpoint means the sample was unavailable. Check storage and database latency before increasing polling.

| Signal | Operator response |
| --- | --- |
| Two consecutive stalled samples or rising cycle errors | Check the affected worker's logs, database connectivity and receiver availability. Retain pending push receipts. After fixing the cause, watch the next cycle, depth and oldest age. Restart under supervision if cycles do not resume. Check delivery history before resending a failed webhook. |
| Reconciliation requested or aging claims after restart | Preserve the queue and independent receiver records. Compare [effect identities and receipts](migration.md) in a controlled maintenance window before releasing retries. Never assume a timeout means a delivery failed. Verify the uncertain count falls after resolution. |
| Runner wait persists for five minutes | Compare job tags and protected-ref rules with online, unpaused Runners. Check resource group contention, executor capacity and polling connectivity. Restore capacity and verify that the oldest job starts. |
| All Git transfer slots stay occupied or storage checks fail | Check free bytes, inodes, filesystem latency and mount permissions. Pause incoming imports and expand or repair storage. Preserve receipts and repositories. Verify a new write and fetch before reopening traffic. |
| Lease probe stops or the process exits | Fence duplicate writers, restore PostgreSQL connectivity and restart with the matching repository volume. Confirm a fresh lease timestamp and draining queues before resuming traffic. |

### Recognize a maintenance hold

Run `gitcrab worker-status` against the target database using the database owner or an operator with `pg_read_all_stats` and SELECT access to `public.forge_cutover`. It only reads PostgreSQL metadata and the checkpoint UUID. It never acquires the maintenance lease, opens storage or migrates a database. This works even before a fresh restore has created any tables. Record the timestamp and checkpoint UUID in the private incident record. Avoid using UUIDs as metric labels.

| Phase | Interpretation |
| --- | --- |
| `serving` | A serving process holds a shared lease. Confirm readiness and live progress separately. |
| `backup`, `restore`, `import`, `key-rotation` | An exclusive operation is active. All serving workers are expected to pause. The checkpoint field is null during restore until the operation releases its lease. |
| `freeze`, `verify`, `validate`, `effects`, `resume` | A [cutover operation](migration.md) holds the lease. Wait for successful completion and compare the durable checkpoint. |
| `frozen` | A committed write fence survives process restarts and restores. Confirm the UUID on each copy. All serving workers stay paused. |
| `stopped`, `unknown` | No serving lease or confirmed maintenance phase. Check for an interrupted operation or unexpected lock holder and investigate missing probes. |

During `cutover validate`, the administrator endpoint runs on the isolated listener. It returns `phase=validate`, `workers_paused=true`, the checkpoint, zero transfer capacity and `state=paused` for every queue. Age and depth stay observable without starting workers or recording a successful cycle. A normal serving snapshot reports `workers_paused=false`.

Suppress worker alerts only when `workers_paused=true` agrees with an approved maintenance window. Session names are observational and cannot establish authorization. An external write freeze before the offline command starts requires a separate maintenance record. A missing lease never proves a successful restore. Check the command result, verify storage and complete the recovery checks below before restarting. Confirm a fresh lease timestamp and successful cycles on the approved side. Keep the source fenced.

## Backup and restore

Stop GitCrab and all writers. Keep PostgreSQL running. Use the source instance's `DATABASE_URL` and exact repository directory. Install matching PostgreSQL client tools, including `pg_dump` and `pg_restore`, and Git. Choose a new backup directory outside the repository tree.

```sh
gitcrab backup --repos ./repositories --destination ./backup &&
gitcrab verify-backup --source ./backup --git-fsck
```

Protect snapshots as secrets. They include the database and repositories, plus the SSH host key and CI encryption key when present. Store a protected copy off the host. For an external Container Registry, stop registry writes at the same point, save the registry metadata database and blob storage together, and retain its signing configuration separately.

`verify-backup` can check older snapshots even when `database_schema` is missing. Both `restore` and `restore --resume` require a manifest that declares a migration version included in this build. Keep the original manifest intact.

Restore a trusted snapshot in isolation first, using the release that created it. Set `DATABASE_URL` to a new, empty database with `public` as the current schema. Choose a repository directory that does not exist.

```sh
gitcrab restore --source ./backup --repos ./restored-repositories
```

If PostgreSQL rolled back after GitCrab placed the repositories, verify the database is empty and retry with the same snapshot and directory. GitCrab compares the existing files with the snapshot.

```sh
gitcrab restore --source ./backup --repos ./restored-repositories --resume
```

If restoration committed but collecting planner statistics failed, run `ANALYZE` on the restored database and verify its contents before serving requests.

### Restore with Compose

Use a fresh Compose project and free ports. Mount the verified backup volume read-only. The example assumes the named volume `forge-backup` contains `snapshot` and that UID 10001 can read it. The repositories volume already exists at its mount point, so choose a new child directory for both restore and startup. Save this override as `compose.restore.yaml`.

```yaml
services:
  app:
    environment:
      FORGE_REPOS: /var/lib/forge/repositories/restored
```

Run these commands in the checkout matching the original release. Wait for a successful `pg_isready` before restoring. Start the app only after `restore` succeeds.

```bash
restore=(docker compose -p forge-fallback -f compose.yaml -f compose.restore.yaml)
"${restore[@]}" up -d --wait db &&
"${restore[@]}" exec -T db \
  pg_isready -h 127.0.0.1 -U forge -d forge &&
"${restore[@]}" build app &&
"${restore[@]}" run --rm --no-deps -T \
  -v forge-backup:/rehearsal-backup:ro app restore \
  --repos /var/lib/forge/repositories/restored --source /rehearsal-backup/snapshot &&
"${restore[@]}" up -d --no-build
```

### Verify an upgrade or recovery

Before changing builds, check [schema compatibility](#database-requirements), take a verified offline snapshot and record the release, branch and tag IDs, project IDs and sample permissions. If the old release cannot use the new schema, restore the pre-upgrade snapshot into separate storage with the old release. Reconcile any writes since the snapshot before switching traffic.

Check readiness, sign-in, Git refs over HTTPS and SSH, and access for an owner, a reader and an outsider. Verify representative LFS objects, attachments, packages and CI artifacts by digest. For an external registry, test pulling by tag and digest and check that unauthorized clients cannot read private images.

<a id="run-the-packaged-upgrade-rehearsal"></a>

### Rehearse a packaged restart and recovery

Run [the same test as the image workflow](../qa/test-upgrade.sh) on an isolated Linux Docker daemon with Bash, Git, curl, jq, OpenSSL, GNU Coreutils and tar. Use a clean checkout at the candidate commit. The following example tests a local build. For a published candidate, pull its verified index by digest and set `GITCRAB_IMAGE` to that reference instead.

```bash
revision=$(git rev-parse HEAD)
export GITCRAB_IMAGE="gitcrab-rehearsal:$revision"
docker build --target native --provenance=false --tag "$GITCRAB_IMAGE" \
  --label "org.opencontainers.image.revision=$revision" .
bash qa/test-upgrade.sh
```

The test pins PostgreSQL 17 and Distribution by digest. It resolves the candidate to a local image ID before starting any services. Record the printed image IDs, architecture, source revision, schema version and measurements with the release. All data is synthetic. The test publishes random loopback ports and removes its own volumes on exit. Keep shell tracing off to protect temporary credentials.

1. On a fresh candidate installation, create a private project, a branch and tag, a masked CI variable, an LFS object, an upload, a generic package and a completed job with a trace and ZIP. Exercise the Runner HTTP endpoints directly. Push an OCI manifest to a separate filesystem registry.
2. Stop writers, verify the complete migration sequence for this build (401–415) and save every applied version and checksum. Run an offline backup and verify it with `verify-backup --git-fsck`. Save the registry files and token issuer separately at the same checkpoint.
3. Restart the same candidate on its original volumes, verify the migration history, permissions and contents and make an authenticated write. The test temporarily records a synthetic future migration **only in the disposable database** and checks that startup fails without changing the history or losing the write.
4. Restore the candidate from the read-only backup on another Docker network with fresh volumes. Exercise a full temporary filesystem, an interrupted restore after file publication, a missing registry archive and a wrong CI key. Resume the matching restore and verify the original migration history and absence of the later write. Compare refs, the SSH fingerprint, decrypted value, downloaded bytes and access for an owner, a reporter and an outsider. Fetch the OCI manifest by tag and digest and compare the blob before accepting a new authenticated write.

Backup size includes the database dump, repositories, keys and external archive. Restored size combines PostgreSQL database size and the apparent size of the restored files. Backup time covers snapshot creation. Resume time covers registry extraction and the resumed GitCrab restore. Recovery time starts with the interrupted restore and ends at the first successful authenticated project creation, including failure checks, service startup and verification. These timings describe a small test fixture. Measure your own recovery window on an isolated copy before planning maintenance.

## Rotate keys

**Git SSH host key.** Record the trusted fingerprint from `/help/instance_configuration` or authenticated `GET /api/account`. Stop GitCrab and secure the old `.forge-ssh-host-key` from the repository root. Install a new unencrypted Ed25519 private key there, owned by the service user with mode `0600`. Restart GitCrab and verify the new fingerprint through a trusted channel before updating clients' `known_hosts`. Keep strict host key checking enabled. To roll back, stop GitCrab and restore the previous key. A snapshot also restores the host key from its own point in time.

**CI encryption key.** Stop GitCrab, take a verified backup and confirm PostgreSQL has `fsync=on`. Use the same database and repository root.

```sh
gitcrab rotate-ci-variable-key --repos ./repositories
```

The command re-encrypts CI and webhook secrets and commits their key fingerprint before replacing `.forge-ci-variable-key`. Replacing the key file by hand can prevent startup. After an interruption, keep `.forge-ci-variable-key-next` with mode `0600` and repeat the command with `--resume`. After restart, verify readiness and access to the stored values without logging secrets.
