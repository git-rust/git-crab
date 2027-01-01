# Run GitCrab from Docker Hub

The [Docker Hub workflow](../.github/workflows/dockerhub.yml) publishes the same GitCrab version for Linux amd64 and arm64. Check the [published tags](https://hub.docker.com/r/ruthercode/gitcrab/tags) before installing. Docker picks the matching architecture. You need Docker with Compose, curl and OpenSSL.

## Choose a published alpha

Use the Compose configuration and image from the same commit. After
[verifying a release](../docs/releasing.md#verify-a-download), run these
commands alongside `gitcrab-source` and `downloads`. Use a new directory for
the instance so its `compose.yaml` stays separate from the source build.
For GHCR, set `repo=ghcr.io/git-rust/git-crab` instead.

```bash
repo=docker.io/ruthercode/gitcrab
revision=$(jq -er .commit downloads/release.json) || exit 1
image="$repo@$(jq -er --arg repo "$repo" '.images[$repo].index' downloads/release.json)" || exit 1
test "$(git -C gitcrab-source rev-parse HEAD)" = "$revision" || exit 1
file=gitcrab-source/deploy/compose/hub.yaml
if [[ ! -f $file ]]; then file=gitcrab-source/compose.hub.yaml; fi
mkdir gitcrab-instance && cp "$file" gitcrab-instance/compose.yaml && cd gitcrab-instance || exit 1
```

To reproduce [v0.1.0-alpha.1](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.1)
specifically, use its original paths and digest in an empty directory instead.

```bash
revision=1d4a3267eb9fc9c4c7ccec0c2d9bd9b6736597f8
image=ruthercode/gitcrab@sha256:c54e23e1c279bab88533397b9c0da5a7d163692bba55ff2b800353b0793106dd
curl -fsSLo compose.yaml "https://raw.githubusercontent.com/git-rust/git-crab/$revision/compose.hub.yaml"
```

## Start a new test instance

In the instance directory, keep `image` set to the selected digest. The
[published stack](compose/hub.yaml) keeps PostgreSQL internal and binds
GitCrab to loopback. Create `.env` once. The command refuses to overwrite an
existing file.

```bash
(umask 077; set -C; printf 'GITCRAB_IMAGE=%s\nGITCRAB_DB_PASSWORD=%s\n' "$image" "$(openssl rand -hex 32)" > .env)
```

Before starting, add any optional settings to the file you just created.
If port 3030 is taken, add `GITCRAB_HTTP_PORT=3031` and adjust the URLs below.
Behind an HTTPS proxy, set `GITCRAB_PUBLIC_URL` to your public origin.

```bash
docker compose up -d --wait
curl -fsS http://127.0.0.1:3030/health/ready
docker compose exec -T app gitcrab create-user alice
```

Save the API token, [set the browser password](../docs/operations.md#sign-in-and-credentials)
and [sign in](http://127.0.0.1:3030/users/sign_in).

## Reuse an installation

Check [database compatibility](../docs/operations.md#database-requirements) first.
To move from a release before migration 401 to the new baseline, start a
separate Compose project with fresh volumes and keep the old installation intact.
For a compatible restart, [back up and keep the original volumes](../docs/operations.md#keep-existing-compose-volumes).
Update the Compose file and `GITCRAB_IMAGE` in the same project. Both
registries also accept `v<version>` and `sha-<full-commit-id>` tags. Alpha
publication leaves `latest` at its previous build. Run `docker compose pull`
and `docker compose up -d --wait` with the original project and overrides.

The image includes the GitLab CE frontend and stores notices under
`/usr/share/doc/gitcrab`. For [external assets](../docs/ce-assets.md), use
the matching [read-only override](compose/ce-assets.yaml). Releases containing
the [Git SSH override](compose/hub-ssh.yaml) support [opt-in SSH](git-ssh.md).
See the [maintainer guide](../docs/releasing.md) for publication and recovery.
