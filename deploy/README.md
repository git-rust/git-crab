# Deploy GitCrab on a Linux host

Use a dedicated test host and new volumes. A [fresh installation](../docs/operations.md#database-requirements) applies migrations 401–415 to an empty `public` schema in a new database. Use separate repository storage. Keep the old installation and its verified backups intact.

Migration 410 creates `pg_trgm` in `public` if absent. For a custom PostgreSQL server, check that `pg_available_extensions` lists `pg_trgm` before installation, upgrade or restore. If the migration role lacks `CREATE` on the database, ask a database administrator to run `CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;` in the target database first. This command leaves an existing extension in its original schema.

Use a [published image](../docs/releasing.md#rehearse-and-publish) for a tested commit on `main`. The host accepts one full commit ID on standard input. It checks the revision against a fresh clone, pulls the corresponding Docker Hub tag and checks its revision label. It pins the image digest in the release directory. Protect `main` and review changes to the Dockerfile, Compose configuration and deployment code. A change to those files can affect the entire host.

## First installation behind a running Caddy container

The **GitCrab installation** workflow on `main` with the default **install** operation supports a new stack beside an existing site. Use it once, with a reviewed release and an unused hostname that points to the host. The server needs a single Caddy container publishing 443, a bind-mounted `/etc/caddy/Caddyfile`, a local Caddy admin endpoint, a free loopback port 3030, at least 1 GiB available memory and 4 GiB free disk space. The installer refuses unrelated GitCrab resources. It can finish routing the same initial release if an interrupted setup already started the containers. Run `bash qa/test-install.sh` to test the proxy checks and rollback with a disposable Caddy container.

Supply the published commit, reviewed Docker Hub index digest, public domain, SSH port and trusted public Ed25519 host key without a comment. Workflow inputs are public. Keep the private key in the `production` secret `DEPLOY_SSH_KEY`. This initial installation requires administrative SSH access as root. Verify the destination, host key, workflow code, revision and digest before approving the environment. Supply the existing site name as well to check it before and after the Caddy reload. The workflow checks the SSH host key before requesting access to the secret. It accepts a previously tested release only if subsequent changes are confined to the listed deployment checks, workflows and documentation.

The installer fetches the Compose files and the upgrade command. It pulls both images, starts new volumes, disables self-registration, checks the local login page and connects the existing proxy to `gitcrab_edge`. It appends one site and reloads Caddy. If the local HTTPS check fails it restores the original Caddyfile. The runner checks public HTTPS separately. Inspect `/var/tmp/gitcrab-install.*/install.log` and the saved `original` on the host if anything fails. A partial installation keeps its data. Inspect it before retrying.

To check an existing site without SSH, choose **Deploy GitCrab → verify-https**. Supply the public domain and the full release commit. The runner verifies the certificate, revision, database, storage and sign-in page without opening the production environment.

After installation, persist `gitcrab_edge` as an external network in the proxy's Compose project before recreating that container. Provision accounts privately. Replace the initial SSH credential in GitHub with the restricted deployment identity below for upgrades.

## Open an empty installation for public testing

Select **open-trial** in **GitCrab installation** on the tested, published `main` revision. Use the same host and key inputs as the first installation. The workflow requires a closed bootstrap instance with no accounts, pending requests or projects, an unchanged database schema and a free TCP port 2223. It replaces only the web container. Review the workflow before approving access to `production`.

Registration at `/users/sign_up` on your own host accepts a username and password. Users can sign in immediately. The trial ignores supplied email addresses, so registration cannot claim an email invitation. Password recovery by email is unavailable. Use disposable data. Trial accounts have no administrative privileges, can create groups and can own up to ten personal projects or the instance limit, whichever is lower. The server accepts at most 20 new accounts per minute across the instance. Monitor disk use and memory while testing.

The [trial overlay](compose/host-trial.yaml) publishes Git SSH on port 2223 alongside HTTPS. It enables npm packages from multiple projects in a namespace and applies package protection to deletion. A separate Pages domain, mail service, OCI registry and isolated CI runners require their own setup. Do not execute public jobs on the application host.

To stop new signups, disable sign-up in the instance settings. An operator can also run the following command as root on the host.

```bash
cd /var/lib/gitcrab-deploy/current || exit 1
docker compose --project-directory . --env-file /etc/gitcrab/host.env --env-file revision.env -p gitcrab \
  -f deploy/compose/host.yaml -f deploy/compose/host-trial.yaml exec -T --interactive=false db \
  psql -X -U gitcrab -d gitcrab -v ON_ERROR_STOP=1 \
  -c 'UPDATE instance_settings SET signup_enabled=false WHERE singleton'
```

The marker `/etc/gitcrab/public-trial` keeps the overlay active on upgrades. To return to manual approval, close signup, remove that marker and redeploy without the overlay before reopening registration. Existing accounts keep their access.

## Configure the host manually

Install Git, util-linux, OpenSSL, Docker and Docker Compose v2.40.3 or newer. Run the following commands from a reviewed checkout as the host administrator. Replace `code.example.org` with your public DNS name. The commands refuse to replace an existing environment file. Reserve the Compose project name `gitcrab` for this deployment. Its volumes hold a new database and new Git repositories.

```bash
install -d -m 700 /etc/gitcrab
(
  set -euC
  umask 077
  {
    printf 'GITCRAB_DB_PASSWORD=%s\n' "$(openssl rand -hex 32)"
    printf 'GITCRAB_DOMAIN=code.example.org\n'
  } > /etc/gitcrab/host.env
)
```

The default test limits are 512 MiB for the app and 320 MiB for PostgreSQL. Check available memory, CPU and disk space first. Set `GITCRAB_APP_MEMORY` or `GITCRAB_DB_MEMORY` in the host file to adjust the limits. Set `GITCRAB_HTTP_PORT` if port 3030 is taken. By default the application leaves both administrative and Git SSH ports untouched. To enable Git transport without trial registration, follow the [SSH routing, identity and rollback guide](git-ssh.md).

The image includes the [GitLab CE frontend](../docs/ce-assets.md). For an external asset package, place it in `/opt/gitcrab/ce-web` and grant read access to UID 10001. Run `bash qa/test-host.sh` to check both proxy modes with and without the external package.

## Upgrade an existing host

Only redeploy on an existing host if the target build verifies its migration
history. Preserve all applied versions and checksums. For a database that
predates 401, use a separate host for the new installation.
The deployment command uses `-p gitcrab` to reuse `gitcrab_database`,
`gitcrab_repositories` and the optional `gitcrab_caddy_data` volume.

Schedule an offline maintenance window before applying any of migrations 405–408, 410, 412–413 or 415.
Stop traffic, pause all writers and let active transactions finish before the upgrade.
Keep writes paused until all pending migrations commit.

Migration 405 rewrites
`badges`, `deploy_tokens`, `pages_deployments` and `snippets`. Migration 406
updates `project_group_links` and migration 407 rewrites `integrations`.
Migration 408 backfills numeric project IDs in `issues`.
Exclusive locks block reads and writes on `projects` and the affected tables
until commit.
Reserve disk space for the rewritten tables, rebuilt indexes and WAL.

Migration 410 takes a `SHARE` lock on `namespaces`, blocking writes until commit.
Migration 412 backfills `namespace_details` before installing the trigger that copies
subsequent changes from `namespaces`.
Migration 413 locks `namespaces` and `projects` against reads and writes until
commit. It updates every project and creates a namespace and a details row
for each. Allow space for these rows, the unique index and WAL.
Migration 415 blocks reads and writes on `projects` and `issues` until commit.
Allow space for the issue namespace backfill, the unique index on
`(namespace_id, iid)` and WAL.

The forced SSH command lives outside the checkout. Install it as root from
a reviewed checkout on the host before staging the first release or replacing
an older command that expects Compose files at the root.

```bash
install -o root -g root -m 0755 deploy/gitcrab-deploy /usr/local/sbin/gitcrab-deploy
```

Keep the existing `/etc/gitcrab/host.env`, Caddy profile and SSH or trial
marker.
[Verify the backup and project name](../docs/operations.md#keep-existing-compose-volumes)
before running the [restricted deployment](#restrict-deployment-access).

## Stage the first release and connect the proxy

After the Quality and Docker Hub runs succeed for the same reviewed commit, start it from a checkout of that commit on the host.

```bash
git rev-parse HEAD | /usr/local/sbin/gitcrab-deploy
curl -fsSi http://127.0.0.1:3030/health/ready
docker stats --no-stream
```

Check the `x-gitcrab-revision` header and the database and storage flags before changing any public route. A running site's data stays in its own volumes. Switching a live domain to this empty deployment will hide the old site's data from its users. Keep the existing route until you have verified migration and rollback, or use a separate test domain.

- For a proxy on the host, preserve the request host and forward to `127.0.0.1:3030`.
- For a containerized proxy, add the external network `gitcrab_edge` to the proxy service in its own Compose project, keeping its existing networks. Route the test domain to `gitcrab-web:3030`. If the proxy uses an outbound HTTP proxy, append `gitcrab-web` to its existing `NO_PROXY` and `no_proxy` lists. The database stays on `gitcrab_default`. The proxy container's loopback address points back to the proxy itself.
- On a dedicated host with free ports 80 and 443, set `COMPOSE_PROFILES=https` in the host file before staging. Caddy obtains a certificate for the configured public DNS name.

Save the old proxy configuration. Validate and reload the proxy, then check the HTTPS response for the same revision. Revert the route if the result differs. The deploy command never changes an external proxy.

## Restrict deployment access

Use a dedicated `deploy` account with no Docker group membership. Install its **public** Ed25519 deployment key in `~deploy/.ssh/authorized_keys` with this prefix on the same line.

```text
restrict,command="/usr/bin/sudo -n /usr/local/sbin/gitcrab-deploy" ssh-ed25519 PUBLIC_KEY_DATA gitcrab-actions-deploy
```

Use `visudo` to allow just the installed command with no arguments. Keep the script, configuration and release directories writable only by root.

```text
deploy ALL=(root) NOPASSWD: /usr/local/sbin/gitcrab-deploy ""
```

Create a GitHub environment named `production`. Limit deployments to the `main` branch and require a reviewer. Store the private key in the environment secret `DEPLOY_SSH_KEY`. Set these environment variables.

| Name | Value |
| --- | --- |
| `GITCRAB_DOMAIN` | Public DNS name used by SSH and HTTPS, without a scheme |
| `DEPLOY_SSH_PORT` | Administrative SSH port |
| `DEPLOY_KEY_FINGERPRINT` | Optional SHA256 fingerprint from `ssh-keygen -lf deploy.pub` for the authorized deployment key |
| `DEPLOY_HOST_KEY` | Trusted contents of `/etc/ssh/ssh_host_ed25519_key.pub` from the server console |

Run **Deploy GitCrab** on `main` with the default **check-key** option. It derives the public fingerprint without connecting to the server. Compare it with the authorized key. Select **deploy** explicitly after Quality and Docker Hub succeed. The runner needs a route to the configured SSH endpoint. A private VPN connection in a development environment does not give GitHub-hosted runners access to it. For a private host, use an authorized machine with access to that network and a trusted host key to send the reviewed revision directly.

```bash
git fetch origin main
git rev-parse origin/main | ssh -T -o StrictHostKeyChecking=yes -i "$DEPLOY_KEY_FILE" -p "$DEPLOY_SSH_PORT" "deploy@$GITCRAB_DOMAIN" /usr/local/sbin/gitcrab-deploy
curl --fail --show-error --include "https://$GITCRAB_DOMAIN/health/ready"
```

Check that both `database` and `storage` are true and `x-gitcrab-revision` matches the reviewed commit. Open `/users/sign_in` and verify the expected user interface.

## Recover after a failed upgrade

The host keeps its last successful checkout in `/var/lib/gitcrab-deploy/current` and its predecessor in `previous`. A failed application health check leaves these links unchanged. Inspect the app and database logs before changing anything. A failed readiness check can follow a completed schema migration.

If the old server supports the current schema, select the last working checkout and reuse its image and volumes. Use `previous` if the new version passed the local check but failed external verification.

```bash
cd /var/lib/gitcrab-deploy/current || exit 1
prefix=deploy/compose/
if [[ ! -f ${prefix}host.yaml ]]; then prefix=compose.; fi
files=(-f "${prefix}host.yaml")
if [[ -f /etc/gitcrab/git-ssh ]]; then
  files+=(-f "${prefix}host-ssh.yaml")
elif [[ -f /etc/gitcrab/public-trial ]]; then
  files+=(-f "${prefix}host-trial.yaml")
fi
if [[ -d /opt/gitcrab/ce-web ]]; then
  export FORGE_STOCK_ASSETS_DIR=/opt/gitcrab/ce-web
  files+=(-f "${prefix}host-assets.yaml")
fi
docker compose --project-directory . --env-file /etc/gitcrab/host.env --env-file revision.env \
  -p gitcrab "${files[@]}" up -d --no-build --wait
```

For an incompatible schema, stop writes and [restore the matching pre-upgrade database and repositories](../docs/operations.md) into separate storage. Keep the failed installation available for diagnosis. The deploy command never removes volumes.
