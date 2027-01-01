# Run the GitLab CE reference UI

The `forge-ce-web` gateway forwards HTTP requests to GitLab FOSS CE 19.6.2. Rails handles pages, sessions and access checks. Use disposable data on this reference server. For a standalone GitCrab instance, follow the [browser asset guide](ce-assets.md).

## Start a local lab

GitCrab pins the [compatibility repository](https://github.com/git-rust/git-crab-compat) at `tools/ce`. The gateway uses its own Cargo manifest and lockfile in `tools/ce/interop/ce-web`. Run these commands from the GitCrab repository root with Docker Compose v2. The reference stack uses a separate Compose project and volumes.

```sh
git submodule update --init -- tools/ce
docker compose -f qa/ce-web.compose.yaml config --quiet
docker compose -f qa/ce-web.compose.yaml up -d --build --wait --wait-timeout 720
docker compose -f qa/ce-web.compose.yaml ps
```

Open [the sign-in page](http://localhost:3443/users/sign_in). GitLab stores the initial root password in `/etc/gitlab/initial_root_password` inside the `gitlab` container. Keep it out of logs. For a custom port, set `export FORGE_CE_WEB_PORT=3444` before running Compose and open [port 3444](http://localhost:3444/users/sign_in). Leave `FORGE_CE_WEB_PUBLIC_URL` unset for these defaults. For an existing test instance the gateway's public origin must match GitLab's `external_url`.

The [reference configuration](../qa/ce-web.compose.yaml) publishes only the gateway, on host loopback. Inside the Compose network the gateway connects to `http://gitlab:8080` (NGINX). Puma listens on `127.0.0.1:8188` inside the GitLab container and keeps its Unix socket for Workhorse. Neither Rails nor PostgreSQL has a published port. Changing the browser port leaves both internal ports unchanged.

## Build the gateway locally with Cargo

From the GitCrab repository root, prepare the adapter sources for the current server checkout. The Docker build reads the shared job trace formatter directly from the server build context and skips this preparation step.

```sh
git submodule update --init -- tools/ce
python3 -B tools/ce/benchmark/run prepare "$PWD"
cargo build --locked --manifest-path tools/ce/interop/ce-web/Cargo.toml
```

## Check the reference server

Run `bash qa/test-ce-web.sh` with ports 3443 and 3444 free, Bash, GNU timeout, curl, jq and OpenSSL. The test builds the pinned gateway from the initialized `tools/ce` submodule by default. To reuse a local gateway image without checking out the submodule, set `CE_WEB_TEST_IMAGE` to its image name.

The test creates a random Compose project with fresh volumes. It starts the default gateway, checks the generated listeners and NGINX readiness, then verifies an authenticated `GET /api/v4/version` and the sign-in form through the gateway. A second start recreates the containers on port 3444 using the same volumes and the same temporary read-only API token. Both starts require a stable Puma process. The final check deliberately forces a port conflict and expects readiness to fail. The test removes its own volumes on exit.

The [reference lab workflow](../.github/workflows/ce-web.yml) runs this check on pull requests that change the submodule, shared job formatter, Docker context rules, Compose file, test script or workflow. Run [GitCrab server tests](../CONTRIBUTING.md#integration-and-browser-tests) separately.

## Diagnose an unhealthy lab

```sh
docker compose -f qa/ce-web.compose.yaml exec gitlab gitlab-ctl status puma
docker compose -f qa/ce-web.compose.yaml exec gitlab curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/-/readiness
```

A cold start can take several minutes. Only HTTP 200 passes readiness. For persistent HTTP 502 responses or a changing Puma PID, check the Puma and NGINX logs inside the container for `EADDRINUSE` or `address already in use`. Check for a conflicting port in the persistent `/etc/gitlab/gitlab.rb`, which loads after the Compose settings. Recreate the containers with the corrected settings and keep the volumes. If the gateway returns HTTP 421, check the browser host and port against the configured public URL.
