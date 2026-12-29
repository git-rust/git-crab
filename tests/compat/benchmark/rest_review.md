# Review the T02 repository cases alongside local REST proposals

[rest_review.py](rest_review.py) prepares one private F01 review file and its
proposed scenario profile. It verifies the [local queue](case_links.md) against
the original reports and rebuilds the [REST register](rest.md) from the pinned
CE 19.6.2 checkout, E8 export and the GitCrab revision in the F01 lock. It makes
no HTTP requests. All six legs stay blocked and behavioral credit stays zero.

## Resolve a fixture conflict

Compare the exact method and template in the queue's `proposals.jsonl` with
`review.jsonl` from the REST register. A single F01 key has one fixture.
For example, `GET /projects/:id/repository/branches/:branch` can have a local
`w03.branch` proposal on the Git content fixture. T02 needs a different, empty
repository root with two branches. To select the complete T02 slice, inspect
the local case and pass `--replace-case w03.branch`. Name every displaced case
exactly once. Omit the option for disjoint proposals. Missing, stale or
duplicate choices stop the command before writing. Retain the original queue
and its sources to inspect the displaced cases.

Existing F01 review entries are preserved. If the original review already
contains a key receiving a new proposal, reconcile that key separately before
using this tool. Replacement applies only to proposals in the supplied queue.

## Write and verify

Use the same inputs, independent receipts and optional flags as for
`case_links.py verify`. Pass its existing output directory as `--links`.
Supply the original `--reviews` file only if the input F01 lock used it.
The example uses a queue with direct and Runner calls and the contributor
supplement. The output must be a fresh private directory outside the
checkouts and input directories.

```bash
set -eu
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_SHA256"
      --selectors "$INDEX" --selector-receipt "$INDEX_SHA256"
      --source-sha "$BUILD_SHA" --binary-sha256 "$BINARY_SHA256"
      --evidence "$REPORTS" --links "$PROPOSALS"
      --include-direct --include-runner
      --journey "$JOURNEY" --journey-receipt "$JOURNEY_SHA256"
      --ce-source "$CE_SRC" --e8 "$PLAN_TSV"
      --reviews "$b/ce-19.6.2-routing.jsonl"
      --replace-case w03.branch --out "$DRAFT")
python3 -B "$b/rest_review.py" write "${args[@]}"
python3 -B "$b/rest_review.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_review --timeout 90
```

Both modes recheck the full queue and the T02 routes. Verification compares
all three output files byte for byte. `summary.json` records the input receipts,
displaced cases, counts and output digests. `profile.json` contains the retained
local cases followed by the T02 cases. Follow the [F01 instructions](inventory.md)
to compile `reviews.jsonl` in a new directory and inspect the diff.

```bash
python3 -B "$b/inventory.py" --ce-source "$CE_SRC" --e8 "$PLAN_TSV" \
    --reviews "$DRAFT/reviews.jsonl" --previous "$SCOPE" --out "$NEW_SCOPE"
```

A successful draft can still produce a blocked inventory (exit 1). Bind any
new selector evidence to the new lock. Review all roles and fixture preconditions
on both servers before making a compatibility claim.
