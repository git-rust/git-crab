<div align="center">

<img src="web/shell/gitcrab.svg" alt="" width="128" height="128">

# GitCrab

**A self-hosted Git server written in Rust, with the GitLab CE interface on top.**

<a href="https://github.com/git-rust/git-crab/releases"><img src="https://img.shields.io/github/v/release/git-rust/git-crab?include_prereleases&style=flat-square&color=bc420e" alt="Release"></a>
<a href="rust-toolchain.toml"><img src="https://img.shields.io/badge/Rust-2024%20edition-dea584?style=flat-square&logo=rust" alt="Rust"></a>
<img src="https://img.shields.io/badge/Linux-amd64%20%7C%20arm64-2f6f9f?style=flat-square&logo=linux&logoColor=white" alt="Linux amd64 | arm64">
<a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3da639?style=flat-square" alt="License: MIT"></a>

[Try it](#try-gitcrab) · [What works](#what-works-today) · [Contribute](#make-your-first-contribution) · [Roadmap](https://github.com/git-rust/git-crab/issues/22) · [Quality checks](https://github.com/git-rust/git-crab/actions/workflows/quality.yml) · [Get help](SUPPORT.md) · [Report a vulnerability](SECURITY.md)

**English** · [Русский](README.ru.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/project-dark.webp">
  <img src="docs/screenshots/project-light.webp" alt="Project page with files, the last commit and its pipeline status" width="860">
</picture>

</div>

GitCrab runs on a single node with PostgreSQL. It serves Git over HTTP and SSH, private projects, groups, roles, issues, merge requests and a subset of CI/CD. The browser pages come from [GitLab FOSS CE 19.6.2](docs/upstream.md), and a Rust server answers their requests.

> [!WARNING]
> **Keep production data on your existing server.** GitCrab is an alpha. Full migration, rollback, access parity and performance still need verification.
>
> This checkout starts with [migrations 401–403](docs/operations.md#database-requirements). Use a new, isolated database with an empty `public` schema and separate repository storage. GitCrab rejects databases from earlier releases. Keep the original release, data and [verified backups](docs/operations.md#backup-and-restore).

## A quick tour

<table>
<tr>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/changes-dark.webp">
  <img src="docs/screenshots/changes-light.webp" alt="Changes tab of a merge request with a file tree and a colored diff" width="100%">
</picture>
<br><b>Merge requests</b><br>Read the diff, discuss lines, approve and merge.
</td>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/board-dark.webp">
  <img src="docs/screenshots/board-light.webp" alt="Issue board with the Open, doing and review columns" width="100%">
</picture>
<br><b>Issue boards</b><br>Labels, milestones and assignees on one screen.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/pipeline-dark.webp">
  <img src="docs/screenshots/pipeline-light.webp" alt="Pipeline graph with the check, test, build and deploy stages" width="100%">
</picture>
<br><b>Pipelines</b><br>Stages from <code>.gitlab-ci.yml</code>, including manual jobs.
</td>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/job-dark.webp">
  <img src="docs/screenshots/job-light.webp" alt="Finished unit job with its log" width="100%">
</picture>
<br><b>Job logs</b><br>Logs, timing and the runner behind each job.
</td>
</tr>
</table>

<sub>Screenshots of a local GitCrab build with fictional people and projects. A script played the runner and supplied the job logs. The interface is the GitLab CE 19.6.2 frontend, used under [its own license](docs/GitLab-LICENSE). GitCrab is a separate project from GitLab.</sub>

## What works today

GitCrab supports part of GitLab CE. The middle column covers selected roles and actions tested on GitCrab. The [compatibility checklist](docs/compatibility.md) links to test results and tracks open comparisons.

| Area | Works, with tests | Still open |
| --- | --- | --- |
| **Git** | HTTP, SSH with a separate listener, protected branches, deploy keys, LFS permissions | Comparing forks, protected refs and conflicts with CE |
| **Access** | Groups, roles, project visibility, MFA recovery, sign-in locks | Comparing every role with CE after a transfer |
| **Planning and review** | Issues, internal notes, boards, snippets, merge request versions | Comparing approvals, milestones, wiki history and search with CE |
| **CI/CD** | Includes, artifacts, JUnit reports, deployment controls, Pages | A full run with the official Runner on both systems |
| **Packages** | Selected NuGet, Composer and Terraform operations, registry metadata | Uploads and pulls with an external OCI registry |
| **Browser and API** | Pages in the [route inventory](tests/fixtures/ce-19.6.2/ce-web-routes.tsv), selected GraphQL queries | Desktop, mobile, REST and GraphQL comparison with CE |
| **Migration from CE** | Portable exports and [import of selected data](docs/migration.md) | Replacing a running CE server is **blocked** |

High availability across several nodes and GitLab Enterprise Edition features are outside this release.

## Try GitCrab

| You have | Start here |
| --- | --- |
| A checkout, Docker Compose and OpenSSL | [Build with Compose](#build-with-compose) |
| Docker with Compose, amd64 or arm64 | [Run from Docker Hub](#run-from-docker-hub) |
| Debian 13 | [Linux archive](docs/linux.md) from [GitHub Releases](https://github.com/git-rust/git-crab/releases) |
| A Rust toolchain | [Build from source](#run-locally-on-linux-with-bash) |

**[0.1.0-alpha.4](CHANGELOG.md)** adds optional Git over SSH, design discussions and checks for imported history. Check the [release and build results](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.4) and [verify the archives and signed images](docs/releasing.md#verify-a-download). The Docker Hub `latest` tag can point to an older build.

### Build with Compose

Choose an unused `COMPOSE_PROJECT_NAME` so the new installation gets fresh volumes.
From the checkout root, generate a database password once. For a compatible
restart, [keep the same project and volumes](docs/operations.md#keep-existing-compose-volumes)
and retain `FORGE_DB_PASSWORD` in `.env`.

```sh
(umask 077; set -C; printf 'FORGE_DB_PASSWORD=%s\n' "$(openssl rand -hex 32)" > .env)
```

Start GitCrab, PostgreSQL and Caddy with one command.

```sh
docker compose up --build -d --wait
```

[Check readiness and create the first user](docs/operations.md#build-a-local-instance)
before [signing in](https://localhost:3443/users/sign_in). HTTPS on port 3443
and Git SSH on port 2222 listen on loopback. The [default stack](compose.yaml)
uses its own local certificate authority.

### Run from Docker Hub

Use [Docker Compose](deploy/dockerhub.md) to start GitCrab and PostgreSQL with persistent volumes on Linux amd64 or arm64. The [published tags](https://hub.docker.com/r/ruthercode/gitcrab/tags) identify each release by its full commit ID.

### Run locally on Linux with Bash

Install the [pinned Rust toolchain](rust-toolchain.toml), Git with `git show-ref --exists`, util-linux `flock` with `--no-fork`, and PostgreSQL. Start PostgreSQL and use a local role that can create a database. Adjust the socket directory for your installation.

```sh
cargo build --locked --bin forge-server
ln -sf forge-server target/debug/gitcrab
createdb gitcrab
export DATABASE_URL='postgresql://localhost/gitcrab?host=/var/run/postgresql'
target/debug/gitcrab create-user alice
read -rs -p 'Browser password (at least 12 characters) ' password
printf '\n'
printf '%s\n' "$password" | target/debug/gitcrab set-password alice
unset password
target/debug/gitcrab serve --repos ./repositories
```

Save the token printed by `create-user`. Use the password you set for [browser sign-in](http://127.0.0.1:3030/users/sign_in). Use the token when curl and Git ask for a password. In another terminal, check readiness and create a project.

```sh
curl --fail http://127.0.0.1:3030/health/ready
curl --fail --user alice --json '{"name":"demo"}' http://127.0.0.1:3030/api/projects
git clone http://alice@127.0.0.1:3030/alice/demo.git
printf '# Demo\n' > demo/README.md
git -C demo add README.md
git -C demo -c user.name=Alice -c user.email=alice@example.test commit -m 'Initial commit'
git -C demo push -u origin HEAD:main
```

## Make your first contribution

Browse [unassigned first issues](https://github.com/git-rust/git-crab/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22+no%3Aassignee) or [requests for help](https://github.com/git-rust/git-crab/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22). If the lists are empty, you can still improve a setup instruction or [report a reproducible difference from GitLab CE](https://github.com/git-rust/git-crab/issues/new?template=compatibility.yml).

The [contributing guide](CONTRIBUTING.md) walks you through a first PR, including a check you can run with just Python. Please follow our [code of conduct](CODE_OF_CONDUCT.md).

## Deployment and compatibility

The [Rust server](src/main.rs) embeds the [GitLab CE 19.6.2 frontend](docs/ce-assets.md)
from [web/](web/). The [frontend guide](tools/frontend/README.md) traces a
browser request from the pinned Vue sources to the Rust handlers. The
[deployment tools](deploy/README.md) install GitCrab. The [QA tools](qa/)
include [original GitLab E2E tests](qa/gitlab_e2e/README.md) and a separate
[CE reference environment](docs/ce-web.md) for comparison.

The [GitLab CE Compatibility and Performance Benchmark](https://github.com/git-rust/git-crab-compat/tree/main/benchmark) compares GitCrab with GitLab FOSS CE 19.6.2 on disposable instances. To run it, use `git submodule update --init tools/ce` from the repository root and follow `tools/ce/benchmark/README.md`. GitCrab builds and runs without this submodule.

The installed command is `gitcrab`. The Cargo target and existing `forge-server` executable, `FORGE_*` settings, database names and stored identifiers remain compatible with earlier deployments. GitCrab preserves GitLab protocol names, import formats, client interfaces and upstream attribution.

- [Feature support, known gaps and migration checklist](docs/compatibility.md)
- [Operations, Compose and backups](docs/operations.md)
- [Deploy a published image behind an HTTPS proxy](deploy/README.md)
- [Migration rehearsal](docs/migration.md)
- [Report an issue](https://github.com/git-rust/git-crab/issues/new/choose) or [an accessibility barrier](ACCESSIBILITY.md)

## License

GitCrab code is available under the [MIT license](LICENSE). Third-party components retain their own licenses. See [upstream sources and notices](docs/upstream.md).
