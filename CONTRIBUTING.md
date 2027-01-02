# Contributing to GitCrab

## Your first pull request

1. Pick one acceptance criterion from an [open issue](https://github.com/git-rust/git-crab/issues). Check the [open PRs](https://github.com/git-rust/git-crab/pulls) and leave a comment describing the part you want to take. For a small documentation fix, open a PR directly. For a new feature, [discuss the use case](https://github.com/git-rust/git-crab/issues/new?template=feature.yml) first.
2. [Fork GitCrab](https://github.com/git-rust/git-crab/fork), clone your fork and create a branch from the latest `main`. Include the issue number when there is one, for example `git switch -c issue/48-visibility-check`.
3. Keep the change focused. Run the relevant checks below and review `git diff --check`. Check the files you stage for credentials, local accounts, database dumps and screenshots containing private data.
4. Push your branch to your fork with `git push -u origin HEAD`. Open a PR against `git-rust/git-crab:main`. Use `Refs #N` for partial work or `Closes #N` once you have verified all the criteria. A link in the PR description works without write access to this repository.

Include the commands you ran, the results and any checks you skipped with the reason. If you use an AI assistant, review the entire diff, verify the behavior yourself and be ready to explain it. Never paste credentials or private project data into a prompt or report.

Follow the [code of conduct](CODE_OF_CONDUCT.md). Use [private reporting](SECURITY.md) for security issues, including changes that could disclose a vulnerability in a public PR.

## A first check with Python

For changes to the contributor guides or issue forms, run `python3 scripts/check-community.py` from the repository root. It checks required files and local links offline without submodules. Link to [git-crab-compat](https://github.com/git-rust/git-crab-compat) for optional tools and give their local paths as code. CI also parses the GitHub forms.

From the repository root, compare how the visual test helpers count repeated and disabled controls. This one test needs only Python 3.10 or later.

```sh
python3 -B tests/visual/test_controls.py
```

Expect one test and `OK`. This checks the comparison logic. For a change to an actual page, follow the [browser guide](tests/visual/README.md).

## Check your tools

Run the command that fits your change from a Linux checkout with Bash. The script prints tool versions and missing prerequisites without installing packages. Exit codes are 0 for ready, 1 for missing or incompatible tools and 2 for incorrect usage.

| Change | Command | What it checks |
| --- | --- | --- |
| Contributor guides | `./scripts/doctor docs` | Git and Python 3.10+ |
| Rust | `./scripts/doctor rust` | Also `git show-ref --exists`, the pinned toolchain, rustfmt and Clippy |
| Server integration | `./scripts/doctor server` | Rust checks plus `flock --no-fork` (util-linux), PostgreSQL tools, curl and ssh-keygen |
| Browser assets | `./scripts/doctor ui` | Git, Python, Node.js and npm when required by this checkout |

The server checks whether a Git ref exists after a deletion and uses a shared lock while Git serves requests. If you have multiple versions of Git or `flock`, put the compatible binaries first in `PATH`. If PostgreSQL tools are missing from `PATH`, add your installation's binary directory. Quality on Ubuntu uses `export PATH="/usr/lib/postgresql/16/bin:$PATH"`.

## Working with an agent

Start with [AGENTS.md](AGENTS.md). Codex and GitHub Copilot can discover the [project skills](.agents/skills/). Claude Code imports the same rules through [CLAUDE.md](CLAUDE.md) and uses directory links in `.claude/skills/`. Use a checkout with symbolic links enabled for the community check. You can also read any SKILL.md directly. No agent is required to contribute.

## Behavior and permissions

For compatibility changes, run the same scenario on GitCrab and [GitLab FOSS CE 19.6.2](docs/upstream.md) with separate test data. Report the commit SHA you tested, the roles you used and the outcome on each server. Include a test result or a focused regression test for any change in behavior.

Keep permission checks close to the write and reuse existing checks. If a concurrent update could change the result, check again inside the transaction or while holding the lock. Verify that existing data still works and that users can retry failed operations safely.

The [database baseline](docs/operations.md#database-requirements) starts with migrations 401–403. Add a new migration for each schema change. Editing an applied file breaks checksum verification. Test fresh initialization and restart with the same data and migration history.

## Rust checks

From the repository root, run formatting checks, Clippy and the server test suite with the Rust version in [rust-toolchain.toml](rust-toolchain.toml). The default command checks `forge-server` without requiring a submodule.

```sh
./scripts/check-rust
```

### Optional Rust adapters

The CE web, Gitaly and CE work item adapters live in [git-crab-compat](https://github.com/git-rust/git-crab-compat) under `tools/ce/interop/`. Each has a separate Cargo manifest and lockfile. Before checking the adapters or collecting full Rust coverage, prepare the pinned submodule from the GitCrab root.

```sh
git submodule update --init --depth 1 -- tools/ce
python3 -B tools/ce/benchmark/run prepare "$PWD"
```

Select one package by name or check all three and their dependencies with [cargo-deny](#dependencies-and-secrets).

```sh
./scripts/check-rust forge-ce-web forge-gitaly forge-ce-work-items
./scripts/check-dependencies
```

To build the gateway separately, run `cargo build --locked --manifest-path tools/ce/interop/ce-web/Cargo.toml`.

## Integration and browser tests

Add the PostgreSQL server and client tools to `PATH`, including `initdb`, `postgres`, `pg_isready`, `pg_dump` and `pg_restore`. The tests create a temporary PostgreSQL instance. Use a server distribution that includes `pg_trgm`. `./scripts/doctor server` checks the tools on `PATH` but does not check for PostgreSQL extensions.

Run the same local integration tests as Quality, including the interrupted import and restore rehearsal.

```sh
paired=migration_rehearsal::rollback::replay_confirmed_writes_after_a_crash
cargo test --locked --test server -- --ignored --skip "$paired"
```

The separate crash replay writes to an isolated GitLab CE 19.6.2 instance and schedules deletion of its test project. Set `FORGE_TEST_CE_URL` to the disposable server's loopback HTTP origin and supply its operator token through `QA_TOKEN`. Never use a production instance. Run the following command in that environment and confirm that one test passed.

```sh
cargo test --locked --test server -- --ignored --exact migration_rehearsal::rollback::replay_confirmed_writes_after_a_crash
```

For a fresh, isolated CE lab on Linux, run `python3 qa/test-ce-rollback.py baseline` with Docker Compose and the same PostgreSQL and Rust prerequisites. The manual **Isolated CE rollback rehearsal** workflow runs only on main. Each job uses the pinned reference image, fresh volumes, an internal Docker network and a private loopback relay. It creates its own disposable credentials, checks the CE revision, requires one passing case with zero skipped tests, and checks container, volume and network cleanup. It publishes only aggregate evidence and never uploads raw test output. A missing lab or failed cleanup fails the job.

The second job runs `python3 qa/test-ce-rollback.py expanded` on a separate fresh CE instance. It provisions a second temporary account and tests two projects sharing issue and merge request IIDs. The same client-ledger test can run on two local GitCrab databases without CE.

```sh
cargo test --locked --test server -- migration_rehearsal::rollback::expanded::ledger::
cargo test --locked --test server -- --ignored --exact migration_rehearsal::rollback::replay_two_projects_between_disposable_databases
```

The local version does not establish CE compatibility. Keep raw logs private. Check the [rollback evidence requirements](docs/migration.md#rollback-evidence) before claiming verified recovery.

GitCrab keeps the `forge-server` Cargo target and `FORGE_BIN` variable for compatibility with existing scripts. To use the installed command name in a local build, link the debug binary as `gitcrab`.

```sh
cargo build --locked --bin forge-server && ln -sf forge-server target/debug/gitcrab
FORGE_BIN="$PWD/target/debug/gitcrab" python3 tests/smoke.py
```

For the browser and API client checks, install Playwright for Python, Chromium and `python-gitlab`. Set `CHROMIUM` to the local executable.

```sh
FORGE_BIN="$PWD/target/debug/gitcrab" CHROMIUM=/usr/bin/chromium \
  python3 tests/smoke.py --browser --gitlab-client
```

Write new tests in Rust or use [upstream GitLab QA scenarios](tests/compat/README.md). For existing Python tests and scripts, run `ruff check --no-cache tests scripts qa` with Ruff 0.17.6.

## Frontend

Run `npm --prefix tools/frontend run upstream` to check out the matching GitLab CE sources. The [frontend guide](tools/frontend/README.md) traces a page from its Haml template and Vue entry point to GitCrab's Rust handlers and browser test. Rebuild the server after changing embedded HTML or the CE archive. Verify the archive with `python3 scripts/package-ce.py`.

For a page change, update its [route inventory](tests/fixtures/ce-19.6.2/ce-web-routes.tsv) entry and run the associated browser test. The [packaging guide](docs/ce-assets.md) covers changing the set of CE scripts, page styles or illustrations.

## Dependencies and secrets

- After changing Rust dependencies, run `./scripts/check-dependencies` with cargo-deny 0.22.2.
- Use a full clone and Gitleaks 8.30.1 to scan the Git history with `./scripts/check-secrets`.
- Preserve [source attribution and license notices](docs/upstream.md) when updating third-party files.

The [quality workflow](.github/workflows/quality.yml) runs the documentation check, history scan and dependency review on every PR. New dependency advisories of moderate severity or higher fail the review. It selects other checks by changed path. The **Quality gate** reports a failure if a selected check fails, gets cancelled or unexpectedly skips. A push to `main` runs the full set.

## CodeQL and Rust coverage

GitHub default setup scans Rust, Python, JavaScript/TypeScript and Actions for security issues. Keep that setup enabled. The [standard quality checks](.github/workflows/codeql-quality.yml) run the Python and JavaScript quality suites on relevant PRs, weekly and on demand. They annotate the check and do not upload another security analysis. To reproduce them in a clean checkout, put the Linux CodeQL bundle version pinned in the workflow on your PATH and run both commands.

```sh
./scripts/check-code-quality python
./scripts/check-code-quality javascript
```

[Workflows → Rust coverage](.github/workflows/coverage.yml) measures pushes to `main` and PRs that change coverage tooling. For other branches, select **Run workflow** to collect an artifact on demand. This keeps the normal PR checks from repeating the full integration suite. To reproduce full coverage on Linux, [prepare the three adapters](#optional-rust-adapters) and run the following commands.

```sh
./scripts/doctor server
rustup component add llvm-tools-preview
python3 scripts/test_coverage.py
report=$(mktemp -d)
python3 scripts/coverage.py "$report"
```

The `rust-coverage` artifact contains the tested SHA, test counts, elapsed time, LCOV and Cobertura. Its `summary.md` records the server and `tools/ce` revisions and SHA-256 hashes of the instrumented `forge-server` and `forge-ce-web` binaries used for coverage. The uploader sends Cobertura to GitHub Code Quality for pushes to `main` and same-repository PRs. Forks, Dependabot PRs and manual measurements keep their artifacts without a write token. GitHub needs a completed default-branch report for comparisons.

Line totals use unique production file and line pairs from the server and three adapters. The test binaries add hits without adding test-only lines. Continuous LLVM profiles preserve hits in servers stopped by the harness. The gateway test uses the instrumented binary and a local job archive fixture. The summary records hits for readiness, gateway startup, job routing and archive download. Missing hits, absent packages and failed tests stop collection. The paired CE crash replay, official Runner and browser exercises need separate fixtures.
