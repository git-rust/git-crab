# F03 repeatability and scoped stop evidence

Use [lab_isolation.py](lab_isolation.py) after two completed [direct runs](lab.md)
and one separate interruption before CE readiness. The verifier reads private
files and regenerates comparison reports in disposable scratch space. It does
not call Docker, start a service, attach to a fixture or perform cleanup.
Keep the selected Git commit and its migration blobs available locally. Each
preflight and both completed native probes must match the SQLx fingerprint
recomputed from that commit. Older receipts lacking the fingerprint cannot
satisfy this check. Preserve them separately.

## Offline controls

```sh
python3 -B scripts/compat.py run compat.benchmark.test_lab_driver --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_lab_checkpoints --timeout 90
python3 -B scripts/compat.py run compat.db_swap.test_bench --timeout 90
python3 -B scripts/compat.py run compat.db_swap.test_runtime_probe --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_lab_isolation --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_lab_interruption --timeout 90
```

The simulated runs exercise the supervisor, journal and report writers with
a Docker double. The second keeps a failed B startup alongside a started C.
The third interrupts allocation before readiness. Reusing the first ID in
the third journal and creator file fails verification even with a new hash.
The native controls cover a preexisting repository directory, an unrelated
SSH host key, a linked key and directory replacement during the workload.

The checkpoint tests replace a private creator file or journal with a copy
containing identical bytes, change a journal entry in place and vary the
allocation while simulated Docker agrees with the new bindings. Changing the
Docker host, context or journal path must block even inspection. Each change
must block the writer fence before any service or SQL command. The unchanged
control reaches database creation and scoped stop in the simulation.

The interruption tests start private Python processes for the supervisor
and workload. They send SIGINT and SIGTERM to the supervisor after the
child records ownership. Both must leave the two earlier receipts valid.
A child exiting 143 on its own or signalling itself fails review. Replacing
the creator file before SIGTERM must also fail review. The supervisor exits
143 and records `container_unverified` and `interruption_unverified`. Keep
the files for manual review. These tests exercise real signals with simulated
allocation and stop. They need no Docker daemon, ports, credentials or running services.

For runs prepared by the [release builder](lab.md), pass the same
`--build-receipt` digest to the driver and the isolation verifier. All
three preflights must record that exact digest. A missing or different
digest blocks review. Run the builder's verify command separately to
check the original binary and log.

Each preflight needs the same Docker Engine version, Linux platform,
architecture and total memory. Changing the daemon settings while keeping
the CLI version and image ID fixed can change these measurements. Older
captures without `facts.docker_engine` require a fresh run.

For a pinned set, keep the SHA-256 from the first `preflight --pin`
independently. Pass it to each `run --expect-launch` and the verifier.
The verifier recomputes it from each plan, validated preflight facts and
recorded timeout. It rejects mixed pinned and unpinned evidence and
changes to all three client records even if the capture hashes have been
regenerated. The summary distinguishes `launch_sha256` from the existing
`preflight_sha256` over normalized facts alone. For older unpinned runs,
omit `--expect-launch` and omit `--build-receipt` if no build pin was used.

## Keep independent receipts

On a dedicated, isolated host follow the [driver prerequisites](lab.md).
Use the same clean candidate, executable, CE pins and sample count each time.
Use new private output directories. For the third run interrupt the supervisor
with SIGINT or SIGTERM after ownership and before readiness. Wait for its
bounded cleanup. Preserve failed attempts separately. Never reuse their paths.

Record each receipt **before starting the next run**. Keep the hashes outside
the directories. The two completed runs use this ordered GNU SHA-256 manifest.

```bash
set -eo pipefail
(cd "$RUN" && sha256sum plan.json preflight.json journal.jsonl journal.jsonl.cid status.json \
  db_swap/results.json db_swap/diff.json db_swap/compat_report.md) | sha256sum
```

The interrupted run must have an empty `db_swap/`. Its journal must contain
exactly `allocation`, `owned`, `interrupted` and `stopped` in order. The
child records SIGTERM for the owned ID. In `status.json`, `shutdown.trigger`
must agree with the supervisor exit (SIGINT for 130, SIGTERM for 143).
Require `terminate_requested: true` and `child_exit: 143` for both. An older
capture lacking either observation requires a fresh interrupted run.
Keep the earlier capture unchanged.

```bash
(cd "$INTERRUPTED" && sha256sum plan.json preflight.json journal.jsonl journal.jsonl.cid status.json) | sha256sum

python3 -B tests/compat/benchmark/lab_isolation.py \
  --candidate "$CANDIDATE_SHA" --binary-sha256 "$APPROVED_BINARY_SHA256" --samples 100 \
  --expect-launch "$launch" --build-receipt "$receipt" \
  --first "$FIRST" "$FIRST_SHA256" --second "$SECOND" "$SECOND_SHA256" \
  --interrupted "$INTERRUPTED" "$INTERRUPTED_SHA256"
```

## Interpretation

Exit 0 confirms consistent evidence. The verifier requires the reviewed plan,
client versions and source pins across all three preflights. Only available
memory and free scratch and Docker space can vary, each above or at its minimum.
Both completed runs must report four distinct PostgreSQL system identifier
digests across the two pairs. The interrupted run stops before readiness.
The two completed runs must also have distinct native repository host key
digests. Reusing the first host key with a fresh database and container ID
fails verification even after recalculating the receipt. Older captures
without either identity require new runs. The checked host key digests
are excluded from `runtime_sha256`. Distinct keys cannot establish physical
separation of the underlying storage.

The `runtime_sha256` comparison excludes the checked cluster identifiers.
For CE, `runtime.workers.assignment_sha256` must match across completed
runs. For example, assigning five threads to mail and twenty to imports
in the first run, then reversing those capacities in the second, changes
the digest despite equal totals. The probe sorts the list of
`[concurrency, queues]` pairs by concurrency and then by queue list,
retaining duplicates. It hashes the compact JSON array with ASCII escapes
and no trailing newline. Process registration order can vary. Queue order
within a process is significant because Sidekiq supports strict priority.
The CE 19.6.2 endpoint omits queue weights and scheduling mode. Equal
digests cannot establish equal scheduling or job delivery. Older summaries
with counts alone require fresh captures.

For GitCrab workers, it compares queue names, enabled flags and the
`workload` summaries after checking both samples against the
[readiness limits](lab.md#origin-readiness). Transfer limits must agree
even when both samples show zero activity.
Sample age, lease age and each queue's heartbeat age can differ in seconds.
For example, a mail heartbeat age of 2 seconds in one run and 3 in the
other is valid. An age of 61 seconds fails even if repeated in both runs.
Changing whether registry cleanup is enabled also fails.

The two `worker_samples_sha256` entries identify the original GitCrab
`runtime.workers` summaries in run order using the ledger JSON encoding.
The independent receipts still cover every byte of the captured files.
All other runtime fields must agree, including CE worker capacity, locale,
services, extensions and migrations. Native history length must match the
source count. The two direct verdicts can differ. The summary retains each leg.

Exit 2 means inconclusive evidence. Reused labels, IDs, ports or files,
symlinks, changed receipts, missing stop evidence and forced termination all
prevent confirmation. A sequential port reuse also fails this strict comparison.
Only interruption exits 130 and 143 with a scoped stop before readiness qualify.

Stop all writers before verification. After regenerating the reports, the
verifier reopens all three captures and checks their receipts, directory
contents, ownership and links again. Each directory and file must keep
the same path, device, inode and change time throughout these checks.
Replacing the creator file with an identical copy during review yields
exit 2 even when the receipt still matches. Changes after the final read
can go undetected. A hash calculated later cannot establish the original
state of the files.

A scoped stop does not certify volume reclamation, database isolation or
unrelated host writes. The verifier assigns zero behavioral passes and
cannot authorize resume.
