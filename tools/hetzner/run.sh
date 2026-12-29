#!/usr/bin/env bash
# Run as bench inside the disposable systemd slice.
set -euo pipefail
umask 077
export LAB=/var/tmp/gc-run GITHUB_WORKSPACE="$PWD"
[[ $EUID != 0 && $PWD == /opt/gitcrab && -O $LAB ]]
[[ $GITHUB_EVENT_NAME == workflow_dispatch && $GITHUB_REF == refs/heads/main ]]
[[ $GITHUB_SHA == "$(git rev-parse HEAD)" && -z $(git status --porcelain) ]]
export LANG=C.UTF-8 CARGO_TARGET_DIR="$PWD/target" CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
stage() {
    printf '%s\n' "$1" >> "$LAB/stages"
}
stage cgroup
python3 -B tools/e8/capacity_sample.py --check-host
limits=(/sys/fs/cgroup/{cpu.max,memory.max,cpuset.cpus.effective})
docker run --rm --network none alpine:3.22 cat "${limits[@]}" | cmp - <(cat "${limits[@]}")
stage clients
source tools/hetzner/clients.sh
stage smoke
python3 -B deploy/test-ce-import.py
python3 -B deploy/test-ce-ci-history.py
python3 -B deploy/test-rollback-evidence.py
initdb --no-locale -D "$LAB/pg-smoke" -A trust
if [[ $MODE == compatibility || $MODE == full ]]; then
    stage build
    cargo test --locked --package forge-server --test server --no-run
    stage import
    python3 -B deploy/ce_import.py
    stage reviews
    python3 -B deploy/ce_external_review.py
    stage history
    python3 -B deploy/ce_ci_history.py
    stage rollback
    cargo test --locked --test server --no-run
    python3 -B deploy/test-ce-rollback.py baseline
    python3 -B deploy/test-ce-rollback.py expanded
fi
if [[ $MODE == performance || $MODE == full ]]; then
    stage paired
    export E8_CAPACITY=1 E8_LAB="$LAB/paired" E8_FORGE_SHA="$CANDIDATE_SHA"
    export APPROVED_REVISION="$CANDIDATE_SHA" FORGE_BIN="$LAB/forge-server"
    export E7_EXE="$LAB/examples/e7" E8_EXE="$LAB/examples/e8" E8_CI_EXE="$LAB/examples/e8_ci"
    bash tools/hetzner/paired.sh
fi
stage completed
