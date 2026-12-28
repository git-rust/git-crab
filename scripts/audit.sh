#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
mkdir -p audit_reports
status=0

skip() {
    printf 'SKIPPED: %s\n' "$2" | tee "audit_reports/$1.txt"
}

run() {
    local report="audit_reports/$1.txt" code=0
    shift
    printf 'Running %s -> %s\n' "$*" "$report"
    "$@" >"$report" 2>&1 || code=$?
    if [[ $1 == rg && $code == 1 ]]; then
        return 0
    fi
    if (( code != 0 )); then
        printf 'FAILED (%s): %s\n' "$code" "$report" >&2
        status=1
    fi
}

if command -v cargo >/dev/null; then
    run check cargo check --all-targets --locked
    if cargo clippy --version >/dev/null 2>&1; then
        run clippy cargo clippy --all-targets --locked
    else
        skip clippy cargo-clippy
    fi
else
    skip check cargo
    skip clippy cargo
fi

# RAPx cleans release artifacts. Keep its compiler and build directory local to these calls.
rapx=(env RUSTUP_TOOLCHAIN="${RAPX_TOOLCHAIN:-nightly}" CARGO_TARGET_DIR="$PWD/target/rapx" cargo rapx)
if command -v cargo >/dev/null && command -v cargo-rapx >/dev/null; then
    run rapx_deslopify "${rapx[@]}" deslopify -- --locked
    run rapx_audit "${rapx[@]}" audit -- --locked
    if "${rapx[@]}" perf --help >/dev/null 2>&1; then
        run rapx_perf "${rapx[@]}" perf -- --locked
    else
        skip rapx_perf 'cargo rapx perf'
    fi
else
    for mode in deslopify audit perf; do
        skip "rapx_$mode" cargo-rapx
    done
fi

if command -v cargo >/dev/null && command -v cargo-deny >/dev/null; then
    run deny cargo deny check
else
    skip deny cargo-deny
fi

if command -v ruff >/dev/null; then
    run ruff ruff check
else
    skip ruff ruff
fi

if command -v rg >/dev/null; then
    run stubs rg -n 'todo!|unimplemented!|panic!|FIXME|HACK|placeholder|mock' src tests
    run unsafe rg -n '\bunsafe\b' src
else
    skip stubs rg
    skip unsafe rg
fi

exit "$status"
