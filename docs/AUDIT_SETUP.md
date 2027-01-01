# Running the GitCrab audit

Run `./scripts/audit.sh` from a Linux checkout. Use the [contributor checks](../CONTRIBUTING.md) for the affected packages and the [Quality workflow](../.github/workflows/quality.yml) for CI coverage. The audit adds local diagnostics. It does not run the test suites, compare servers or edit source files.

## Install the audit tools

Run this Bash block from the repository root with network access, Git, a C/C++ toolchain, pkg-config, rustup, Python 3, pip and ripgrep. The Z3 wheel provides the shared library for a user-local install. With a matching system Z3 development package, omit the wheel and its environment variables.

```bash
set -euo pipefail
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
rustup toolchain install 1.100.0 --profile minimal --component clippy,rustfmt
rustup toolchain install nightly --profile minimal --component rustc-dev,rust-src,llvm-tools-preview
python3 -m pip install --user 'z3-solver==5.5.0.0' 'ruff==0.17.6'
z3_lib="$(python3 -c 'from pathlib import Path; import z3; print(Path(z3.__file__).parent / "lib")')"
export LIBRARY_PATH="$z3_lib${LIBRARY_PATH:+:$LIBRARY_PATH}"
export LD_LIBRARY_PATH="$z3_lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
cargo +nightly install rapx --git https://github.com/safer-rust/RAPx.git
cargo +1.100.0 install cargo-deny --locked --version 0.22.2
cargo fetch --locked
cargo +nightly rapx --help
./scripts/doctor rust
python3 scripts/check-community.py
```

Keep `PATH` and `LD_LIBRARY_PATH` available in the task shell too. Setup exports may end with the setup process. For offline tasks, also run `cargo deny fetch` during setup and check the age of the advisory database. CI downloads checksum-verified binaries for Ruff and cargo-deny in [quality.yml](../.github/workflows/quality.yml).

The project stays on [Rust 1.100.0](../rust-toolchain.toml). Only RAPx uses nightly, with `target/rapx` isolated because RAPx cleans release artifacts. The initial run used [RAPx 9db4673](https://github.com/safer-rust/RAPx/commit/9db4673ca8d826aff64d216ba8cf4ea8f3459b9c) with nightly-2026-12-27. To pin both, replace `nightly` in the setup commands with `nightly-2026-12-27`, append `--rev 9db4673ca8d826aff64d216ba8cf4ea8f3459b9c` to the RAPx install and export `RAPX_TOOLCHAIN=nightly-2026-12-27` for the audit. Rebuild RAPx when changing compiler versions.

## Routine checks

After the applicable contributor checks, run the following from the root. Include Ruff for Python work.

```bash
cargo clippy --all-targets --locked
(
    export RUSTUP_TOOLCHAIN="${RAPX_TOOLCHAIN:-nightly}" CARGO_TARGET_DIR="$PWD/target/rapx"
    cargo rapx deslopify -- --locked
    cargo rapx audit -- --locked
)
ruff check
```

The full `./scripts/audit.sh` run also invokes `cargo rapx perf` when available.
Budget for it separately. The [first server run](https://github.com/git-rust/git-crab/blob/f8b8b7d0a62777d549a9566208ebaf1425e0fc52/AUDIT_SUMMARY.md#L21)
reached 15.33 GiB of resident memory after 96 minutes and was stopped.
The library and adapter checks completed, leaving the server binary unmeasured.
GitHub Actions skips this step.

## Reading the reports

Each run replaces the nine text reports in the ignored `audit_reports/` directory. Keep them private. A missing tool writes `SKIPPED: <tool>` to the console and its report. Inspect skips even on exit 0. Any failed check gives exit 1 after the other checks run. Both matches and no matches are normal outcomes for ripgrep. Review the matching lines in context.

- `check.txt` and `clippy.txt` cover the root package, including tests and examples. Count diagnostics by target before attributing warnings to production code. Use [check-rust](../scripts/check-rust) to include the three separate adapter manifests.
- `rapx_deslopify.txt`, `rapx_audit.txt` and optional `rapx_perf.txt` cover RAPx's default targets. The script forwards `--locked` to Cargo.
- `deny.txt` uses the full `cargo deny check` with [deny.toml](../deny.toml). CI runs [check-dependencies](../scripts/check-dependencies) for advisories and treats unmaintained packages as warnings. `ruff.txt` uses [ruff.toml](../ruff.toml) from the root.
- `stubs.txt` and `unsafe.txt` are line searches. Text such as an HTML placeholder or a test assertion can match.

### Historical baseline

The [first audit](https://github.com/git-rust/git-crab/blob/f8b8b7d0a62777d549a9566208ebaf1425e0fc52/AUDIT_SUMMARY.md#L3-L29)
used server revision `af2c1355` and audit settings `96bd847a`. It exited 1.
The full dependency check reported 438 license rejections without an explicit
allowlist and two unmaintained packages. The advisory check passed.
RAPx timed out exploring one function in the CE web adapter, so its zero
reported candidates covered only part of that function. The [file inventory and review notes](https://github.com/git-rust/git-crab/blob/f8b8b7d0a62777d549a9566208ebaf1425e0fc52/AUDIT_SUMMARY.md#L31-L82)
refer to that checkout. Repeat the checks before drawing conclusions about a newer revision.

## Project skills

The four project skills are already installed. They come from [anti-slop 4.1.9](https://github.com/miqdadbadjuber/anti-slop/tree/bf84720b8e00e0c04f94825844440314ef4794f4/skills) with the [MIT notice](../.agents/skills/antislop/LICENSE) and the bundled web-quality notices. Use the [project rules](../AGENTS.md#audit-and-anti-slop) for review and approval.

The upstream interactive command is `npx skills add miqdadbadjuber/anti-slop`. For a selective update, clone into a temporary directory, compare the four directories under `skills/` with `.agents/skills/` and review the diff before copying. Keep the matching `.claude/skills/` links. Run `python3 scripts/check-community.py` and `bash scripts/test-community.sh` with new files staged.
