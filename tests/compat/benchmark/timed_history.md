# Local P02 history reads

[The driver](timed_history.py) executes the request counts, client lanes and Git
fixtures of two [pinned workload plans](workload_profiles.md) against one
disposable GitCrab server. Each profile gets a new PostgreSQL 17 cluster, a
private project, its own owner and one Reporter shared by the read clients.

| Profile | Commits | Branches | Files of 8,192 bytes | Clients | Warm-up / timed per client |
| --- | ---: | ---: | ---: | ---: | ---: |
| `history-c8-v1` | 64 | 32 | 64 | 8 | 1 / 10 |
| `large-history-v1` | 1,024 | 256 | 1,024 | 1 | 8 / 80 |

Use a clean checkout and the [isolated local prerequisites](samples_local.md),
including a private short `TMPDIR` with at least 655 MiB free. Put curl and
Git on `PATH`. Unset `BASE_URL`, `DATABASE_URL` and `FORGE_REPOS`. Provide
a trusted binary, its independently recorded SHA-256 digest and build commit.
Set `PRIVATE` to a new private directory outside the checkout.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_timed_history --timeout 90
driver=tests/compat/benchmark/timed_history.py
pins=(--binary-sha256 "$DIGEST" --source-sha "$SOURCE")
for profile in history-c8-v1 large-history-v1; do
  python3 -B "$driver" --profile "$profile" "${pins[@]}" \
    --binary "$FORGE_BIN" --out "$PRIVATE/$profile.json" || exit 1
done
```

Retain each printed receipt separately. Preserve blocked attempts alongside
successful reports. Supply the original receipt as `RECEIPT` for offline replay
of a single profile with the same pins.

```bash
profile=history-c8-v1
python3 -B "$driver" --profile "$profile" "${pins[@]}" \
  --verify "$PRIVATE/$profile.json" --sha256 "$RECEIPT"
```

## Evidence

- The owner pushes the complete deterministic history into an empty project.
  The smaller fixture reproduces the [E7 Git input](../../../tools/e7/git.sh).
  The larger fixture extends its byte stream, linear commits and padded names.
  Before and after measurement, check the two distinct non-admin users,
  direct membership at level 20, private project identity and disabled jobs.
  The Reporter makes two independent bare HTTP clones. Both must match the
  source inventory, branch tips, tree and ordered first 20 commit IDs.
- The driver starts one closed loop per client. Warm-up and timed work each
  have a common start barrier. Record readiness, release, worker ID, planned
  serial and attempt, curl PID, start, header submission and completion
  times on the host monotonic clock. The first call from each worker must
  overlap every other first call from header submission to completion. This
  checks concurrent client calls. Server-side overlap requires separate evidence.
- Every GET uses a fresh curl process with the token on stdin. Keep the exit
  code, status, response size and digest of the ordered commit IDs. Require
  HTTP 200 and the exact Git result on all eight warm-ups and 80 timed reads.
  Retain failures without retry or replacement. The 60 and 300 second stage
  deadlines are upper bounds. Each stage ends once the planned work completes.
- Latency includes curl startup and response collection. Replay checks all
  assignments, clock order, overlaps, result digests and nearest-rank statistics.
  Dropping one client's last timed call fails even with a recomputed receipt.
  The 80 timed samples leave p99 below the [minimum](budgets.py) of 100.

Exit 0 validates this local run. Exit 2 indicates blocked setup, interrupted
or mismatched work, or invalid evidence. A receipt binds the private file and
cannot independently attest to its host. The local HTTP trial omits the paired
HTTPS stacks, idle and one-second resource sampling windows, CE reference,
repetition policy and performance budgets. It grants no capacity or paired
credit and leaves the historical E7 and E8 profiles unchanged.
