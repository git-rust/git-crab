# Convert the E8 CE fixture to a private Forge instance

[Exchange](exchange.md) records two separate experiments. The [direct probe](direct.sh)
expects GitCrab to reject CE's `bigint` project IDs before SQLx runs any
migration. GitCrab requires UUIDs.

Version 1 of [the offline converter](forward.sh) reads a disposable copy of the CE 19.6.2 checkpoint and creates a fresh Forge database. It covers the four benchmark users and their four private personal projects. The original instance had 758 other projects outside this scope. Do not use this script on a production backup or an untrusted archive.

## Account and member history

For SQLx 387 and 395, keep the original round A CE snapshot of the four
users, project grants, creators and timestamps inside the private conversion
directory. The converter requires existing user and repository mappings.
It preserves the access levels and credentials created during provisioning.
It verifies the history after restart and again after the API reads. A change
to the UTC activity date during verification stops the rehearsal.

For 395, all four CE `users.updated_at` values must be finite. The converter
sets `accounts.updated_at` after the profile update fires the account trigger.
It preserves the UTC timestamp to the microsecond even when it predates
the new account. The 387 schema has no account update timestamp.

On 395, keep access requests enabled for the projects, personal namespaces
and group. Pending project or group requests block conversion. Each
project must enable source branch removal after merge and group runners,
with `skip_branch_pipelines_for_mrs` set to false.

Run `FORGE_BIN=/absolute/path/to/forge-server bash tools/e8/test-late-identity.sh`
with PostgreSQL 17 to exercise the CLI import and a real database restart.

## Daily fetches

For SQLx 387 and 395, read each persisted project statistic and the matching increments
from the isolated, stopped Redis copy. Each positive increment must have one
scheduled `FlushCounterIncrementsWorker`. Interrupted flushes, duplicate or
missing jobs, unknown projects and unsupported totals stop conversion. Replay
checks all historical dates before verifying the recent owner and outsider
views. Run `bash tools/e8/test-forward-fetches.sh` with PostgreSQL 17 and
Redis for the local fixture.

## Prepare a reader

[Initialize the CE helpers](../../tests/compat/README.md#set-up-the-ce-helpers) before starting the import.

Use Linux with the paired workload prerequisites, PostgreSQL 17 tools, Ruby 3.4 with OpenSSL and YAML, Redis 7.2 and a local build of Forge with the complete CE assets. Keep the four users' original numeric IDs and usernames in `E7_CE_CREDS`. The converter issues fresh passwords and tokens. Sessions, password hashes, token digests and private SSH keys stay on the source side.

The [credential check](revoke.sh) revokes one Developer token and deletes its test SSH key. Forge retains the revoked token's owner, name, scope, dates and last-use information with a fresh random digest. Keep the private round A client directory until round B finishes. The client retries the original token and key before the first write and after restart. Both must fail.

For a fresh paired run, use four ordinary confirmed accounts with no existing SSH keys. Retain the default CE branch protection and local artifact storage. The pinned CE build writes live logs to `gitlab-ci/builds/YYYY_MM/project_id/job_id.log` when `ci_job_live_trace_enabled` is false. The fixture uses this default. The SSH bridge needs the default Docker bridge network. Set the allowlist for the loopback receiver as described in the exchange guide. Keep the workload at 22 successful pipelines with 44 jobs and 102 versions of both the generic package and the OCI image. The converter reads the marker's global ID, project and IID from the new manifest and checks its import receipt.

Point `E8_CHECKPOINT` at the private checkpoint and `E8_MANIFEST` at the matching run's `ce/manifest.json`. Set `E7_LABEL` to that run's label. Keep these files outside Git. Restore only the trusted dump on a fresh PostgreSQL cluster with no network listener. Use a short absolute socket path.

```bash
umask 077
reader=$(mktemp -d /tmp/e8-reader.XXXXXXXX)
(cd "$E8_CHECKPOINT/direct" && sha256sum --quiet -c SHA256SUMS)
initdb --locale=C.UTF-8 -D "$reader/db" -U bench
pg_ctl -D "$reader/db" -l "$reader/log" -o "-h '' -k $reader -p 18555" -w start
psql -Xq -h "$reader" -p 18555 -U bench -d postgres -v ON_ERROR_STOP=1 \
    -f "$E8_CHECKPOINT/direct/ce.sql" > "$reader/restore.log"
psql -Xq -h "$reader" -p 18555 -U bench -d postgres -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE observer LOGIN;
GRANT pg_read_all_data TO observer;
ALTER ROLE observer SET default_transaction_read_only=on;
SQL
export E8_SOURCE="postgresql://observer@localhost/postgres?host=$reader&port=18555"
```

## Restore and check

Set `FORGE_BIN`, `FORGE_STOCK_ASSETS_DIR`, `E8_CI_EXE` and `E7_REGISTRY_BIN` to absolute paths. The registry must be the pinned GitLab Registry v4.43.0-gitlab binary. Set `E8_OUTPUT` to a new short absolute path under a private directory outside the checkout. The converter needs loopback ports 18452 for PostgreSQL, 18558 for HTTP, 18451 for SSH and 18568 for the registry.

Keep earlier import directories intact. Running `verify` replaces `proof.json`
even on failure. The verifier requires a checksum for `initial-db` in
`SHA256SUMS` and a PostgreSQL start time later than the one recorded at
import in integer microseconds since the Unix epoch. For older imports
with a formatted timestamp or no checksum, repeat the import from the
unchanged checkpoint in a new `E8_OUTPUT` directory. If the paired driver
revision changes, start a new exchange from round A.

```bash
bash tools/e8/forward.sh import
pg_ctl -D "$reader/db" -m fast -w stop
unset E8_SOURCE E7_CE_CREDS E8_MANIFEST E8_CHECKPOINT E8_TRACE_SUPPLEMENT
bash tools/e8/forward.sh start
bash tools/e8/forward.sh verify
jq -e '.complete and .single_checkpoint and all(.checks[]; .)' "$E8_OUTPUT/proof.json"
bash tools/e8/forward.sh stop
```

Only `import` reads the CE dump and stores. It checks both inventories, the CE schema revision, the run marker and the owner namespace. A failed stage has no `prepared` marker. Discard that stage and retry from the unchanged snapshot in a new directory. No production service points at staging. After import the verifier needs only the target and its local evidence. It compares all Git branch and tag tips and validates their object graphs, issue transitions, the deleted IID, role matrix, three SSH key owners, four branch policies and attachment hashes. The receiver accepts only the lab loopback URL. The converter decodes the hook and external wiki settings with the original CE key, then records the acknowledged event directly in history without sending it. The registry uses its own issuer.

The private proof includes both schema revisions, the CE SQL and Forge binary digests, identity mappings, the observed origin, service restart checks, registry inventory, CI and queue counts. `reconciled` records successful reads of the restored fixture. A supplemented checkpoint returns `complete=false` even if those reads pass. A missing grant, object, association or failed API check exits nonzero. Require a complete proof in both directions and the separate replay gate before accepting an exchange.

For a diagnostic replay keep PostgreSQL and the registry running. Use `replay-stop` to stop only Forge and `replay-start` to connect it to the paired runner's monitored PostgreSQL and registry paths. These modes expect the HTTPS endpoint on 18447, public SSH on 18449 and proxies on 18456 and 18457. Switch the registry token realm to the monitored public URL before issuing client challenges.

### Issue provenance

The three issues in round A originate in CE. After restart, `verify` checks
that SQL `imported_from=0` maps to REST `imported_from=none` and `imported=false`
in both projects. The work item badge uses the same source.

`import-issues` accepts CE 19.6.2 `Import::HasImportSource` numbers and names
(for example, `4` or `github`). It rejects unknown sources and contradictory
`imported` flags. A project export without either field keeps the historical
import badge and reports `gitlab_project`. Replaying an enriched export can
fill in an unknown source once. Subsequent replays may omit the source but
cannot change it. Forge includes the source name in its portable export.

### Merge request versions before replay

Use one open merge request with both branches in the same project. Keep the Git objects for each version in the checkpoint, including earlier target commits. [The export query](forward-reviews.sql) reads the regular version IDs (`inline_diff_ids`) and their contents (`inline_diffs`) in ascending ID order from one SQL snapshot. It skips temporary merge heads (`diff_type=2`) and system notes.

Run `import-merge-requests --inline-diffs` through the import step above. Forge requires a complete sequence of `collected` versions stored in PostgreSQL. It checks each version against Git using that version’s target and source commits. Only the latest version must match both branch tips. A missing version, a changed patch or an unexpected commit order stops the import.

Run `verify` after restart and before any new writes. Require `checks.review_versions=true` in `proof.json`. The [HTTP checks](verify-review-versions.sh) compare the Developer’s list, newest first, with the exported IDs, timestamps, base, start and head SHAs, sizes, states and patch IDs. They fetch each version by ID and compare all file patches and ordered commit IDs. An outsider must receive HTTP 404 for each list page and each version.

### CI history and pending work

CE 19.6.2 periodically checks for stuck builds. Its three cleanup workers
take no arguments and act on scheduled, running or canceling jobs across
the instance. Before classifying one as maintenance, the reader requires
exactly 44 successful builds in the entire CE database, all in this CI
project. The export must contain 22 successful pipelines with two successful
jobs each, no retries and only the `on_success` policy. A cleanup job must
use the default queue and have empty arguments. Preserve the scheduled
record with its original identifier and due time. Unknown workers, unexpected
arguments and any unfinished job still stop conversion.

Opening the new pipeline form can leave two kinds of expiring read cache
in the schedule. The [queue check](ci-preview.jq) compares the project,
actor, ref and SHA with either the CI history or the Developer's grant and
the Git repository's frozen main branch. CE emits both `main` and
`refs/heads/main` for the Git form. The converter keeps each original entry
and its due time. It never dispatches these requests. Run
`bash tools/e8/test-ci-preview.sh` to check both forms and reject mismatched
commits, users, queues, workers, arguments and refs.

Build `cargo build --locked --example e8_ci` and set `E8_CI_EXE` to the absolute path of `target/debug/examples/e8_ci`. Put `redis-server` and `redis-cli` compatible with the CE dump on `PATH` (tested with Redis 7.2.16). Keep the temporary directory and target private. The queue reader opens a disposable RDB copy on a mode 0700 Unix socket with TCP disabled. Never attach Sidekiq. The preserved queue payloads and schedule contain private data.

For a new paired run leave `E8_TRACE_SUPPLEMENT` unset. Before the fence, the driver reads every finished trace through the owner API and pins its digest. The tar includes `gitlab-ci/builds` for logs waiting for archival. The extraction helper checks all 22 deterministic `assembled.bin` payloads against the pipeline IDs and commit SHAs, all 22 consumer log assertions and the final A manifest. It also checks the Workhorse 0.0.2 indexes against ZIP member names, sizes and CRCs. The native importer skips those 22 derived indexes because Forge reads the ZIP directly. Retain the checked indexes under `ci/metadata` with the original artifact IDs and checksums for recovery.

## Check the failure paths

With the reader running, choose another unused private directory and run `E8_OUTPUT="$control" bash tools/e8/forward.sh controls`. The control never reuses a prepared directory. It uses ports 18537–18540. It withholds the referenced LFS object and checks that verification fails, restores the object, then rolls back a missing Developer grant after detecting the discrepancy. In the December 14 run, a create after the deleted IID 3 returned IID 4. After the second restart this issue remained readable, the original outsider still got 404, the project with LFS disabled refused the LFS batch with 404, and the original hook history contained one delivery.

This fixture has no inherited group grants. The converter rejects project group links and compares the effective authorization rows, including absence after revocation. Importing an arbitrary group hierarchy, replaying held mail and validating a complete single checkpoint remain outside this result.

### Inherited access control

Run the [membership import test](../../tests/import_members.py) separately against the CE fixture tree at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. It requires python-gitlab and the local PostgreSQL tools.

```bash
python3 tests/import_members.py --fixtures "$CE_SOURCE/spec/fixtures/lib/gitlab/import_export"
```

Check that revoking an ancestor role denies Git access after reimport and after restore.
The four-project SQL converter still rejects shared projects.
