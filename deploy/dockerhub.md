# Run GitCrab from Docker Hub

The [Docker Hub workflow](../.github/workflows/dockerhub.yml) publishes the same GitCrab version for Linux amd64 and arm64. Check the [published tags](https://hub.docker.com/r/ruthercode/gitcrab/tags) before installing. Docker picks the matching architecture. You need Docker with Compose, curl and OpenSSL.

## Start a new test instance

The example pins [v0.1.0-alpha.1](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.1) and its matching Compose file. Run these commands in a new directory. The Compose file starts GitCrab and PostgreSQL on the same machine. The database stays on the internal network. GitCrab listens on the loopback interface.

```bash
revision=1d4a3267eb9fc9c4c7ccec0c2d9bd9b6736597f8
image=ruthercode/gitcrab@sha256:c54e23e1c279bab88533397b9c0da5a7d163692bba55ff2b800353b0793106dd
curl -fsSLo compose.yaml "https://raw.githubusercontent.com/git-rust/git-crab/$revision/compose.hub.yaml"
(umask 077; set -C; printf 'GITCRAB_IMAGE=%s\nGITCRAB_DB_PASSWORD=%s\n' "$image" "$(openssl rand -hex 32)" > .env)
docker compose up -d --wait
curl -fsS http://127.0.0.1:3030/health/ready
docker compose exec app gitcrab create-user alice
read -rs -p 'Browser password (at least 12 characters) ' password
printf '\n'
printf '%s\n' "$password" | docker compose exec -T app gitcrab set-password alice
unset password
```

Store the API token printed by `create-user` securely. Open [GitCrab](http://127.0.0.1:3030/users/sign_in) and use the browser password. If the port is taken, add `GITCRAB_HTTP_PORT=3031` to `.env` before startup. Behind an HTTPS proxy, set `GITCRAB_PUBLIC_URL` to your public origin.

Compose stores PostgreSQL and Git repositories in separate named volumes. Keep the project directory, project name and database password stable. `docker compose down` preserves the volumes. The `--volumes` option deletes them. Follow the [backup and restore guide](../docs/operations.md) before upgrades. To pin a tested revision, set `GITCRAB_IMAGE=ruthercode/gitcrab:sha-<full-commit-id>` in `.env`. Run `docker compose pull` and `docker compose up -d --wait` to apply the selected revision.

The image includes the GitLab CE frontend and stores its notices under `/usr/share/doc/gitcrab`. To mount an external asset package, follow the [CE asset guide](../docs/ce-assets.md) and add the [read-only override](../compose.ce-assets.yaml).

Releases containing the [Git SSH overlay](../compose.hub-ssh.yaml) support opt-in SSH. See [routing, key verification and rollback](git-ssh.md) before publishing a Git port.

## Choose a published alpha

For a [verified release](../docs/releasing.md#verify-a-download), replace the first two assignments above with the following lines. Set `repo=ghcr.io/git-rust/git-crab` to use GHCR. Take the Compose file and image from the same commit.

```bash
repo=docker.io/ruthercode/gitcrab
revision=$(jq -er .commit downloads/release.json)
image="$repo@$(jq -er --arg repo "$repo" '.images[$repo].index' downloads/release.json)"
```

You can also select the exact `v<version>` or `sha-<full-commit-id>` tag from either registry. Alpha publication leaves `latest` at its previous build. Follow the [maintainer guide](../docs/releasing.md) for approval, publishing, verification and recovery.
