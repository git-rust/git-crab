# Disposable direct exchange driver

`lab_driver.py` supervises the [direct DB Swap workload](../db_swap/README.md).
The plan lists the seed and replay cases, their checksum, PostgreSQL and Git transfer directions,
CE release, source revision, image digest and expected image ID. It runs offline.

```sh
python3 -B tests/compat/benchmark/lab_driver.py plan
python3 -B scripts/compat.py run compat.benchmark.test_lab_driver --timeout 90
```

## Preview a focused replay offline

Choose exact IDs from `cases.replay` in the full plan. Repeat `--focus` to
combine cases. The order of the arguments does not change the output.

```sh
driver=tests/compat/benchmark/lab_driver.py
python3 -B "$driver" plan --samples 4 --focus auth.reader --focus issues.note.preserved
python3 -B "$driver" plan --samples 4 --focus mr.branches
```

Both seeds keep the complete fixture. The same selection applies to B and C.
Each `replay` block lists its direct prerequisites in `requires` and keeps the
stateful calls in that [workload](../db_swap/workload.py) block together.
The first example retains fixture IDs, accounts, the project and issues
including labels. The second needs Git for the merge request's branches.
`perf.success` keeps every block so measurement follows all writes.
Blocks follow workload order. The case IDs within each block follow the
alphabetical manifest. Consult the workload for the exact request sequence.

`requested` lists the original selections, `omitted` lists every excluded
replay ID and `schemas` maps retained IDs to upstream validators where
available. Compare `cases_sha256` with the original `cases.json` bytes
and `full_plan_sha256` with the [ledger encoding](ledger.md) of the
unfiltered plan at the same sample count. Neither digest pins a binary.

Adding `--focus issues.create` to either example mixes in a seed-only case.
This returns exit 2 and `invalid_focus_or_manifest`, as do duplicate and
unknown replay IDs. Exit 0 on `plan` means the preview succeeded. The
preview starts no services and issues no behavioral passes. Even a preview
with no omissions cannot replace `plan.json` in an isolation review.
`preflight` and `run` accept only the full workload and reject `--focus`.
For a single-sided diagnostic, [replay selected blocks after restarting
GitCrab](seed.md#replay-selected-checks-after-a-local-restart) using the
digest of this preview.

## Run on a dedicated host

Use a non-root Linux x86_64 worker with outbound traffic blocked at the host and Docker network.
Prepare the [DB Swap prerequisites](../db_swap/README.md) with Python 3.12+, system Ruby
and `json_schemer` 2.4.0. Preload the pinned CE image on the local Engine at
`unix:///var/run/docker.sock`. The driver never pulls an image. Preflight checks for at least 8 GiB
of available memory, 12 GiB free under both `/tmp` and the Docker data root and four simultaneous
IPv4 loopback binds. These are minimum checks. Reserve additional space for shared disks and VFS.
Port probes release their sockets before the services start.

The memory check takes the smaller of host `MemAvailable` and the unused
hard limit at each visible level of the worker's cgroup. It reads the
process membership under `/proc/self/cgroup` and expects a unified hierarchy
at `/sys/fs/cgroup` or the v1 memory controller at `/sys/fs/cgroup/memory`.
With a 10 GiB parent limit and 4 GiB already in use, an unlimited child
has at most 6 GiB available. This blocks setup even on a larger host.
Missing or ambiguous membership, inaccessible counters and a group change
during the probe yield `capacity_probe`. The output omits cgroup paths.
The measurement cannot reserve memory or detect limits outside the
worker's visible hierarchy.

After confirming the pinned image ID, preflight queries the local Docker
Engine. The Engine must report Linux on `x86_64` or `amd64` with at least
8 GiB of total memory. This check catches an undersized engine even
when the worker has sufficient memory. It cannot measure free memory
inside a container. The launch pin includes the exact server version,
OS, architecture and total bytes under `facts.docker_engine`. The Docker
CLI version remains in `facts.clients.docker`.

The driver checks the Engine metadata again after the child exits.
A change adds `docker_engine_changed` and a failed probe adds
`docker_engine_unverified`. Either blocks success. These two observations
cannot identify a daemon replacement with identical metadata or guarantee
that resources remained available during the run.

Use a clean checkout with the pinned `tools/ce` submodule and an unchanged GitLab FOSS checkout
at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. The FOSS checkout may be sparse with the
REST schemas under `spec/fixtures/api/schemas`. Use only a trusted checkout,
toolchain and preloaded Cargo cache. Set `CARGO_HOME` and `RUSTUP_HOME`
explicitly when the worker uses those directories. Keep the build output
and log private. Store the returned receipt digest independently before
provisioning either origin.

```bash
git submodule update --init tools/ce
set -euo pipefail
umask 077
build="$(mktemp -d /tmp/ce-build-XXXXXXXX)/candidate"
candidate="$(git rev-parse HEAD)"
builder=tests/compat/benchmark/lab_build.py
report="$(python3 -B "$builder" build --candidate "$candidate" --out "$build")"
receipt="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["receipt"])' <<< "$report")"
binary_sha="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["binary_sha256"])' <<< "$report")"
python3 -B "$builder" verify --candidate "$candidate" --out "$build" --receipt "$receipt"
unset BASE_URL DATABASE_URL DOCKER_CONTEXT DOCKER_HOST FORGE_REPOS SWAP_LAB_JOURNAL
bin="$build/forge-server"
dest="$(mktemp -d /tmp/ce-pair-XXXXXXXX)/run"
inputs=(--candidate "$candidate" --ce-source ../gitlab-foss
        --binary "$bin" --binary-sha256 "$binary_sha" --build-receipt "$receipt"
        --out "$dest" --samples 100 --timeout 3600)
driver=tests/compat/benchmark/lab_driver.py
pinned="$(mktemp /tmp/ce-preflight-XXXXXXXX)"
python3 -B "$driver" preflight --pin "${inputs[@]}" | tee "$pinned"
launch="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["launch"]["sha256"])' < "$pinned")"
python3 -B "$driver" run --disposable --expect-launch "$launch" "${inputs[@]}"
```

The builder stages the pinned tree through a separate Git index, excluding
ignored build products. It runs `cargo build --release --frozen --bin forge-server`
under a temporary home. A changed checkout, changed tracked export, missing
lockfile, failed compilation or timeout prevents a receipt. Keep any failure
log for diagnosis and use a fresh destination on retry. The receipt binds
the command, commit, tree, lockfile, compiler versions, log and binary.
It records a local build. It cannot authenticate the worker or the toolchain.
Use a dedicated worker with egress blocked even with Cargo offline.

The `--build-receipt` option checks the original private bundle before
allocation and records the pin for [isolation review](lab_isolation.md).
Existing checksum-only diagnostics can still run without it. They cannot
establish how the binary was built.

Preflight uses a temporary home and queries only local tools, sources, capacity and Docker metadata.
It leaves the output path unallocated. The run repeats the checks, creates a new private directory
outside both checkouts and delegates seed, freeze, both replays, measurement and reporting to
`db_swap/bench.py`. Each run requires a fresh destination below an existing caller-owned parent
without group or public write access. Symlinks in the destination path are rejected.

Keep the first successful preflight pin outside all three captures for
[isolation review](lab_isolation.md). Reuse it with a fresh `--out` for
each launch. With `--pin`, preflight emits `launch.sha256` only after
every check passes. Hash the ledger JSON encoding of the object with
`kind` set to `lab_launch`, `version` set to 1, the complete `plan` including
cases and sample count, `timeout` in seconds and the validated `facts`
including any build receipt. Only the free scratch bytes, free Docker
bytes and available memory may vary. Each must still meet its minimum.

`run --expect-launch` recomputes the digest before starting the child.
For example, changing `--samples 100` to `--samples 4` after obtaining
the pin causes exit 2 with `launch_changed` and `container: not_requested`.
Incomplete facts give `launch_unverified`. A failed probe retains its
specific blocker such as `scratch_space` or `docker_image_probe`. Preserve
the new plan, preflight and status files for diagnosis. A pin cannot reserve
resources or validate a later checkpoint. Omitting both options retains
the independent diagnostic commands.

The transport check uses the T05 probes for Git, OpenSSH and ssh-keygen
on the launch PATH. It records a version and executable SHA-256 for each
under `facts.git_clients`. The two OpenSSH programs must be siblings.
Since ssh-keygen has no version command, it uses the sibling ssh version
and its own executable digest. The Git version must agree with the runtime
probe. No paths, banners or keys enter these fields.

After the child exits, the supervisor repeats the probes. A changed tool
adds `git_clients_changed`. An unavailable or invalid tool adds
`git_clients_unverified`. Either blocks a successful run. The isolation
verifier requires the same client records for both completed runs and the
interruption. Older reports lack these records. This checks two points in
time. It cannot attest a worker, prove a Git operation succeeded or replace
an authenticated HTTP or SSH exchange.

Preflight records the versions of `initdb`, `postgres`, `pg_isready`, `psql`
and `pg_dump` from the isolated PATH. Use released PostgreSQL tools with
the two-part version format. The server and cluster initializer must
agree on the major version. An older major of pg_dump cannot dump the
native server for C. A mismatched tool name, unsupported version string
or incompatible combination gives the `postgres_toolchain` blocker.

Use absolute PATH entries for those five programs. Preflight records each
launcher version and SHA-256 under `facts.pg_clients`, checking the file
on both sides of its version probe. The driver repeats the checks after
the child exits. A changed launcher adds `pg_clients_changed`. An unreadable
or invalid one adds `pg_clients_unverified`. Both prevent success even
when the recorded exchange passed. The isolation check requires identical
fingerprints in the two completed runs and the interrupted one. If the
installation uses a wrapper, this identifies the wrapper and reported
version. It does not measure downstream binaries or shared libraries.

## Origin readiness

Before issuing the CE admin token, repeat the startup check against
`/api/v4/projects` on the allocated loopback listener. Require a 200 JSON
list. Before creating native workload tokens, require a 200 JSON response
from `/health/ready` with both `database` and `storage` set to true.
Each application check has five seconds for the whole HTTP exchange,
including headers and the JSON body. A peer sending partial data cannot
extend the deadline. The probes ignore proxy settings and reject redirects,
duplicate fields and oversized bodies. Store only the successful checks
under each origin's `runtime.readiness`. Earlier captures without these
checks cannot establish origin readiness.

On Phase C restart, each HTTP attempt gets at most five seconds. Shorten
the last attempt and retry delay to fit the 120-second polling window.
A response arriving after expiry cannot start replay. The lab child uses
its real-time alarm for each application or restart probe and restores
the previous handler on success, error or interruption. An already active
timer blocks the probe before opening a connection.

Before creating workload identities each origin must present an SSH 2.0 identification
on its own loopback port within five seconds. The driver discards the banner. For CE it
also inspects Omnibus service states, requiring Gitaly, Workhorse, nginx, PostgreSQL,
Puma, Redis and Sidekiq to be running.

After admin bootstrap and before workload provisioning, probe the workers
on the same loopback endpoint. The lab child reserves its alarm for this
15-second check and refuses a conflicting timer. Each request has a socket
timeout of at most five seconds. Only an empty Sidekiq registration or
a GitCrab queue in its starting state can trigger another sample.

* CE must return registered processes from `/api/v4/sidekiq/process_metrics`.
  Require distinct host and PID pairs, positive concurrency, valid busy counts
  and assigned queues. Keep process, capacity and distinct queue counts, plus
  `assignment_sha256` for [repeatability review](lab_isolation.md). The digest
  covers each process's concurrency and ordered queues. It excludes hostnames,
  process IDs, start times and current busy counts. No queue names enter the
  worker summary.
* GitCrab must be serving with an active lease. Require a sample no more
  than five seconds old, lease age at most 30 seconds at sampling, and a
  successful cycle within the grace period of each queue in
  `src/health/workers.rs`. Only registry cleanup can be disabled. Reject
  errors, truncation, paused workers, stale clocks and missing queues.
  A starting queue must have no previous success, zero cycle errors and
  an untruncated sample. Check every other queue and the sample and lease
  ages before retrying. An error during startup stops provisioning even
  if a subsequent response would be healthy.
* On the fresh GitCrab origin, require idle queues and positive transfer
  capacity with no active transfers. Even a starting or disabled queue
  must report zero depth, running jobs, uncertain outcomes, retries and
  terminal failures, with both oldest pending and uncertain ages null.
  For example, a CI job waiting for a runner can have a recent successful
  worker cycle and a pending age of zero seconds. It still blocks seeding.
  This check applies before the first workload, outside the exchange replays.

The offline review requires both `runtime.workers` summaries. It rechecks
capacity and heartbeat ages at capture time. GitCrab's `workload` records
the five totals across all queues, active transfers and the transfer limit.
Older captures without these fields cannot establish readiness. The status
endpoint samples selected work at one instant. It cannot rule out future
scheduled jobs, prove exclusive ownership or establish job delivery. An
authenticated Git exchange also requires its own workload observations.

The private `runs.ce.runtime` and `runs.rust.runtime` records in `db_swap/results.json`
include the observed PostgreSQL version number, encoding, collation, character type,
timezone and installed extension versions. Each database must have a projects table and
nonempty migration history. Rails supplies the count and latest version. SQLx also
requires every migration to have succeeded with a 48-byte checksum.

Both origins require UTF8 and a permanent table or partitioned table at
`public.projects` with a non-null `id`. Check the observed type against
`bigint` on CE (FOSS 19.6.2 `db/structure.sql`) and `uuid` on GitCrab
(`migrations/0001_forge.sql`). A view with the same name cannot establish
schema readiness. The native initializer uses `--no-locale`, so its
collation and character type must both be `C`. Record the CE locale independently.

Require the installed Main extensions from the pinned FOSS
`doc/install/requirements.md` lines 148–152 on CE. These are `amcheck`,
`btree_gist`, `pg_trgm` and `plpgsql`. Native migrations use `plpgsql`.
Record versions and allow optional extensions such as `pg_stat_statements`.
The probe only reads the catalog. A missing required extension, a changed
project ID type or an older receipt missing this type blocks verification even
if two runs agree. The disposable PostgreSQL tests require the corresponding
extension packages. They exercise catalog observations on synthetic tables.

Both probes require access to PostgreSQL's `pg_control_system()` on the
disposable clusters. The reports contain SHA-256 digests of the decimal
system identifiers. Before either workload seed, the driver checks the CE
digest again and requires a different native digest. Native startup checks
that identity before creating workload tokens. Both digests are checked again
before fencing writers. A changed or shared cluster blocks the exchange.
Phases B and C reuse the exchanged stores and make no new origin claims.

For the native seed, create the private repository directory exclusively
before launching GitCrab. An existing directory blocks startup even if it
looks empty. GitCrab persists its SSH host key there (`src/ssh.rs`). Before
creating workload tokens and after running the workload, verify the original
directory identity and match the public key from `ssh-keygen -y` against
the single SSH listener fingerprint in that process's startup log.
Keep only its SHA-256 digest in `runs.rust.runtime.repository_host_key_sha256`.
The isolation check rejects a repeated digest across fresh runs.
This identifies reuse of the host key. A replaced key can conceal shared
storage, and the startup log alone cannot authenticate a later connection.

The native server version number must also match the preflight
`postgres --version` output down to the minor release. For example,
17.12 yields 170012. This is checked before creating native workload
tokens and again when reading evidence. The CE database has its own
version and is independent of the local tools. Older isolation receipts
without the initializer and readiness client versions need a new run.

Before allocating the pair, the supervisor reads the selected commit's migration
blobs and computes `sqlx_sha256`. Each line contains the decimal version, a colon
and the lowercase SHA-384 of the SQL file. Lines use numeric order and one LF
between records. The SHA-256 covers these bytes without a final newline. Gaps in
the source versions do not create synthetic records. PostgreSQL computes the same
digest from the installed history in the query that reads the count and latest
version. A missing or different pin stops the supervised native probe before
workload tokens and calls. The supervisor also recomputes the digest from Git
during evidence review. This does not check CE migration contents or attest
that the executable was built from the declared source.

Run the PostgreSQL controls on a disposable host with local PG tools.

```sh
python3 -B scripts/compat.py run compat.db_swap.test_runtime_probe --timeout 90
GITCRAB_SCHEMA_TEST=1 python3 -B tests/compat/benchmark/test_schema_pg.py
```

## Read the result

* `plan.json` and `preflight.json` record the intended workload, client versions, source pins,
  migration tree, measurements of available resources and setup blockers.
* `journal.jsonl` records the generated label, loopback ports, verified full ID, readiness and stop.
  `journal.jsonl.cid` contains Docker's original create ID. The child keeps the creator
  file's device, inode and change time, the open journal and the exact bytes it wrote.
  It checks those files, the Docker host and context, the journal path,
  and the original ID, label, ports and URL before each CE
  startup probe, before recording readiness and before issuing a command via
  `Lab.cmd`. Both sides of each container inspection must match the allocation,
  including the checks before fencing writers, copying data and restarting CE.
  Each PostgreSQL bridge connection, the repository install after moving the
  old tree and each restart probe also require the original allocation.
  Closing the journal expires the allocation, including after cancellation.
  A previous allocation cannot authorize a resume.
  Stop requires a fresh check of the full ID against that creator file, the
  pinned image, original label, exact loopback bindings and automatic removal
  setting. The journal records the initial and final inspections. The stop
  command must return the same ID. The private workload report carries the origin label.
  When SIGTERM interrupts an owned run, the child records `interrupted` in the
  intact journal with the same full ID before teardown. If ownership cannot be established, the
  driver skips stop and leaves the journal for manual review on the isolated host.
* `status.json` summarizes startup and counts separately for CE, GitCrab, B and C. A missing
  journal or inconsistent ID prevents success. `stopped` records successful completion of the
  scoped stop command. It does not certify post-stop volume reclamation.
* `db_swap/` holds private raw evidence, the diff and `compat_report.md`. The driver regenerates
  both reports in scratch space and checks them against the captured files before accepting a result.
  JSON object order and whitespace may vary. Duplicate keys, non-finite numbers and changes in
  the types of totals or verdicts invalidate evidence. The driver also [replays the raw
  samples](samples.md#recompute-privately) behind each measured leg, even when a different
  leg failed to start. A passing run requires the planned count, successful warm-up
  and timed requests, and all five PSS readings on each target.
  An ambiguous journal entry leaves container cleanup unverified.

Exit 0 indicates a successful preflight or a passing direct profile, depending on the command.
Exit 1 records failed or blocked comparisons. Exit 2 indicates invalid input, setup failure,
unverified cleanup or inconsistent evidence. Deadline expiry returns 124, SIGINT returns 130 and
SIGTERM returns 143. These three codes identify events observed by the supervisor.
A child independently exiting with one of these codes yields `child_error` and exit 2.
On cancellation, the supervisor requests graceful cleanup with SIGTERM on its own
child. The `shutdown` record in `status.json` retains the trigger, whether termination
was requested and the actual child exit. A late signal after the child exited,
a missing child acknowledgement or an unexpected exit leaves
`interruption_unverified` in the blockers.

The child defers interruption during bounded Docker allocation and stop. A further 1,600 seconds
allows for their timeouts. Forced termination targets only the newly created process group and
leaves cleanup unverified. Preserve the private journal for manual review on an interrupted host.
There is no automatic attachment, reuse, retry or broad cleanup.

For managed runs the child also defers SIGTERM and SIGINT while acquiring each
local PostgreSQL or GitCrab process handle and while stopping and reaping that
child. Cancellation immediately after spawn must unwind through the handle's
cleanup before a readiness check or workload can start. Readiness polling and
the workload remain interruptible. The process handles belong to this launch.
The driver never searches by name or recovers a PID from a previous run.

```sh
python3 -B -m unittest discover -s tests/compat/db_swap -p test_bench.py -k NativeCancellation -v
```

These controls signal the benchmark process just before a real child handle
returns and again during teardown. They substitute short-lived Python children
for the services. A passing result does not attest cleanup after SIGKILL or
host failure. Keep the failed run's directory and use a new destination for
a fresh run. The directory is evidence only, never a resumable checkpoint.

[Compare two completed runs and an interruption](lab_isolation.md) using
the saved reports and independent receipts. The offline tests simulate Docker.

## Coverage limits

This first profile accepts only newly provisioned pairs. Dedicated object, registry and callback
fixtures, independent job delivery, complete extension and service inventories, reproducible
builds, paired execution of focused replays, checkpoint resume, owned URL diagnostics, E8 conversion and ledger
integration are pending. The host supplies network isolation. Offline controls use a
Docker double for two distinct launches, a failed B with C observed, a mid-create
interrupt, a changed container label and an altered report. The cancellation
controls also signal private supervisor and child processes during simulated
provisioning. Live runs on a dedicated host remain necessary for release decisions.

### Diagnose a blocked preflight

Free space and the shortfall for each checked location are bytes. Memory and
scratch deficits are recorded independently even if the first one stops the
port probe. A missing measurement is unknown. A zero shortfall means only
that the checked minimum was available at that instant.

`image_id` is set only when the local image matches the pinned ID.
`docker_image_missing` means local inspection returned the daemon's exact
missing-image message for the pinned reference, exit 1 and no image data.
`docker_image_timeout` means inspection exceeded 30 seconds. Other failures,
including ambiguous replies, give `docker_image_probe`. All three block
launch before the Docker storage probe. Preflight never pulls images.
`docker_info_probe` means the Docker metadata query failed or reported
invalid data or an unsupported platform. `docker_memory` means the Engine
reported fewer than 8 GiB of total memory. Both stop the storage check.
`docker_storage_permission` means the runner cannot obtain space statistics
for the Docker data root. `docker_storage_unavailable` means the location
could not otherwise be measured. Neither permits startup. These results omit
the storage path and raw command output. `ruby_json_schemer_probe` means
the Ruby client could not load the exact validator inside the isolated
environment. A successful `ruby --version` does not test the gem.
