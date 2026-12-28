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
GITCRAB_ROLLBACK_TEST=1 python3 -B tests/compat/benchmark/test_rollback_pg.py -v
umask 077
python3 -B tests/compat/benchmark/rollback.py --synthetic > "$(mktemp "$TMPDIR/d07-XXXXXX")"
```

The opt-in suite performs three independent experiments. The first requires
all accepted operations to survive. The second removes one project and its
outbox entry, repeats a different effect and injects an unexpected event
after applying the delta. All three discrepancies must be detected. The
third damages the generated database delta and requires refusal before
any delta writes.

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
   Export the receiver's project and outbox rows via binary COPY, a Git
   bundle relative to the checkpoint and the observed ref deletion.
4. Stop the receiver and restore the original checkpoint into a third,
   independent PostgreSQL cluster. Apply the verified receiver data.
   The database transaction assigns IDs from the restored sequence.
   No project or Git contents are regenerated from client expectations.
   Verify readbacks, ancestry, refs, permissions, a writer update and the
   fence. A failed operation destroys that isolated restore.
5. The private JSON includes the synthetic journal, layer digests and
   independent `accepted`, `recovered` and `rolled_back` arrays. The latter
   two are hashed from actual readbacks using the canonical ledger encoding.
   This follows the [capacity ledger](../../../tools/e8/capacity.md) pattern.
   A missing, repeated, changed or unexpected operation blocks the result.

The reported monotonic intervals overlap. Recovery to read and to write both
start with the receiver fence. The source copy duration is separate.
No RPO or RTO target has been declared. Readiness remains unresolved even
on exit 0. No application server, external delivery, production upgrade,
concurrent writer, service outage, power loss or live CE rollback is covered.
The suppressed reply models an uncertain acknowledgement without causing
network failure. The original parked database is never brought online.
