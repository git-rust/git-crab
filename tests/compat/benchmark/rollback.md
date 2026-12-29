# Rollback after acknowledged writes

D07 exercises recovery from a [D01 checkpoint](snapshot.md). The single
writer belongs to a synthetic PostgreSQL and bare Git fixture. The command
accepts no DSN, archive, credential, service name or external path. All
six live execution legs, including both direct swaps and converted replay,
stay at `not_run`.

## Reproduce

Use the [snapshot prerequisites](snapshot.md) with a short, private
`TMPDIR` outside the repository. The native run requires 630 MiB of free
scratch space before starting. The original and one fresh restore coexist.
A second restore starts only after the previous writer has been fenced and
its PostgreSQL process has stopped.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_rollback --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_rollback_budgets --timeout 90
GITCRAB_ROLLBACK_TEST=1 python3 -B tests/compat/benchmark/test_rollback_pg.py -v
umask 077
python3 -B tests/compat/benchmark/rollback.py --synthetic > "$(mktemp "$TMPDIR/d07-XXXXXX")"
```

The opt-in suite performs eight independent experiments. A healthy restore
must preserve every accepted operation. A receiver whose application role
cannot log in must stop before any submission or delta replay. A damaged
restore must identify the removed project and its outbox entry, a repeated
effect and an unexpected event. A damaged database delta must be rejected
before any delta writes.

The other four controls check how the journal handles replay and ID reuse.

- A duplicate of `write-4` under project ID 0 on the receiver must stop
  recovery before delta export.
- After replay, replace one project and one event with copies of different
  operations. Table sizes stay unchanged. Expect two losses and two
  duplicates, each attributed to its own operation and store.
- Rewind the identity sequence to `setval('projects_id_seq', 5, false)`.
  An actual insert must hit a unique violation. Reapply the rewind after
  that probe consumes the value. The readback must block the run with a
  changed `next_project_id` and no recovery point.
- On the final writer probe, a local trigger duplicates `write-5` under
  project ID 0. The first read and writer transaction succeed. Both the
  final readback and the offline decision must block verified rollback.

## Check recovery limits

Use the same isolated PostgreSQL 17 and Git prerequisites. Declare the three
inclusive maxima in integer nanoseconds **before** the trial. The example
uses zero loss and 60 seconds each for recovery and downtime as a positive
driver control. Production objectives remain unspecified.

```sh
umask 077
report=$(mktemp "$TMPDIR/d07-limits-XXXXXX")
driver=tests/compat/benchmark/rollback_budgets.py
python3 -B "$driver" --synthetic --rpo-ns 0 --rto-ns 60000000000 --downtime-ns 60000000000 > "$report"
sha256sum "$report"
```

Record the receipt separately. Keep the report private. Supply the trusted
digest in `RECEIPT` and the same targets on the same checkout to replay
the decision without starting a service.

```sh
python3 -B "$driver" --verify "$report" --sha256 "$RECEIPT" \
  --rpo-ns 0 --rto-ns 60000000000 --downtime-ns 60000000000
```

Replay checks the raw receipt, driver source digests, target values, journal,
four hash lists, writer transaction, stage order and derived intervals. It prints only the
assessment. A receipt binds captured bytes. It cannot authenticate the host
or rerun the original readbacks.

The source freeze and initial copy come from D01. For rollback, the monotonic
interruption starts immediately before fencing the receiver. The overlapping
intervals below all start there. Never sum them.

- `receiver_fence` ends once PostgreSQL and Git both reject writes.
- `rollback_to_read` includes the restore, delta, reconciliation and a fresh
  application-role read of every submitted project and head.
- Downtime ends at `rollback_to_write` when a separate application-role
  connection sees the row version returned by the restored writer.
- RTO ends at `rollback_verified` after a second SQL and Git reconciliation.
  Re-fencing and orderly shutdown are still mandatory for a passing trial.

The recovery point is the last submitted operation confirmed by durable
readback. RPO loss is zero only when all three submissions, including the
discarded response, reconcile on both sides. `response_age_ns` measures
the quiet interval between journaling that discarded response and
interruption. A missing or changed effect blocks the run regardless of the
RPO limit. A failed stage lists its blocked successors and yields no
recovery point or successful timings.

Exit 0 means all three synthetic limits were met. Exit 1 covers a blocked
trial, an exceeded limit or an unset objective. Check each result separately.
Omitting a limit leaves it unset and the overall result unresolved unless
another check already failed. For a negative control repeat the capture
into a new file with `--downtime-ns 1`. Expect `downtime` to exceed its
limit. Exit 2 rejects invalid targets or evidence, including retrospective
target changes. The standalone `rollback.py` command still checks integrity
alone and declares no targets.

## Evidence and limits

1. Fence both stores, capture the base and park the original cluster.
   Verify a fresh restore before allowing any receiver mutations. The
   fixture has a deleted ID, an account, an issue and a pending delivery.
2. Append and flush an independent intent for each of three operations.
   Each operation overwrites a Git blob and writes a linked project and
   pending event. The first also removes a branch. Keep two explicit
   acknowledgements. Suppress the final database response and resolve
   its outcome only by matching a durable read against the original intent.
3. Fence the receiver. Independently reconstruct operation IDs, sequence
   assignments, pending status, Git parents and payload SHA-256 values.
   Count projects and outbox entries by operation before joining them.
   Only the exact checkpoint rows are excluded. Check that the bound
   sequence has consumed ID 5 and can advance to 6 without calling
   `nextval` during reconciliation.
   Export the receiver's project and outbox rows via binary COPY, a Git
   bundle relative to the checkpoint and the observed ref deletion.
4. Stop the receiver and restore the original checkpoint into a third,
   independent PostgreSQL cluster. Apply the verified receiver data.
   The database transaction assigns IDs from the restored sequence.
   No project or Git contents are regenerated from client expectations.
   Verify readbacks, ancestry, refs, permissions, a writer update and the
   fence. A failed operation destroys that isolated restore.
5. The private JSON includes the synthetic journal, layer digests and
   independent `accepted`, `recovered`, `rolled_back` and `post_write` arrays.
   The last three are hashed from readbacks using the canonical ledger encoding.
   This follows the [capacity ledger](../../../tools/e8/capacity.md) pattern.
   A missing, repeated, changed or unexpected operation blocks the result.

Application and release readiness remain unresolved even on exit 0.
No application server, external delivery, production upgrade, concurrent
writer, service outage, power loss or live CE rollback is covered.
The suppressed reply models an uncertain acknowledgement without causing
network failure. The original parked database is never brought online.
