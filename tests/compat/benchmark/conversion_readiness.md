# D05 retained preflight evidence

[Check both directions](conversion_readiness.py) before preparing an expensive
paired run. This offline verifier uses local Git, Bash, awk and Python. It reads
the selected source revisions and retained reports without invoking the candidate,
starting PostgreSQL or editing migration history.

## Inputs and run

Keep the [D02 receipt](reverse_inventory.md), both Git checkouts and the exact
JSON stdout from the [native preflight](conversion.md) with `--native` and the
[synthetic checkpoint tests](conversion_checkpoint.md). Use one candidate,
driver commit and PostgreSQL version across these runs. Keep independent
SHA-256 receipts for both reports at capture time. Exit 1 from either producer
can include a valid refusal. A later hash only identifies the retained bytes.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_conversion_readiness --timeout 90
python3 -B tests/compat/benchmark/conversion_readiness.py \
  --candidate "$CANDIDATE_SHA" --binary-sha256 "$APPROVED_BINARY_SHA256" \
  --ce-source "$CE_CHECKOUT" --d02 "$D02_DIRECTORY" --receipt "$APPROVED_RECEIPT" \
  --preflight "$NATIVE_JSON" --preflight-sha256 "$NATIVE_SHA256" \
  --controls "$CONTROLS_JSON" --controls-sha256 "$CONTROLS_SHA256"
```

The check binds both reports to D02's verified Git inputs, SQLx history,
database version and driver files. It rebuilds the expected control rows from
the source sequence, including absent versions. At migration 320 a changed
checksum at 310 leaves 291 rows and a complete prefix. Omitting 310 leaves
290 and breaks that prefix. Both must produce the E8 history refusal.
A changed wiki slug, populated pipeline name and saved migration run have
distinct expected outcomes. Forward marker and profile failures are independent.

## Interpreting the result

For candidate `7d4b47dea202ce6e01da597e11328bff97d13b9c`, three forward
and ten reverse controls agree. Forward needs a populated checkpoint to check
the installed Rails marker and profile. Reverse is blocked at migration 321
even with zero rows in `project_daily_fetches`. All four native fixture counts
differ from round A. The fresh database cannot establish checkpoint identity.

Exit 1 reports a verified blocker. The current synthetic suite requires 321,
which exceeds E8's reviewed limit of 320. Exit 2 covers inconsistent or
unavailable evidence, including missing native observations. No result grants
permission to convert. The executable digest binds the retained runs only.
Keep trusted build and capture records for provenance. Direct B/C, migration
diagnostics, both conversions and replay remain unexecuted and earn no
behavioral passes.

Use the [stage report](conversion_stages.md) to review DB Swap and E8 observations separately.

## Rehearse a project attachment separately

Use the [native account and grant rehearsal](conversion_stages.md#check-the-round-a-account-and-ssh-key-import)
prerequisites. Keep the executable outside the fenced capture. Set a short,
private `TMPDIR` outside the checkout with room for the clone, executable
and disposable PostgreSQL 17 cluster. Run from the repository root.

```bash
umask 077
python3 -B tests/compat/benchmark/conversion_keys.py \
  --source "$SOURCE_SHA" --binary "$BINARY_SHA256" --driver "$DRIVER_SHA" \
  --attempt "$ATTEMPT_ID" --e8 "$ROUND_A_INPUT" "$ROUND_A_SHA256" \
  --checkpoint "$FENCED_CAPTURE" --executable "$FORGE_BIN" \
  --project-grants --project-upload
python3 -B scripts/compat.py run compat.benchmark.test_conversion_upload --timeout 120
```

This checks the one 17-byte owner attachment from
[round A](../../../tools/e8/project.sh) with HTTP observations 201 and 200.
The [forward query](../../../tools/e8/forward-project.sh) splits the upload
path into two fields. A trailing component, wrong model ID or wrong size
can leave that projection unchanged. Read the original
`public.project_uploads` COPY section in the pinned plain pg_dump.
This is the Project partition of `uploads` in GitLab CE 19.6.2
(`db/structure.sql`, lines 30697–30717 and 37780). Require the complete
local FileUploader path, project and uploader IDs, timestamp, size and
checksum. Read the matching regular file from the hashed project storage
in `ce.tar` without extracting the archive. Stage only those verified bytes
and the derived metadata in private scratch.

After the account and project imports, the probe runs
[`import-uploads`](../../../src/v4/uploads/import.rs) twice. SQL readback
checks the project and actor mappings, timestamp, receipt fingerprint,
header, chunk bytes and stable target ID. In that private database only,
flip one chunk byte while keeping the original header and digest. Require
the specific stored-content refusal and verify the altered byte remains.
Restore the byte, remove the upload, then replay. The import receipt must
survive with a null target and no upload or chunk may reappear.

Exit 0 adds aggregate `project_upload` results. Exit 2 rejects a different
fixture, missing evidence or failed rehearsal. A pass exercises one native
importer on a generated project. It earns zero behavioral passes and leaves
`conversion_verified` and `release` false. Original Git histories, live
download permissions, both full conversion legs and paired replay still
require separate evidence.
