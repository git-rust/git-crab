#!/usr/bin/env bash
# Manual recovery must never target a running lab or a different workflow.
set -euo pipefail
if [[ ! $FINISHED_ID =~ ^[1-9][0-9]{0,19}$ || ! $FINISHED_ATTEMPT =~ ^[1-9][0-9]{0,9}$ ]]; then
    echo "Provide both a numeric run ID and attempt for targeted cleanup." >&2
    exit 2
fi
gh api "repos/$GITHUB_REPOSITORY/actions/runs/$FINISHED_ID/attempts/$FINISHED_ATTEMPT" |
    jq -e --arg repo "$GITHUB_REPOSITORY" --arg id "$FINISHED_ID" --arg attempt "$FINISHED_ATTEMPT" '
        .status == "completed" and .event == "workflow_dispatch" and .head_branch == "main" and
        .head_repository.full_name == $repo and .path == ".github/workflows/benchmark.yml" and
        (.id | tostring) == $id and (.run_attempt | tostring) == $attempt
    ' >/dev/null || { echo "Expected a completed benchmark attempt on main." >&2; exit 1; }
