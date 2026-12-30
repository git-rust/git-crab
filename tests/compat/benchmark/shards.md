# Frozen run scheduling

Use `python3 -B scripts/compat.py run compat.benchmark.test_shards --timeout 90`
to exercise dependency scheduling and the [F02 ledger](ledger.md) without a server.
The [fixture](test_shards.py) demonstrates the five-case graph and the
private input and output types.

The scheduler takes one validated run, scope, profile and case dependency map.
Each case needs a list of prerequisite case IDs, exact repository input paths,
positive GitHub issue numbers, a fixed number of attempts for each leg and a
positive integer timeout in seconds for the whole case. Use the same attempt
counts as the frozen scoring rules. A case stays on one worker with both
sides, every required leg and all its retries. Never split the state of a
partially executed case between workers.

Version 2 of the private schedule includes the run ID, the legs of each
case and its ordered step IDs. Before collecting a new run, regenerate and
pin the schedule from the original profile and bindings. Version 1 lacks
the information needed to diagnose an absent leg during collection. Keep
old schedules with their original verifier for historical analysis.

1. Before starting, call `shards.schedule(run, scope, profile, bindings, parallel=3)`.
   Keep the returned plan and `shards.digest(plan)` in independent custody.
   Changes to any pin, environment, case, prerequisite or resource setting
   invalidate this schedule. Every wave is a barrier. Launch one disposable
   job per case, capped at the requested parallelism. Give capacity cases
   their own wave on dedicated hardware. The deadline is the sum of the
   maximum declared job durations in each wave. A runner must enforce these
   limits and carry out cleanup. The scheduler itself starts no processes.
2. Use `selectors`, `issues` or `changed` for focused diagnosis. Affected cases
   invalidate their consumers. Their prerequisites are restored to the plan.
   Shared and unmapped changes trigger a full rerun. Report omitted cases
   explicitly. An omitted case cannot inherit a pass from another build.
3. For each job collect every observation in an `ingest.shard` and return
   `shards.envelope(plan, case_id, batch)`. Include blocked attempts. Send
   data through the private artifact channel, retaining all original outputs.
4. Call `shards.reconcile(plan, envelopes, trusted_plan=expected_hash)` to
   identify absent jobs. A missing job appears in the returned list. A
   delivered job must include one record for each planned leg, attempt,
   side and step. Blocked observations still need a body. A job that loses
   an entire leg or duplicates a record fails at collection even when its
   remaining attempt numbers look complete. The ledger and comparison
   still need to validate the evidence and its meaning.
5. Call `shards.finalize(out, run, scope, profile, bindings, envelopes,
   parallel=3, trusted_plan=expected_hash)` to rebuild the full schedule and
   produce one ledger receipt in a fresh directory. It enforces all required
   sides, steps, legs and attempts. A focused subset, stale job, duplicate,
   changed environment or hidden retry fails before a valid receipt is issued.
   Preserve the receipt separately. Run the independent comparison and
   [score](scoring.md) only after verification.

For a complete HTTP contract profile, the [local retention command](retention.md#retain-a-complete-http-shard-delivery)
performs steps 4 and 5, reconstructs the sanitized report and checks the retained files.
It also diagnoses missing jobs by wave and lists the absent direct prerequisites.

This library provides no release authorization. Trusted metadata, artifact
retention, driver ownership, service supervision, timeouts and protected
execution remain obligations of the calling runner.

## Select a rerun from the repository history

For a private diagnosis, retain the base SHA from the prior comparison and
the new candidate commit independently. Use the SHA-256 of the new **full**
schedule and the original concurrency setting. The candidate must match
the run and inventory. Git must have both commits and enough local history
to establish ancestry. The working tree and index are ignored.

```bash
umask 077
b=tests/compat/benchmark
args=(--base "$BASE" --head "$CANDIDATE" --schedule-sha256 "$FULL_SHA256"
      --parallel 3 --run "$RUN" --scope "$SCOPE" --profile "$PROFILE"
      --bindings "$BINDINGS" --out "$PRIVATE/focus.json")
python3 -B "$b/shard_focus.py" write "${args[@]}"
python3 -B "$b/shard_focus.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_shard_focus --timeout 90
```

The command checks the full schedule, then compares the two committed
trees. It disables rename detection so both sides of a move participate
in selection. Deletions, mode changes and submodule changes count. The
comparison uses NUL-separated names. Empty diffs, unsupported paths and
shared or unbound files retain every case. Missing history or inconsistent
receipts block planning with exit 2.

Keep the private output and its printed digest. Verify with the original
inputs before dispatch. Review the selected waves and explicit omissions.
The command starts no workers and issues no passes. Never substitute the
focused digest for the full schedule when collecting release evidence.

## Collect private deliveries in waves

On a private local filesystem with hard links, use the inputs of a
pinned **full** schedule. Start the collector before allowing the
trusted worker controller to submit any results.

```bash
umask 077
b=tests/compat/benchmark
python3 -B "$b/shard_watch.py" --run "$RUN" --scope "$SCOPE" \
  --profile "$PROFILE" --bindings "$BINDINGS" --parallel 3 \
  --schedule-sha256 "$FULL_SHA256" --out "$NEW_PRIVATE_DIR"
python3 -B scripts/compat.py run compat.benchmark.test_shard_watch --timeout 90
```

The collector creates the directory once. Each atomic `wave-N.json`
starts at N=1 and names the schedule digest and current jobs. Validate
that digest and wave against the controller's own plan. For each job
write the step 3 envelope to a temporary file **outside** `incoming/`.
Publish it once into `incoming/` under `publication.alias(case_id) + ".json"`
with a hard link. Leave previous deliveries in place. Use a new run ID,
schedule digest and directory for every attempt.

The monotonic deadline starts before each ticket appears. Delivery,
validation and hashing must finish before the job limit and the total
schedule limit. Submit all legs, both sides and every attempt even when
blocked. Before accepting a file, the collector checks the driver and
leg against the frozen case and applies the [F02](ledger.md) transfer
and measurement rules to its observations. For example, a reverse copy
with CE as its origin or a boolean duration stops the wave. The file
stays in `incoming/` without an accepted hash. No dependent wave gets
a ticket and no ledger is written. A blocked attempt with a diagnostic
body still counts towards collection and gives no behavioral credit.

After each wave, the collector checks the exact set of tickets and
deliveries. A changed ticket, an indirect file or a changed earlier
delivery stops dispatch before the next ticket. Every barrier, including
the last one, must finish strictly before the total deadline. If the final
barrier reaches that deadline, the collector retains the accepted hashes
and records a timeout even when no jobs remain. It issues no ledger receipt.
Keep writers on a private local filesystem.
The collector caches digests for unchanged files between barriers using
device, inode, size and nanosecond modification and change times. These
checks cannot prevent concurrent writes. After the last wave the
collector reads every input again without that cache before sealing the
private ledger. Final reconciliation and ledger writing follow the
delivery deadline.

The collector writes the ledger to a temporary directory on the same
filesystem. It reopens that ledger, checks every primary observation and
compares the run, scope, profile and event order with the delivered
batches. A valid F02 receipt for reordered attempts still fails this
check. Before moving the ledger into place it checks the spool contents
and rehashes each ticket and delivery without cached timestamps. A
failure or interruption during this readback discards the staged ledger.
The incoming files, tickets and original accepted hashes remain available
for diagnosis. A delivery changed after acceptance can therefore have
an accepted hash and still invalidate the run.

Save the printed receipt independently and verify the ledger before
comparison. Require the complete collector status as well as the ledger.
The final rename and status write are separate filesystem operations.

Exit 0 means collection finished, including when every observation is
blocked. Exit 2 indicates invalid inputs, timeout or a failed check.
SIGINT and SIGTERM request exit 130. Inspect `status.json` for the last
wave, pending aliases and accepted file hashes. On failure, `unaccepted`
covers the entire plan, including later waves. Each row has a private case
alias, wave, observation budget and missing direct prerequisites. The list
uses the collector's acceptance record. A file that arrives after its
deadline remains unaccepted even if it is present on disk. An empty list
does not confirm success. A ticket or the ledger may have failed after
the final job arrived. Retain partial attempts.
The controller must cancel its own workers on failure or interruption.
This command has no service credentials and launches no workers. It
cannot attest execution order on remote machines, authorize a release
or provide matched capacity. It refuses capacity jobs.

### Reopen a finished collection

Keep both SHA-256 values printed by the collector outside its directory.
`receipt` pins the ledger. `status_sha256` also binds that receipt to the
schedule, delivery filenames and hashes, final wave, empty pending list
and zero release credit. The collector checks its tickets before sealing.
For an independent check, first stop the worker controller and all writers.
Reopen the same immutable directory with the original schedule inputs.

```bash
python3 -B "$b/shard_watch.py" --run "$RUN" --scope "$SCOPE" \
  --profile "$PROFILE" --bindings "$BINDINGS" --parallel 3 \
  --schedule-sha256 "$FULL_SHA256" --out "$NEW_PRIVATE_DIR" \
  --verify-status "$STATUS_SHA256"
```

Use the saved pin. Deriving it from the directory under review would lose
the independent check. Exit 0 with `verified=true` requires every ticket in
order, an exact delivery set, a matching status and a verified ledger.
Each original observation and attempt must match the corresponding ledger
record. After reading the ledger, the verifier checks the spool contents,
tickets, deliveries and pinned status again. A changed ticket, missing
shard, replacement ledger, stale status or extra file blocks verification.
Stop writers before this check. Files can still change after their last
read. No worker starts and no file is written in this mode. Initial
collection prints `verified=false`.

The check establishes consistency of the retained files. It cannot prove
remote job timing, protected execution, artifact retention or a positive
compatibility result. A complete ledger can contain only blocked attempts.

For full HTTP contract profiles, [retain the collected report](retention.md#retain-a-complete-http-shard-delivery)
using both saved pins. Keep the original spool intact alongside the separate
retention directory. A verified collection can still produce exit 1 when
the retained comparison contains differences.

## Rehearse a full schedule with local workers

Use [shard_owned.py](shard_owned.py) with the same four private inputs,
concurrency and independent full schedule pin as the collector. Python
3.11+ on Linux and a private filesystem with hard links are required.
Choose a new directory outside the checkout and inventory for every run.

```bash
umask 077
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_shard_owned --timeout 120
python3 -B "$b/shard_owned.py" --run "$RUN" --scope "$SCOPE" \
  --profile "$PROFILE" --bindings "$BINDINGS" --parallel 3 \
  --schedule-sha256 "$FULL_SHA256" --out "$NEW_PRIVATE_DIR"
```

This offline controller launches one fixed Python child per ticketed
case. It passes JSON through standard input and drops the host environment.
It accepts no commands, hooks, URLs or service credentials. Each worker
records every step on both sides of each scheduled leg and attempt as
`blocked` with stage `offline_rehearsal`. The rehearsal refuses capacity
jobs. The local limits are 4,096 cases, 4,096 observations per case,
100,000 observations overall and one day of planned wave deadlines.

Before allocating workers, replace `--out "$NEW_PRIVATE_DIR"` with
`--budget-only`. Keep the same inputs and schedule digest. This rechecks
the inventory, bindings and full schedule. It prints a JSON estimate
without creating tickets, reports, worker directories or a ledger.
No case IDs, paths or run labels appear in the estimate.

* `required.slots` counts each case's steps times its legs, attempts
  and both sides. `required.per_job` is the largest such count.
* `peak_slots` counts the largest wave by observations. The largest
  concurrent worker count appears separately as `peak_workers`.
  `required.deadline_s` adds the maximum timeout of each successive wave.
* Exit 0 means the plan fits the local limits. Exit 1 lists the overage
  for every exceeded limit in `excess`. Invalid inputs, a stale pin or
  capacity work on this controller exit 2 without an estimate.

For a breakdown, use `--wave-demand` instead of `--budget-only`.
The same checks and exit codes apply. Each `wave_demand` row gives the
one-based wave number, concurrent `workers`, `slots` and `deadline_s`.
The following fields appear both per wave and as totals across all waves.

* `leg_attempts` counts attempts across legs, before multiplying by steps
  and sides. `peak_leg_attempts` is the largest wave count.
* `worker_seconds` adds each worker's timeout once, including all attempts
  within that timeout. Two simultaneous workers with 5 s and 25 s budgets
  reserve 30 worker-seconds within a 25 s wave. These are planned limits.
* `worker_bytes` counts logical JSON bytes that the fixed offline children
  would write on complete delivery, including final newlines. Hard-linked
  deliveries count once. `peak_wave_bytes` gives the largest single wave.
  Worker files persist across waves, so allow for the total plus filesystem
  overhead, tickets, reports and ledger storage. No trials are expanded.

Use `--slot-batches` with the same full schedule pin to plan work that
exceeds 100,000 observations. Each row of `slot_batches` takes as many
consecutive whole waves as fit. The inclusive `first_wave` and `last_wave`
refer to the original schedule, starting at 1. Read the ranges in order.
The first wave of a later batch still depends on all earlier barriers.
Each job, including both sides of every step, leg and attempt, belongs
to exactly one range. The rows total jobs, slots, leg attempts, wave
deadlines, worker-seconds and logical worker bytes.

If one wave exceeds the slot limit or the full schedule exceeds the job,
per-job or deadline limit, the list is empty and `slot_batches_sha256` is
null. Otherwise the digest is `shards.digest(dict(schedule_sha256=FULL_SHA256,
slot_batches=rows))`. Keep the original schedule pin and regenerate the
entire list to check it. A batch cannot be dispatched or collected as an
independent full schedule.

The exit code still reflects the **full** budget. For example, a plan
with 140,208 slots can yield two ranges of 99,360 and 40,848 slots.
It still exits 1 with `excess.slots` of 40,208. This mode starts no
workers and issues no evidence. An oversized execution with `--out`
still exits 2 before creating a directory.

### Rehearse more than 4,096 offline jobs

`shard_runs.py` starts from the same complete pinned schedule. It packs
consecutive whole waves into runs of at most 4,096 jobs and 100,000
observations each. A wave must fit by itself. Each job still has a limit
of 4,096 observations. The original 86,400 second ceiling applies to the
entire sequence. Dedicated performance work is ineligible.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_shard_runs --timeout 90
inputs=(--run "$RUN" --scope "$SCOPE" --profile "$PROFILE" --bindings "$BINDINGS"
        --parallel 3 --schedule-sha256 "$FULL_SHA256")
python3 -B "$b/shard_runs.py" "${inputs[@]}" --plan-only
```

Inspect the inclusive wave ranges and counts and save the returned
`runs_sha256` independently as `RUNS_SHA256`. Plan mode exits 0 for a
valid partition, even when the original single-run budget is exceeded.
It writes no files. Keep the same inputs and parallelism.

```bash
python3 -B "$b/shard_runs.py" "${inputs[@]}" --runs-sha256 "$RUNS_SHA256" --out "$NEW_PRIVATE_DIR"
```

Each `run-N` has a fresh supervisor, local wave numbers starting at 1 and
its own `owner.json`. Tickets bind the local plan to the ordered layout,
session and preceding receipt. Each run completes before the next starts.
Allow space for all worker outputs together. The command reopens every
run before publishing `runs.json`. Save the printed `owner_receipt`
separately. Stop writers and repeat the command with
`--verify-owner "$OWNER_RECEIPT"` to verify all ranges without dispatch.

Exit 2 indicates rejection or a failed check. An interrupted worker run
returns 130. Preserve partial output and retry in a fresh directory.
All observations remain blocked. The sequence produces no F02 ledger,
paired results, compatibility credit or permission to release.

### Offline batch rehearsal

For a worker-only rehearsal, keep both the original schedule digest and
the non-null `slot_batches_sha256` printed by `--slot-batches`. Run all
ranges together in a fresh private directory outside the inventory and
checkout. Use the same parallelism as the estimate.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_shard_batches --timeout 90
python3 -B "$b/shard_batches.py" --run "$RUN" --scope "$SCOPE" \
  --profile "$PROFILE" --bindings "$BINDINGS" --parallel 3 \
  --schedule-sha256 "$FULL_SHA256" --batch-sha256 "$BATCH_SHA256" \
  --out "$NEW_PRIVATE_DIR"
```

Save the returned `owner_receipt` separately. Repeat the command with
`--verify-owner "$OWNER_RECEIPT"` to check the files without launching
children. An incomplete attempt must stay in its own directory.

The controller rebuilds the full schedule and all boundaries before
launch. It checks each batch of at most 100,000 blocked observations
before issuing the next ticket. The case cap, per-case cap, deadline,
worker ownership and prerequisite order span the whole run. Budget disk
for **all** tickets and worker files. Verification regenerates the expected
output one job at a time. This path creates no F02 ledger or release
evidence and cannot be used for matched performance or paired scoring.

### Single-ledger rehearsal

The same limits apply during execution. Altering concurrency can change
the wave deadline but cannot reduce the number of observations. Never
drop retries, legs or cases to fit a full plan. A draft estimate carries
`scope_approved=false` and gives no evidence of execution.

The controller verifies the ticket before launch. A worker must exit
successfully before the controller links its output into
`collection/incoming/`. Each observation carries a fresh ownership digest.
A prior delivery from an identical schedule fails this check. The collector
validates each slot and the controller checks each accepted file digest
against its own completed children. The controller reopens the sealed
collection with the verifier above before issuing its final receipt. It
also rebuilds each child's expected blocked output, checks the delivery
hash and verifies the original hard links.

A trusted supervisor can additionally bind the exercise to an F03 pair
through the [in-process interface](fixtures.md#supervisor-contract).
Keep the ordered pair of `Origin` objects in the parent. Pin
`shard_owned.lease_digest(full_sha256, (reference, candidate))` during
allocation and store it independently. Pass that pin and the same two
objects to `shard_owned.exercise(out, run, scope, profile, bindings,
parallel=3, trusted=full_sha256, origins=(reference, candidate),
lease_sha256=pin)` on the main thread. The callbacks must recheck the
supervisor's actual resources with bounded local operations. The
controller rechecks both leases before dispatch, while polling, at
acceptance, during sealing and after verification. Credentials and
resource addresses stay out of worker requests and receipts.
The offline CLI has no live lease. The tests simulate the supervisor
and replace a real directory between waves.

* Exit 0 requires a verified collection. Save the printed `owner_receipt`
  separately as the SHA-256 of `owner.json`, along with the status and
  ledger pins for `collection/`. Inspect the per-worker slot counts and
  exit codes. A complete rehearsal grants zero behavioral passes.
* Exit 2 indicates a rejected input, timeout or failed observation.
  SIGINT and SIGTERM during collection request exit 130. The controller
  terminates its own outstanding children, gives them one shared second
  to stop, then kills and reaps any unresponsive workers. Service cleanup
  stays with the F03 supervisor.
* Inspect `workers/` for partial writes and `collection/status.json` for
  accepted digests and unaccepted cases. Keep failed attempts. A complete
  collector status alone cannot confirm a successful owned exercise.

### Verify the original worker outputs

Keep the private rehearsal directory on the same local filesystem from
each worker's handoff until independent verification finishes. Leave
both names of each worker file in place, one under `workers/` and one
under `collection/incoming/`. Stop all writers before verifying. Save the
printed `owner_receipt` outside this directory as `OWNER_SHA256`.

```bash
python3 -B "$b/shard_owned.py" --run "$RUN" --scope "$SCOPE" \
  --profile "$PROFILE" --bindings "$BINDINGS" --parallel 3 \
  --schedule-sha256 "$FULL_SHA256" --out "$NEW_PRIVATE_DIR" \
  --verify-owner "$OWNER_SHA256"
```

Use the original inputs and parallelism. The command checks the saved
receipt, schedule, entire collection and ledger without launching workers
or writing files. It recomputes each job's wave, slots, successful exit
and blocked observations with the recorded owner digest. Each job in
`owner.json` also has a `handoff_sha256` over the device, inode, size and
nanosecond modification and change times recorded when linking the file.
Both names must still refer to that regular file with exactly two links.
A missing original, an extra output or a copy with identical bytes fails
verification with exit 2. Older receipts lacking handoff digests can
still undergo the separate collection check.

Exit 0 with `verified=true` confirms consistency at the time of the
checks. Initial execution prints `verified=false`. The checks cannot
exclude concurrent changes or attest files after their last read.
For a supervisor-bound rehearsal, use `shard_owned.verify` with the same
inputs, `owner_receipt` and the original independent `lease_sha256`.
This checks the recorded lease pin without contacting live services.
The CLI accepts only rehearsals without leases.

For a full HTTP contract profile, use the
[retention command](retention.md#retain-a-complete-http-shard-delivery)
with the original owner, collector status and ledger pins. Retain the
worker files alongside their hard links throughout verification.
An intact collection alone cannot verify an owned publication.

This exercises process ownership, deadlines and private handoff. Live
paired drivers, a protected release trigger, dedicated performance hosts
and verification against the real artifact store remain separate work.
