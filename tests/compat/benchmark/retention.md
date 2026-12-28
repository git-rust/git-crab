# R02 offline publication retention

Use this check for a single [sanitized HTTP report](publication.md) without serial or historical supplements. It verifies the complete directory against a fresh reconstruction from the private [ledger](ledger.md) and [scope](inventory.md). Only the publisher's expected report members can appear. Keep the separate manifest and trusted receipts outside the report. The tool does not upload, delete, extend retention, edit workflows or confer release authority.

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

Exit 0 confirms a current, reproducible artifact. A current report can describe blocked or failed comparisons. The tool always reports `release=false`. Missing evidence, an expired interval, mixed receipts or unrecognized public files give exit 2. A stale report and its own authentic manifest still fail against a different current attempt, even if both use the same source revision. Digest checks rely on trusted external custody of the expected values.

## Check a GitHub Actions artifact

Use `verify-store` for a report uploaded as a flat ZIP by a workflow in the
same repository, with the candidate revision as its head. Store only the
seven generated public files at the archive root. Keep the report manifest
and the private ledger outside it.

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
```

These synthetic tests exercise a successful round trip, a prior matching report substituted for a current difference, both time boundaries, expiry during reconstruction, clock and policy changes, a missing primary observation, missing and extra public files, altered content and indirect manifest paths. The artifact store's actual retention and deletion behavior still require separate CI verification.
