# Enable Git over SSH

The default Docker Hub and host configurations publish only loopback HTTP. The SSH overlays add Git transport for the user `git` without enabling trial registration. Check that the selected release includes the overlay files. Keep the same Compose project and storage across upgrades.

## Choose a route

| Setting | Example | Meaning |
| --- | --- | --- |
| `DEPLOY_SSH_PORT` | `22` | Existing administrative SSH port, also configured in the deployment environment |
| `GITCRAB_SSH_PORT` | `12122` | Required host TCP port forwarding to the GitCrab listener on container port 2222 |
| `GITCRAB_SSH_BIND` | `127.0.0.1` | Default loopback bind for local testing or a separate host TCP forwarder |
| `GITCRAB_SSH_PUBLIC_PORT` | `2223` | Port advertised to clients if a forwarder or NAT changes it. Defaults to `GITCRAB_SSH_PORT` |

For a direct route, set the bind address to the intended interface IP, allow the Git port only for the intended clients and omit the public port override. With the example values above, configure a TCP forwarder from `code.example.org:2223` to `127.0.0.1:12122`. Caddy handles web HTTPS only. Keep the administrative port on its restricted management path. Never forward the database, administrative SSH or a proxy control endpoint through the Git route.

The clone hostname comes from `GITCRAB_DOMAIN` on the host or the hostname in `GITCRAB_PUBLIC_URL` on Docker Hub. Verify that DNS, IPv4 and any advertised IPv6 addresses reach the right listener. Preserve the old hostname and port when clients rely on them. If the old Git port conflicts with administrative SSH, arrange separate management access first or explicitly migrate client remotes.

For [host deployments](README.md#upgrade-an-existing-host), put the settings
in root-only `/etc/gitcrab/host.env` and set `DEPLOY_SSH_PORT` to the actual
management port. Install the reviewed deployment command and create the empty
root-owned marker `/etc/gitcrab/git-ssh`. The next deployment loads the
[host override](compose/host-ssh.yaml), which extends [hub-ssh.yaml](compose/hub-ssh.yaml).
It refuses a conflicting port or an existing public trial marker.

For [Docker Hub](dockerhub.md), use the two files from the verified image's
commit. Add the Git settings and `GITCRAB_PUBLIC_URL=https://code.example.org`
to the private environment file. Check for collisions with the administrative
port yourself. From the checkout root, use both files on every command.

```sh
docker compose --project-directory . -f deploy/compose/hub.yaml \
  -f deploy/compose/hub-ssh.yaml up -d --wait
```

For a standalone installation that already uses `compose.yaml`, keep its
directory, base filename and project name. Save the matching override beside
it as `hub-ssh.yaml` and run `docker compose -f compose.yaml -f hub-ssh.yaml up -d --wait`.

## Retain or rotate the identity

The service stores its unencrypted Ed25519 host key in `.forge-ssh-host-key` under `FORGE_REPOS`, normally `/var/lib/forge/repositories` on the persistent repositories volume. A missing key is generated on first SSH startup. Protect [offline snapshots](../docs/operations.md) as private keys. An independent restore recovers the identity at snapshot time.

Record the old Git service's trusted SHA256 fingerprint and retain its exact key securely before cutover. To preserve identity, install the authorized Git service key offline at the above path before opening the route. Use OpenSSH Ed25519 format, owner UID 10001 in the image and mode 0600. Keep management keys separate. If the old key is shared with administrative SSH, unavailable, incompatible or suspect, plan a deliberate rotation. With the service stopped and the previous identity secured, install a fresh service key and capture its public fingerprint through the trusted console. Publish the change through a trusted channel before changing clients. Never log private keys or store them in the checkout.

## Reproduce the packaged image test

On pull requests changing `deploy/`, the [Docker Hub workflow](../.github/workflows/dockerhub.yml) tests the local native image on GitHub-hosted Linux amd64 and arm64 runners. The pull request jobs use disposable Compose projects and synthetic keys. Manual dispatch of that workflow is reserved for publication.

To reproduce the test on a disposable Linux host with Docker Compose, Git, OpenSSH clients, Python, jq, OpenSSL and curl, run these commands from a clean checkout of the reviewed commit.

```sh
revision=$(git rev-parse HEAD)
export GITCRAB_IMAGE="gitcrab-ssh-check:$revision"
docker build --target native --provenance=false --tag "$GITCRAB_IMAGE" \
  --label "org.opencontainers.image.revision=$revision" .
docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$GITCRAB_IMAGE"
bash qa/test-image.sh
```

The test checks the actual published ports for the HTTP-only and SSH profiles. Both leave PostgreSQL internal. It creates accounts through the CLI without changing registration settings. The SSH probe checks the UI and REST URLs, a wrong pin, permitted and denied pushes and both nested repository paths after a rename. Revoked and expired user and deploy keys must fail. After independent restore a surviving read-only deploy key must clone the pushed commit into a fresh client and pass `git fsck`.

In the PR record the tested commit, platform and job links. Compare the URL, fingerprint and fetched commit on the `renamed`, `replaced` and `restored` lines within each job. Each run uses different keys and ports. Keep credentials, private keys and backups out of the report.

## Check the published path independently

A local image test leaves public DNS, forwarding and the published image digest to verify separately.

On an authorized test deployment, verify the release digest and run `bash deploy/check-https.sh code.example.org "$revision"` from the client network with the reviewed 40-character commit. For a private synthetic project, compare its **Code** menu's SSH clone URL with `ssh_url_to_repo` from authenticated `GET /api/v4/projects/:id`. Expect a URL such as `ssh://git@code.example.org:2223/lab/child/demo.git`. Check the expected fingerprint and port against the trusted console and TLS-verified `/help/instance_configuration` or authenticated `GET /api/account` (`ssh.fingerprint` and `ssh.port`).

Use a dedicated test identity and pin file. A key scan supplies a candidate only. Supply `expected` from the independent trusted source, `identity` as the test client's private key path and `url` as the verified advertised URL. Run in a private, empty test directory with paths free of spaces.

```bash
set -euo pipefail
umask 077
host=code.example.org
port=2223
pin=$(mktemp)
ssh-keyscan -T 5 -p "$port" -t ed25519 "$host" | grep -vE '^(#|$)' > "$pin"
test "$(wc -l < "$pin")" -eq 1
test "$(ssh-keygen -lf "$pin" -E sha256 | awk '{print $2}')" = "$expected"
export GIT_SSH_COMMAND="ssh -F /dev/null -i $identity -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile=$pin"
git ls-remote "$url" refs/heads/main
git clone "$url" work
git -C work fetch origin
```

Check the returned commit against the approved source. Only on the disposable project with an authorized writer, push a fresh test branch using `git -C work push origin HEAD:refs/heads/ssh-check`. Require a denial for the same operation on a fresh protected branch configured with no allowed pushers. Confirm its absence with `git ls-remote "$url" refs/heads/blocked`. Verify a read-only deploy key can fetch and cannot push. Retest the original URL after a rename. Keep a redacted record of the revision, image digest, network vantage point, URL, fingerprint, commit and results. Remove the disposable test pin after use.

## Client and service rollback

Before changing a client, securely save its original fetch and push URLs, SSH settings and matching `known_hosts` entries. Replace only the verified endpoint's pin during rotation. Use `git remote set-url origin "$url"` and update any separate push URLs. Keep strict checking enabled. On an unexpected mismatch, stop and investigate before reconnecting.

For rollback, stop new writes, reconcile accepted changes and follow the [recovery procedure](README.md#recover-after-a-failed-upgrade). With the server offline, restore the previous trusted Git key and routes, then verify the fingerprint out of band. Restore saved client URLs, SSH settings and corresponding pins. Repeat the strict read checks before reopening writes. To return to HTTP-only service, remove the host marker or omit the SSH overlay, recreate the app, close the TCP forward and verify that the project no longer advertises SSH. Keep the repositories volume.
