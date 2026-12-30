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

### Read the imported file through GitCrab after restart

Append `--upload-api` to the attachment command above. Keep
`--project-grants --project-upload`. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_conversion_upload_api --timeout 90`.

The opt-in path uses the same SQL checks and damaged-chunk control. It
follows the [E8 account step](../../../tools/e8/forward.sh) to issue fresh
local tokens for the four synthetic mapped accounts in this disposable
database. No password, source credential or external endpoint is needed.
Each start rechecks all four local user IDs against the import mappings.

The three loopback starts each check the listing, both numeric IDs and
the named download path for five readers. The owner sees the source
upload ID, mapped local uploader and original timestamp. Both numeric
aliases return the original bytes. Developer and Reporter can download
by name only. The unassociated user and anonymous reader see 404s.

On the second start four non-owner deletions must fail. The owner then
deletes by source ID through REST instead of the SQL removal in the
default probe. After the same reimport the final start requires an empty
owner listing and the absence of all previously readable downloads.
Check the null target receipt and empty chunk table again after shutdown.
Only aggregate counts appear in the report. The generated repository
and single attachment exercise one native path and give no CE credit.

## Rehearse the registry project's Git LFS import

Use a fresh, trusted round A checkpoint with both namespace ID receipts,
plain PostgreSQL dumps and the [pinned account import prerequisites](conversion_stages.md#check-the-round-a-account-and-ssh-key-import).
Use a short private `TMPDIR` outside the checkout. Keep the candidate binary
outside the capture. This mode imports the captured registry Git history.
Run the generated four-project rehearsal with `--project-grants` separately.

```bash
umask 077
python3 -B tests/compat/benchmark/conversion_keys.py \
  --source "$SOURCE_SHA" --binary "$BINARY_SHA256" --driver "$DRIVER_SHA" \
  --attempt "$ATTEMPT_ID" --e8 "$ROUND_A_INPUT" "$ROUND_A_SHA256" \
  --checkpoint "$FENCED_CAPTURE" --executable "$FORGE_BIN" --project-lfs
python3 -B scripts/compat.py run compat.benchmark.test_conversion_lfs --timeout 120
```

The basic copy check verifies the 65,536 bytes in each archive. Those bytes
alone cannot distinguish two GitCrab repository UUIDs. This probe uses only
a verified clone and reads both dumps as COPY text. It checks each registry
project and its owner against the API, locates CE's hashed repository and
GitCrab's UUID and matches the CE object and project link to the
[manifest](../../../scripts/export-lfs-manifest.sql). Both histories must
resolve the [round A commit](../../../tools/e8/lfs.sh) on `main`, with its
exact attributes and pointer to the same payload. Moving an unchanged
object to a foreign UUID, changing just the project's link or supplying
valid replacement commits for a different payload must fail before import,
even after refreshing the outer hashes.

Only the single initial SHA-1 commit with four loose objects or one
version 2 pack of four small, non-delta objects is supported. The probe
checks lengths before asking Git to regenerate the pack index and run
`fsck` in new bare repositories. It reads a loose or packed main ref,
ignores captured hooks and configuration and refuses unsupported refs
and alternate stores. It never restores SQL or unpacks an entire tar.
Selected COPY rows must fit in 64 KiB.

After the account check, import the CE history under the original project
ID using a dry-run snapshot digest. Reapply the memberships and compare
receipts and all three effective grants against SQL. In this disposable
target only, check for missing bytes, an unrelated manifest and a
single-byte source change. Run [import-lfs](../../../src/lfs/import.rs)
twice using the GitLab layout. Require one reachable pointer, stable
target file identity, complete byte equality and a matching
[check-lfs](../../../src/lfs/audit.rs) result. Flip one stored byte,
require both native commands to refuse it, then restore and check again.

Exit 0 adds aggregate `project_lfs` evidence. Exit 2 rejects inconsistent
inputs, unsupported layouts or a failed rehearsal. This checks both source
histories and the local forward importer. Behavioral credit remains zero.

### Read the imported LFS object before and after restart

Append `--lfs-api` to the `--project-lfs` command above with Git LFS
installed. This uses the same verified private clone and the same local
PG17 target. A repository can pass the file audit with its memberships
intact while repository access is disabled. The extra check starts
GitCrab twice and requires fresh downloads in both processes.

The probe issues new local tokens once for the four mapped accounts.
On each start, match each reader to its imported ID and username. Owner,
Developer and Reporter each read the private project and its download
action, clone `main` without checkout, verify the commit and pointer,
then fetch `payload.bin` into a new empty LFS store. Require exactly the
original 65,536 bytes in each store. The outsider must receive HTTP 404
and the anonymous client HTTP 401 on both the batch and direct object
endpoints. After shutdown, recheck the grants, repository and stored object.

A successful `project_lfs.api` entry reports two starts, six cold fetches
and eight denied reads across five roles. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_conversion_lfs_api --timeout 90`.
The local reads cover the forward target. Live CE, reverse import and
converted round B still require separate evidence.
