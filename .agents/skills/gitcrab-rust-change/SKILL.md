---
name: gitcrab-rust-change
description: Use for GitCrab Rust changes, PostgreSQL migrations, Git operations or permission checks.
---

# Verify a Rust change

From the repository root, identify the affected package and observable behavior. Run `./scripts/doctor rust` or `./scripts/doctor server` for PostgreSQL tests. Fix missing prerequisites before claiming a pass.

1. Find the user entry point and the nearest test. For a server integration case check its registration in `tests/server.rs` and the test name in `tests/server/`. Reproduce the problem with a focused Rust test before editing the handler.
2. Check both an authorized and denied role. For writes, verify the state after denial, concurrent changes and a retry. Preserve applied SQLx migrations.
3. Run the exact test, then `./scripts/check-rust forge-server` for the standalone server. Follow [the integration instructions](../../../CONTRIBUTING.md#integration-and-browser-tests) for the local suite, including its exclusion of the paired crash replay.

Before checking adapters or dependencies, prepare the pinned submodule from the repository root.

```sh
git submodule update --init --depth 1 -- tools/ce
python3 -B tools/ce/benchmark/run prepare "$PWD"
```

With the adapters prepared, `./scripts/check-rust` checks all four packages. Otherwise it checks the server alone. To check a single adapter, pass `forge-ce-web`, `forge-gitaly` or `forge-ce-work-items`. For dependency changes run `./scripts/check-dependencies`, which requires all four manifests.

For a project visibility change, run this example as a non-root user with local PostgreSQL tools.

```sh
cargo test --locked --test server -- --ignored --exact project_visibility::owner_updates_project_visibility_with_live_access_and_unchanged_refs
```

Expect exactly one passing test here. If zero tests run, check the module and filter. Report the package, commands and actual counts, for example “Visibility test passed once. Server checks passed. Paired CE behavior remains unverified.”
