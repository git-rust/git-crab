# R02 offline publication retention

Use this check for a single [sanitized HTTP report](publication.md), optionally
with serial performance evidence. Historical comparisons are outside this
profile. The check reconstructs the complete directory from the private
[ledger](ledger.md), [scope](inventory.md) and any pinned trials. Only the
publisher's expected report members can appear. Keep the separate manifest
and trusted receipts outside the report. The tool does not upload, delete,
extend retention, edit workflows or confer release authority.

## Inputs from the controlling job

1. Allocate a **unique run ID** for each attempt, including a retry of the same GitCrab revision. Pin the SHA-256 of the canonical run JSON bytes before collection. Use `ledger.digest(ledger.encode(run))`, including the final newline. The pinned digest binds the attempt, environment, client and fixture inputs described by the ledger. Reusing an identical run definition prevents distinguishing attempts.
2. Keep the ledger receipt and the HTTP scoring lock independently of the files submitted for verification. The planned run digest must match the entry for `run.json` in the verified receipt.
3. Record the original issue and expiry instants as positive integer UTC Unix seconds under the artifact store's retention policy. The allowed interval is `issued_at <= now < expires_at`. Verification checks the host wall clock before and after reconstruction. Use a trusted clock. File modification times, report text and uploaded manifests cannot supply the trusted policy. Retain the original pins and timestamps across retries.

## Issue and replay

From the repository root, use a fresh manifest file outside both the ledger and report directories.

```bash
check_http_artifact() {
  python3 -B tests/compat/benchmark/retention.py "$@" \
    --ledger "$LEDGER" --scope "$SCOPE" --rules "$RULES" --report "$REPORT" \
    --run-sha256 "$PLANNED_RUN_SHA256" --receipt "$LEDGER_RECEIPT" --lock "$SCORING_LOCK" \
    --issued-at "$ISSUED_AT" --expires-at "$EXPIRES_AT" --manifest "$MANIFEST"
}
check_http_artifact issue
```

Record the returned `manifest_sha256` in the controlling job before distributing the report. To verify, reuse the job's original inputs and that independently retained digest.

```bash
check_http_artifact verify --manifest-sha256 "$TRUSTED_MANIFEST_SHA256"
```

For HTTP-only `retention.py`, exit 0 confirms a current, reproducible artifact.
A current report can describe blocked or failed comparisons. The tool always
reports `release=false`. Missing evidence, an expired interval, mixed receipts
or unrecognized public files give exit 2. A stale report and its own authentic
manifest still fail against a different current attempt, even if both use
the same source revision. Digest checks rely on trusted external custody
of the expected values.

## Retain serial performance alongside HTTP

When the plan requires [paired serial trials](publication.md#attach-serial-performance-evidence),
use the original A, B and C plan lock from before collection and the trial
receipt recorded independently at completion. Run the measurements on the
dedicated worker. The offline checks only replay recorded samples.

```bash
serial=(--serial "$SERIES" --serial-lock "$PRECOMMIT" --serial-receipt "$TRIAL_RECEIPT")
check_http_artifact issue "${serial[@]}"
check_http_artifact verify "${serial[@]}" --manifest-sha256 "$TRUSTED_MANIFEST_SHA256"
```

For `shard_retention.py`, append `common+=("${serial[@]}")` after defining
`common` below. Supply all three options on every issue, verify and
verify-store command. Keep the series private. The public directory and
ZIP gain one member, `performance.csv`. The Markdown and JSON summaries
also include the recomputed budget and any blocked legs.

The version 2 retention manifest binds both serial digests and keeps the
HTTP and serial decisions separate. Its digest is covered by the shard
index regardless of collector mode. The index version still describes
the collector. Omitting all three options retains the seven-file HTTP-only
format with a version 1 manifest. It cannot verify an eight-file report.

For the combined profile, require `scope=http-with-serial`, `current=true`,
`compatible=true` and `serial_budget_met=true` for exit 0. A blocked leg,
budget miss or HTTP difference remains visible with exit 1, including
after a successful store check. A missing shard still has its own
diagnostic. Exit 2 rejects incomplete pins, changed measurements, a
different host or a series from a previous attempt. Retain the original
manifest or index digest outside the bundle. Recomputing all trusted
inputs from a replacement would lose the original attempt binding.
Both `capacity_verified` and `release` remain false.

## Retain a complete HTTP shard delivery

Use `shard_retention.py` when private inputs arrive as [scheduled shards](shards.md).
It covers one full HTTP contract profile with behavioral scoring rules.
Keep the run, scope, profile, bindings, rules and incoming directory private.
Choose a fresh output name outside the checkout and incoming tree, under
an existing private directory. Only the controlling job should have write access.

Before dispatch, retain `shards.digest(plan)` as `SCHEDULE_SHA256` for the
full schedule and `scoring.digest([run, rules])` as `SCORING_LOCK`. Each
binding's attempt count must match the frozen rule. The schedule binds
the run ID, source and binary, client and fixture inputs, environment,
dependencies and parallelism. Allocate a new run ID for a new release or
retry. Keep these digests independently of the files submitted for verification.

Save exactly one envelope per job. For example, an HTTP worker with both
sides and all attempts can write the following under a private umask.
Use `tests/compat/benchmark` on the Python import path.

```python
import ingest
import ledger
import publication
import shards

batch = ingest.shard(run, "contract", observations)
envelope = shards.envelope(plan, case_id, batch)
with (incoming / (publication.alias(case_id) + ".json")).open("xb") as stream:
    stream.write(ledger.encode(envelope))
```

For a [watched collection](shards.md), set `INCOMING="$NEW_PRIVATE_DIR/incoming"`
and put `RETAINED` outside the collector directory. Keep the original
`status_sha256` and `receipt` from the collector as separate trusted inputs.
Add both flags to the `common` array below before running **any** mode.

```bash
  --collector-status-sha256 "$STATUS_SHA256" --collector-ledger-sha256 "$RECEIPT"
```

The version 2 index binds the status and the original ledger receipt.
Issuance, replay and store verification check the tickets, exact delivery
bytes, status and sealed observations before and after reconstruction.
Require `collector_verified=true` for this path. Without either flag, a
standalone delivery uses the version 1 index and makes no collection claim.
A single flag is invalid. A version 2 index cannot be verified as version 1.

For an [owned offline rehearsal](shards.md#verify-the-original-worker-outputs),
keep the entire worker tree in place. Set
`INCOMING="$NEW_PRIVATE_DIR/collection/incoming"` and choose `RETAINED`
outside `NEW_PRIVATE_DIR`. Save `owner_receipt`, `status_sha256` and
`ledger_sha256` from the original successful controller invocation.
Use them together in every mode. Add these entries to `common` below.

```bash
  --collector-status-sha256 "$STATUS_SHA256" --collector-ledger-sha256 "$LEDGER_SHA256"
  --owner-receipt "$OWNER_SHA256"
```

For an F03 supervisor-bound exercise, also supply
`--lease-sha256 "$LEASE_SHA256"` from the original independent allocation.
The private version 3 index binds the owner and lease pins to the
collection. Each mode reopens the original handoffs and verifies both
worker links before and after reconstruction. A missing worker original,
a copied file with identical bytes or a stale ownership receipt exits 2.
Copying `offline_rehearsal` observations into a standalone delivery
cannot remove this requirement. Keep older rehearsals lacking handoff
digests with their original verifier for historical analysis.

A complete offline replay reports `owner_verified=true`,
`collector_verified=true`, `compatible=false`, `paired=false` and
`behavioral_passes=0`. Expect exit 1 even for an intact archive because
every observation is blocked. Keep all ownership records private.

Keep standalone envelopes in their own directory. The parent must contain
no `status.json` or `wave-*.json` collector markers. A stopped collector
can have every file present after a timeout. It must remain a failed
attempt. The standalone path checks for these markers before and after
reconstruction and compares the complete delivery set and bytes again.
It cannot establish provenance for files copied out of a collector.
Require both original pins for every watched attempt.

Seal the delivery after all jobs stop writing. Keep the original envelopes
for verification. Use the same trusted UTC policy window described above.

```bash
umask 077
tool=tests/compat/benchmark/shard_retention.py
common=(
  --run "$RUN" --scope "$SCOPE" --profile "$PROFILE" --bindings "$BINDINGS"
  --rules "$RULES" --parallel "$PARALLEL" --incoming "$INCOMING" --out "$RETAINED"
  --schedule-sha256 "$SCHEDULE_SHA256" --lock "$SCORING_LOCK"
  --issued-at "$ISSUED_AT" --expires-at "$EXPIRES_AT"
)
python3 -B "$tool" issue "${common[@]}"
```

Issuance stages a fresh private directory and checks the time window again
before committing it. Record the returned `index_sha256` independently as
`INDEX_SHA256`, including for a current comparison with differences.
Reuse the original inputs and destination during replay.

```bash
python3 -B "$tool" verify "${common[@]}" --index-sha256 "$INDEX_SHA256"
python3 -B scripts/compat.py run compat.benchmark.test_shard_retention --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_shard_owned_retention --timeout 120
```

* `index.json` binds each envelope's exact bytes, the full schedule, the
  F02 ledger receipt and the standard `retention.json` manifest. The
  private `ledger/` must contain exactly the expected events and primary
  observation files. Every supplied event and body must match a retained
  observation in canonical shard order.
* Only the files in `report/` are sanitized. The check regenerates them
  from the ledger, inventory, rules and any pinned trials. The separate `retention.json`
  can also be verified with the standard HTTP command above.
* Exit 0 requires a current publication, a positive HTTP decision and
  a successful serial budget when requested.
  Exit 1 with `current=true` retains a negative or blocked decision.
  Exit 1 with `current=false` and `missing` lists each absent case alias,
  wave, expected observation count and absent direct prerequisites. Map
  aliases privately with `publication.alias(case_id)`. Missing jobs
  produce no new bundle or compatibility result.
* Exit 2 rejects expired, stale, malformed, mixed, renamed or altered
  evidence. The command never overwrites an existing destination.
  Local checks cannot prove worker identity, remote availability,
  deletion at expiry or protected execution. In `issue` and `verify`,
  both `store_verified` and `release` stay false.

### Check a retained shard report after upload

Keep the original schedule, delivery directory, policy window and trusted
index. Use only the flat sanitized files under `report/` for the artifact.
Never publish the enclosing bundle. Obtain the workflow identity, archive,
store metadata and independent pins as described below.

The policy interval for a sharded run is fixed before issue. Supply the
store's actual creation and expiry times separately after upload. Use UTC
Unix seconds from the original store response. Do not calculate expiry by
adding a rounded day count to creation. The stored interval must fit wholly
within the policy interval. Both intervals must still be current when
verification finishes.

```bash
python3 -B "$tool" verify-store "${common[@]}" --index-sha256 "$INDEX_SHA256" \
  --repository-id "$REPOSITORY_ID" --workflow-run-id "$WORKFLOW_RUN_ID" \
  --artifact-id "$ARTIFACT_ID" --artifact-name "$ARTIFACT_NAME" \
  --metadata "$ARTIFACT_JSON" --archive "$ARTIFACT_ZIP" \
  --archive-sha256 "$TRUSTED_ARCHIVE_SHA256" \
  --store-issued-at "$CREATED_UTC" --store-expires-at "$EXPIRES_UTC"
```

The command reconstructs the local report and binds every shard before
checking the store snapshot against the same manifest. A missing delivery
leaves `store_verified=false`. A verified archive of a blocked or differing
run retains that decision and exits 1. `expires_at` reports the policy limit.
`store_expires_at` reports the actual artifact limit. Keep a fresh store
snapshot for each check. No mode contacts GitHub or grants release approval.

## Check a GitHub Actions artifact

Use `verify-store` for a report uploaded as a flat ZIP by a workflow in the
same repository, with the candidate revision as its head. Store only the
generated public files at the archive root. Keep the report manifest,
the private ledger and any raw performance samples outside it.

Record the repository ID, workflow run ID, head revision, artifact ID, name
and archive SHA-256 from the trusted publishing job. Keep a distinct artifact
ID and planned run digest on a retry. Pin the store's original `created_at`
and `expires_at` as UTC seconds for the issue step above. Make sure the window
satisfies the project's retention policy before issuing the manifest.

Obtain the single-artifact JSON from the GitHub Actions artifacts API in a
trusted job. Save the original ZIP from its download endpoint without
unpacking or recompressing it. Use a fresh metadata snapshot when checking
current retention. Supply the original pins independently of these two files.

```bash
check_http_artifact verify-store --manifest-sha256 "$TRUSTED_MANIFEST_SHA256" \
  --repository-id "$REPOSITORY_ID" --workflow-run-id "$WORKFLOW_RUN_ID" \
  --artifact-id "$ARTIFACT_ID" --artifact-name "$ARTIFACT_NAME" \
  --metadata "$ARTIFACT_JSON" --archive "$ARTIFACT_ZIP" \
  --archive-sha256 "$TRUSTED_ARCHIVE_SHA256"
```

The check binds both repository IDs, workflow, revision, archive receipt,
size, expiry status and UTC timestamps. It compares every ZIP member to the
reconstructed report without extracting files. It accepts stored and deflated
files, up to 1 MiB of overhead beyond the uncompressed report, and at most
64 KiB of metadata. A missing, extra, duplicate, indirect or changed member
fails verification. Only this mode returns `store_verified=true`. The result
describes the supplied snapshot. It cannot prove deletion, continued availability
or release readiness.

## Local controls

```sh
python3 -B scripts/compat.py run compat.benchmark.test_retention --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_shard_retention --timeout 90
```

These tests build local reports and ZIP files from synthetic observations.
Controls cover both time boundaries, expiry during reconstruction, clock
and policy changes, a missing primary observation, changed public files
and indirect manifest paths. The serial controls substitute an older
successful series for a blocked retry, change a trial host and remove
`performance.csv` from the ZIP. Each fails after recomputing the local
digest. These checks use simulated store metadata. Actual retention and
deletion still require separate CI verification.

## Check the Actions attempt for a sharded artifact

A rerun can reuse a workflow run ID and a candidate SHA. For the optional
attempt check, the controller must retain the intended workflow ID, run
attempt number and uploader job ID independently. Capture a **fresh** run
record from the Actions run endpoint (latest attempt) and the job record
from the Actions job endpoint. Keep them private. No credentials, logs or
job steps are needed. A controller can reduce the records locally.

```bash
umask 077
jq -s '{
  run: (.[0] | {id, workflow_id, run_attempt, head_sha, status, conclusion,
        repository: {id: .repository.id}, head_repository: {id: .head_repository.id},
        run_started_at, updated_at}),
  job: (.[1] | {id, run_id, run_attempt, head_sha, status, conclusion,
        started_at, completed_at})
}' "$RUN_JSON" "$JOB_JSON" > "$PRIVATE/uploader.json"
sha256sum "$PRIVATE/uploader.json"
```

Keep that receipt separately. Add all five arguments to the sharded
`verify-store` invocation above.

```bash
attempt=(--uploader "$PRIVATE/uploader.json" --uploader-sha256 "$UPLOADER_SHA256"
         --workflow-id "$WORKFLOW_ID" --run-attempt "$RUN_ATTEMPT" --job-id "$JOB_ID")
```

Require `uploader_verified=true` together with `store_verified=true` when
checking attempt identity. Both records must be successful and agree on
the pinned run, attempt and revision. The artifact creation time must fall
inside the uploader job interval, and that interval inside the completed
workflow. An older artifact, a superseded attempt or an incomplete job
cannot receive confirmation. A successful uploader still preserves a
negative benchmark decision.

This offline check cannot discover a later rerun from stale snapshots,
prove which step uploaded the bytes or authorize a release. Without the
extra pins, the original store check covers the archive and run ID only.

### Check the current Actions attempt and artifact

On a trusted controller with a read-only GitHub CLI session, add
`--refresh-actions` to the same `verify-store` command with all five
attempt arguments. Keep credentials off the candidate, CE and shard hosts.
The default remains offline. Never run this controller from untrusted
candidate code with a privileged token.

After checking the local publication, ZIP and receipts, the controller
reads the latest run, pinned job and artifact, then reads the latest run
again. These four GETs target only `github.com/git-rust/git-crab`. Each
has a 15 second timeout. A rerun, changed interval, missing artifact,
expired window, failed read or different digest prevents confirmation.
With the optional step receipt below, the live step must also match.
No logs or artifact contents are fetched. The verifier retains no API
responses and never retries a failed check.

Keep shard writers and cleanup stopped throughout verification. After the
last GET and before the final clock check, the verifier checks the delivery
set and hashes each remaining shard again. For watched deliveries it also
checks the wave tickets, status and ledger receipt against their pins.
With an owner receipt and a complete delivery, it repeats the full
read-only check of the rehearsal, including the original worker files.
This pass does not rebuild the ledger or ZIP. Each file is checked at the
time it is read. A missing shard yields exit 1 with `missing` while the
window is valid. Changed or extra deliveries and expiry yield exit 2.
Redelivering identical bytes never extends the window.

Require `actions_refreshed=true` and check `checked_at` (Unix seconds) in
addition to the offline evidence. The result describes metadata observed
during that check. GitHub does not provide an atomic snapshot, and a
later rerun or deletion needs a fresh check. This does not re-download
the ZIP, establish the upload step without its receipt, change a failed
benchmark decision or authorize a release.

### Bind the upload step to the sharded report

A successful job can contain a skipped upload. For a stronger offline
check, keep two independent records. Give the intended `actions/upload-artifact`
step a unique display name and a stable step ID such as `report`.
At upload time the trusted controller must capture both
`steps.report.outputs.artifact-id` and `steps.report.outputs.artifact-digest`
from that step, together with the original retained index digest. Use
the exact numeric job ID, run ID and attempt for this execution. Keep
the expected step number and display name from the trusted workflow.
Never derive the expected action outputs from the archive being checked.

Save the following private record and retain its SHA-256 separately.
The artifact ID is the original decimal **string** output. The digest
is the 64 lowercase hex characters with no prefix.

```bash
umask 077
jq -n --argjson workflow_run_id "$WORKFLOW_RUN_ID" --argjson run_attempt "$RUN_ATTEMPT" \
  --argjson job_id "$JOB_ID" --argjson step_number "$UPLOAD_STEP_NUMBER" \
  --arg step_name "$UPLOAD_STEP_NAME" --arg index_sha256 "$INDEX_SHA256" \
  --arg artifact_id "$OUTPUT_ARTIFACT_ID" --arg artifact_digest "$OUTPUT_ARTIFACT_DIGEST" \
  '{workflow_run_id:$workflow_run_id, run_attempt:$run_attempt, job_id:$job_id,
    step_number:$step_number, step_name:$step_name, index_sha256:$index_sha256,
    artifact_id:$artifact_id, artifact_digest:$artifact_digest}' > "$PRIVATE/upload.json"
sha256sum "$PRIVATE/upload.json"
```

For the second record, use a fresh attempt snapshot as above. Include
the steps from the job API response in the `job` object before hashing
`uploader.json`. In its jq projection, replace `started_at, completed_at`
with `started_at, completed_at, steps: [.steps[] | {number, name, status,
conclusion, started_at, completed_at}]`. Store step names privately.
Supply the five attempt arguments and both of these additional arguments
to the sharded `verify-store` command.

```bash
step=(--upload-receipt "$PRIVATE/upload.json" --upload-receipt-sha256 "$UPLOAD_RECEIPT_SHA256")
```

Require `upload_step_verified=true` and the expected `upload_receipt_sha256`.
The selected step must have succeeded and contain the artifact's creation
second within its interval. Step numbers may have gaps and timestamps can
coincide. A different archive, index, step, job or attempt fails the check.
The output excludes step names. Omitting both arguments leaves the previous
job check available without step confirmation. These records rely on the
controller's custody of the original action outputs. They cannot authenticate
the workflow implementation or prove that the store still hosts the file.
