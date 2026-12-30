# Recover E8 Forge data on CE 19.6.2

[Initialize the CE helpers](../../../tests/compat/README.md#set-up-the-ce-helpers) before preparing the destination. Use this converter only for the synthetic [E8 exchange](../exchange.md).
Version 1 accepts the round A shape in [shape.v1](shape.v1), the private
E7 projects and the loopback integration. Supply the original Forge SQL
dump and matching archive from the same fenced run. The converter reads
no request log. Production data and other source shapes remain unsupported.

The candidate check accepts ordered SQLx histories ending at 284–311 or
315–320 and the exact migration trees for 387 and 395. Before replay,
the converter compares each SQLx checksum with its file in this checkout.
For 387 and 395 it also checks a pinned digest of every version and SHA-384
checksum in order. The histories contain 336 and 343 rows respectively.
Migration 393 is absent.

Run `FORGE_BIN=/absolute/path/to/forge-server bash tools/e8/test-schema.sh`
against a build of this revision. The test restores separate 387 and 395
fixtures. It checks each existing prefix from 383 through 395 and rejects
failed migrations, incorrect checksums and a missing 363, even when both
the dump and the checkout omit it.

A separate GitCrab dump exercises four project identities, their runner
and merge settings, daily fetch counts, a membership request, an account
timestamp and a repository health report. The test compares these after
restore along with CI job services, retry counts and the pipeline trigger
link. It also checks the namespace runner defaults. This dump exercises
GitCrab recovery and must fail the CE replay checks. An actual CE restart
and a second workload round remain necessary to measure compatibility.

Migration 302 adds resumable migration state. With PostgreSQL 17 and Python 3 on PATH,
run `bash tools/e8/test-schema.sh --fixture-302` from the repository root.
The test applies the 0302 DDL in a temporary cluster on a private Unix
socket and simulates SQLx history with the repository migration digests.
From 302 onward the converter proceeds only when both `migration_runs` and
`migration_checkpoints` exist and are empty. The test checks this case and
rejects a failed upgrade, a missing table, a started run and a completed
stage. The exchange cannot resume an imported migration on CE.

At 303–311 the converter also checks each affected table from its migration
onward. Account imports, commit comments, issue and snippet notes, review
note awards, resource events, review context commits, label subscriptions
and release milestone links must have empty tables. A missing table blocks
conversion. The full schema test checks all nine boundaries.

Versions 312–314 have no migration files. Starting at 315, pipeline names
must be null. Starting at 316, job erasure timestamps must be null too.
From 317 onward the converter also requires an empty `ci_resource_groups` table and null
`ci_jobs.resource_group_id` values. The CI replay cannot preserve these fields.

From 318 onward the converter requires an empty `wiki_notes` table.
From 319 onward it checks that the sole live `Guide.md` edit belongs to the
Git project and matches the wiki's `main` commit. Both the Git blob and the
Markdown row must contain the exact round A text before replay. The Reporter must read the same
`Guide` slug on CE. At 320, reject any project stars, including those
without a known date. On 387 and 395, check daily fetch counts across all dates, including
projects with no rows. Refuse values outside the positive CE integer range.
The reverse procedure verifies the project and namespace mapping before
writing counts and checks them again after restart.

Run `bash tools/e8/test-early-state.sh` for the individual 321–341 boundaries.

For SQLx 323 and 327, point `psql` at a disposable PostgreSQL 17 database.
From the repository root, run [the note ID checks](../test-reverse-note-ids.sh)
and [the list checks](../test-reverse-list-iids.sh) with Bash. Both use temporary
tables. Run `bash tools/e8/test-reverse-ci-385-387.sh` to compare synthetic
trigger histories and inherited runner settings across a restore and restart.
It starts its own PostgreSQL 17 cluster on a private socket.

After checking the SQLx ledger, connect to each frozen GitCrab copy using
an account with read access to the relevant tables and sequences. Keep writers
stopped because sequences can advance outside a transaction snapshot. Use the
same revision of each query on both copies. The following example assumes
SQLx 387 and runs from the repository root.

```bash
psql -XqAt -v ON_ERROR_STOP=1 -f tools/e8/reverse/source-note-ids.sql || exit 1
psql -XqAt -v ON_ERROR_STOP=1 -f tools/e8/reverse/source-list-iids.sql || exit 1
psql -XqAt -1 -v ON_ERROR_STOP=1 \
    -c 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY' \
    -f tools/e8/reverse/source-ci-385-387.sql || exit 1
```

Compare the [note ID](source-note-ids.sql), [list](source-list-iids.sql)
and [CI](source-ci-385-387.sql) results with their counterparts, including
reserved IDs and digests. A missing row, a changed digest or a
query error requires investigation before replay. These checks cover source
snapshots. Verify the mapped values separately on CE after restart.

Both 387 and 395 require local histories, default runner policy and an exact
receipt for the issue hook and the temporary push hook. Retain the private
`forge-deliveries.json` generated by the paired driver with its checksums.
A missing receipt, a pending or uncertain claim, a changed
payload, unmapped grants, discussion identities or trigger history stop the
conversion. A null MR description must survive as null. The conversion never
replays the delivered hook. Its CE history and the unsent mail are checked
again after restart.

On 395, keep access requests enabled for all projects and namespaces.
Each project must enable source branch removal after merge and group
runners, with `skip_branch_pipelines_for_mrs` set to false. Both
`membership_requests` and `project_repository_health` must exist and be
empty. Every CI job must have `services = []` and `retry_remaining = 0`.
The converter rejects other values before replay.

For each of the four accounts, 395 requires finite creation and update
times with `updated_at >= created_at`. The converter copies
`accounts.updated_at` to CE's `users.updated_at` in UTC with microsecond
precision. Retries and post-restart checks compare the recorded value
without rewriting it. On 387 the converter leaves CE's `users.updated_at`
unchanged.

Only complete migration histories are supported. Upgrade snapshots missing
296–299 before recording a new checkpoint. The converter rejects issue start
dates introduced by migration 300. Migration 301 adds reviewer notifications.

Restore issue and merge request estimates only after four confirmed creates
on a fresh target. Write the seconds directly to avoid fabricating system
notes or changing timestamps. Keep `estimate-receipt.json` with the private
recovery state. A retry verifies all values without modifying them. A legacy
relations receipt is usable only if the mappings and all estimates already
match. After a partial import with divergent values, use a fresh disposable
target. Any populated timelogs table remains unsupported. Run the
[SQL regression](../test-reverse-estimates.sql) in a disposable session.

Migration 294 renamed the project visit table to `navigation_namespace_visits`.
The checkpoint accepts project visits only. A group visit makes the row counts diverge.

Migration 295 adds wiki discussions. This workload has no wiki notes.

Migration 296 adds the group emoji catalog. The group in this workload has
no custom emoji. Both converters reject a populated catalog in that group.

Migration 297 records the marker issue's title change. On recovery, the
Owner creates the issue under its original title and changes it once.
After restart, verify that CE has one [system note](../issue-edit.sql)
with the original author and timestamp. Earlier Forge snapshots lack this
history, so recovery keeps the final title without recreating a note.

Recover each issue's creation and modification times in UTC with the state
events. A retry verifies these timestamps. After restart, compare all 44
transitions with the isolated source in event ID order for each issue. Check
the mapped issue and namespace, author, state and instant to the microsecond.
CE allocates its own event IDs. If the stored times differ or an
older relations receipt lacks modification times, start a fresh disposable
target from the original checkpoint. The [SQL regression](../test-issue-times.sql)
exercises recovery and retry on temporary tables.

After restart, compare the recovered merge request with the original review
and saved mapping, including both merge preferences. Once a mapping exists,
retry and restart must keep the same project, IID and target ID. A missing
or changed review stops recovery. Run `bash tools/e8/test-review-options.sh`
to exercise creation, retry and restart against local fixtures.

[Repository checks](repository-state.sql) supplement the fixed counts. A
completed measurement or a pending refresh must cover each populated repository.
CE recomputes all three. The original 79 pushes grow to 81 when the revocation
case runs. Runs with the push-triggered CI warm-up also include one Owner
push to `e8-proof-a` on the CI project, for 82 pushes in all. The revocation pair must create and remove the same temporary branch at
the main commit, first as the temporarily elevated user and then as Owner.
The branch must be absent at the fence. The importer compares every event
and author after replay, including the deletion with a null destination.

Migration 286 introduced the three project visits below. The standalone
README check adds a fourth visit by the Owner to the CI project. The Owner visited the
UI project, and the Reporter and Developer each visited the Git project.
Earlier captures include only the Owner visit. CE and Forge record another
visit to the same project when the interval exceeds 15 minutes. The UI
workload has two warmups, twenty measured visits and one screenshot, so
either converter can accept up to 23 distinct visits for that pair. Other
role and project pairs must still occur exactly once. Check the accounts and projects
before conversion and compare the entire mapped history including timestamps
inside the CE transaction. Reject a partial replay or an extra visit.

The CE post-receive worker protects `main` on the first push. The importer
polls for exactly one such rule before applying additional protections.
It aborts for a missing, duplicated or mismatched rule.

## Disposable lab

Set `CE_REVERSE_CONTAINER` to the disposable container name and `PRIVATE`
to a private scratch directory outside the checkout.

Use a private Omnibus FOSS container running image
`sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831`.
The E8 lab maps container port 8080 to 127.0.0.1:3457. Stop its proxies,
Registry, clients and Forge writers first. Run the E8 fence once to leave
only PostgreSQL running. Start at the second block if the exchange already
fenced this instance.

```bash
export E7_CE_CONTAINER="$CE_REVERSE_CONTAINER"
bash tools/e8/fence.sh --stop-synthetic "$PRIVATE/new-fence"
```

Set `CHECKPOINT` to the private exchange directory with `direct/forge.sql`,
`forge.tar` and both SHA256SUMS files. Set `E7_LABEL` to the original run ID.
Point `E7_REGISTRY_BIN` at the pinned GitLab Registry v4.43.0-gitlab binary.
The test host used PostgreSQL 17.12 tools, Node 24, jq 1.7, Git 2.56,
Git LFS 3.6, OpenSSH, OpenSSL, curl, Docker, GNU tar and unzip. Run as
a non-root user with the PostgreSQL binaries on PATH. Keep the private
directory throughout the rehearsal and round B.

```bash
umask 077
export FBASE="$(mktemp -d /dev/shm/reverse.XXXXXXXX)"
export PGHOST="$FBASE" PGPORT=18559 PGUSER=bench PGDATABASE=postgres
export CE_REVERSE_URL=http://127.0.0.1:3457
bash tools/e8/reverse/fixture.sh --fresh-synthetic
bash tools/e8/reverse/driver.sh rehearse
jq -e '.complete and .reconciled and .restarted and .original_isolated' "$FBASE/proof.json"
```

The fixture saves the two old database OIDs and hashes the fenced storage.
It disables connections to those databases, renames them and places the
original repositories, uploads, shared files, SSH grant list and Redis dump
under a root-only directory. It creates a new CE schema with system accounts
and zero projects. Use a fresh container or the rotation below for a new run.

`prepare` restores the source on a private Unix socket. `import` reads that
copy in read-only transactions. It creates accounts, assigns observed access,
copies Git objects and LFS, and reconstructs application state. Before
enabling CI it checks the pinned Omnibus Sidekiq log for completed push
workers for every eligible ref in the same push on the new project.
Missing evidence or an unexpected pipeline or job stops the import.
This prevents a delayed worker from taking a source pipeline ID. It imports
existing CI history through CE models without running jobs. It retains the
completed delivery and recomputes repository size and commit count for the
Git, CI and Registry projects. It keeps one notification in `queue-receipt`
without sending it. Keep this file with the private recovery state.
E8 does not deliver mail.

`rehearse` stops the first import after access restoration with status 75.
It then runs two imports and compares IDs. To retry before client writes,
keep the private directory and run `bash tools/e8/reverse/driver.sh import`
with the destination Registry stopped. An unexpected partial object or
mapping mismatch requires a new disposable lab from the same checkpoint.
Never repeat an import after admitting round B writes.

`verify` starts the recovered Registry on 127.0.0.1:18567, restarts Puma,
and checks the recovered data with Git and HTTP clients. The negative checks
change private copies of actual responses. They reject a foreign marker, lost
LFS payload, extra grant and duplicate delivery. Use the paired driver for
inherited edits, deletions and durability after another restart.

Keep credentials, `map.json`, `relations.json`, `push.map`, `queue-receipt` and
the Registry map private. Keep each project's `.map` and `.project` files and
the Git `projects` list alongside them. The receipt check compares these with
the combined map, source project IDs and current CE routes on initial import
and after restart. Run `bash tools/e8/test-reverse-project-maps.sh` and
`python3 -B tools/e8/test_reverse_project_links.py` for the offline checks.
CE uses new passwords and PATs. Original sessions,
password hashes, token digests and host keys never grant access to CE.
The [credential check](../revoke.sh) also requires the Developer's revoked
token to remain visible. CE stores the revocation and last-use information
with a null token digest. The client retries the revoked token and deleted
SSH key before writing to CE and again after restart.
The public SSH keys keep their original owners. The recovered external
wiki URL comes from the authenticated encrypted integration. The lab disables
signup and permits the loopback callback on port 39623.

After both clients finish, stop external services, fence the target and
restore the previous lab. Keep the converted databases and storage isolated.

```bash
export E7_CE_CONTAINER="$CE_REVERSE_CONTAINER"
export MAP="$FBASE/map.json" CE_REVERSE_CREDS="$FBASE/creds.json"
bash tools/e8/reverse-registry.sh stop
bash tools/e8/fence.sh --stop-synthetic "$PRIVATE/converted-fence"
bash tools/e8/reverse/fixture.sh --restore-synthetic
pg_ctl -D "$FBASE/db" -m fast -w stop
```

Direct database exchange remains blocked by incompatible schemas.

## Two rounds on the same isolated Omnibus installation

The previous lab must already be parked by `--fresh-synthetic`.
For a new measurement, fence the active lab, choose a new empty private
`FBASE` and set `PGHOST=$FBASE`. Run the following to provision empty CE for A.

```bash
E8_SLOT=a bash tools/e8/reverse/fixture.sh --rotate-synthetic
```

This starts the built-in Registry with a fresh database and starts logrotate.
Run A and save the checkpoint. Fence the active services, set a new
`FBASE` and `PGHOST`, and export the actual round A `E7_LABEL` for the
conversion. A provisional label used to provision A can differ from this ID.

```bash
E8_SLOT=b bash tools/e8/reverse/fixture.sh --rotate-synthetic
bash tools/e8/reverse/driver.sh rehearse
```

Each rotation isolates the current databases and storage, including live CI
traces if present. For B use the paired standalone Registry instead of the
built-in daemon. After B, use the restore procedure above to bring back the
first two database OIDs and original storage. The retired synthetic databases
stay closed to connections. Migration 285 permits inherited LFS defaults.
The converter requires an enabled effective policy for each of the four
projects and rejects any explicitly disabled policy.

Migration 286 records the original CE issue import source. Round A creates
all three issues locally. The source counts reject any issue import receipts
and the converter checks that CE returns `imported=false` and `imported_from=none`.

## Identifier checks

Verify the next project-scoped ID before accepting client writes. The importer
checks the next pipeline IID in a rolled-back savepoint. `sequences.sh` also
checks database sequences and scoped counters, including the deleted work item IID.

### Retry after an interrupted client run

Fence the disposable CE instance again. Check that the previous B client,
Runner, proxies, registries and converted Forge have stopped. Keep the
interrupted samples and both private target directories separately. Preserve
the original A files and their digests. Never replay the measured writes
against targets that have already accepted them.

For a fresh rebuild from the same A checkpoint, set `E8_B_ATTEMPT=2` on
the second invocation of the paired driver. The fixture checks that the
previously parked A databases remain closed and that their storage exists.
It parks the interrupted B databases and storage in a new slot. The
suffix accepts one digit from 2 through 9 and rejects a slot already in
use. A successful retry supplies its own timing window and comparison.
