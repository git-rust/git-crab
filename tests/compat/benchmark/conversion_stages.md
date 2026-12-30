# Read direct and converted evidence side by side

Use this offline diagnostic after [conversion preflight](conversion_readiness.md).
It does not invoke a converter, modify a checkpoint, or grant permission to start
either replay. Use the original private results from the [direct DB Swap](swap_report.md)
and an E8 raw input from the same GitCrab release build. Retain the SHA-256
of each file independently at capture. Each driver must retain its own CE
image pin, checkpoint and fixture. A common revision does not imply a common run.

```bash
python3 -B tests/compat/benchmark/conversion_stages.py \
  --source "$SOURCE_SHA" --binary "$BINARY_SHA256" \
  --swap "$SWAP_RESULTS" "$SWAP_RECEIPT" \
  --e8 "$E8_INPUT" "$E8_RECEIPT" --out "$NEW_PRIVATE_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_conversion_stages --timeout 90
```

For E8 use the original `results/input.json` after round A or the
`results/final.json` from the [resumed workflow](../../../tools/e8/resume.sh).
Use the latter only if the run reached that stage. An A-only capture has no
converted B and the initial subset is insufficient. Supply the executable
digest and clean source commit independently of both reports.

| Record | Source and meaning |
| --- | --- |
| `direct_b` | GitCrab startup and diagnostics on CE data from DB Swap |
| `direct_c` | Rails readiness, mandatory probes and replay gates from DB Swap |
| `migration_only` | The two independent E8 restore diagnostics on SQL copies |
| `converted_forward` | CE to GitCrab converter flags, store checks, origin and inherited reads |
| `converted_reverse` | GitCrab to CE converter flags, store checks, origin and inherited reads |
| `converted_round_b` | Whether the resumed E8 state retained both transferred origins |

The two direct rows retain their own selector totals and first failed checks.
A native startup refusal and a successful native startup both leave conversion
observations unchanged. A successful E8 migration diagnostic cannot establish
a Rails boot. E8 rejects conflicting direct and converted success claims on
the same copy. Within each conversion, missing checks are named by the fixed
store and read lists from [the E8 evaluator](../../../examples/e8.rs).
Both SQL digests, the driver, executable and fenced attempt must agree with
their respective originals. Only private receipts and hashed or fixed fields
belong in this diagnostic.

Exit 0 means both inherited origins were observed in a completed converted
round with the required records. Exit 1 means missing, incomplete or blocked
conversion or replay evidence. Exit 2 rejects a changed receipt, mixed inputs
or invalid output destination. Use the full E8 evaluator and independent
object reconciliation for any stronger claim. This projection does not
verify private identity maps, authenticate the recorder, or prove that
every replayed operation succeeded. It awards no compatibility votes.

The existing [paired launcher](../../../tools/e8/paired.sh) still requires
specific historical migration refusals. This reader is independent of that
launch precondition. Do not edit captured failures or startup records to
make the launcher proceed.

## Check a private round A clone before conversion

Retain the attempt ID and driver commit independently at capture, alongside
the original digest of round A. With the writer fence held, use a disposable
private copy on local Linux storage. Keep it outside the checkout. Run this
read-only check before passing any inputs to a converter.

```bash
python3 -B tests/compat/benchmark/conversion_copies.py \
  --source "$SOURCE_SHA" --binary "$BINARY_SHA256" --driver "$DRIVER_SHA" \
  --attempt "$ATTEMPT_ID" --e8 "$ROUND_A_INPUT" "$ROUND_A_SHA256" \
  --checkpoint "$CHECKPOINT_COPY"
python3 -B scripts/compat.py run compat.benchmark.test_conversion_copies --timeout 90
```

Exit 0 requires the two distinct SQL dumps and both local checksum lists
to agree with the original E8 input. The verifier streams the three storage
archives and checks the two fence files and CE exports, including protected
branches for the four projects in the repository index. An optional artifact
lock export must agree with the original inventory. Either native migration
outcome is allowed. A changed byte, swapped SQL dumps, a missing export, a
resumed input or a different attempt returns 2. Rebuilding a local checksum
list cannot replace the original receipt.

Check the four repository paths against the decimal project IDs and the
hashed layout in CE 19.6.2 `app/models/storage/hashed.rb:22-39`. For each
`ce/branches-ID`, validate the exact JSON lines from
`scripts/export-project-protected-branches.sql`. Require the four branch
protections counted in `tools/e8/forward-core.sh:36-37`. The fixed round A
profile has three protected main branches, one of them accompanied by
`feature-02`, and one empty export. Push and merge each require a single
Maintainer level, with no exceptions, force push, code owner approvals or
custom unprotect rules. Reject duplicate rule IDs and incorrectly scoped
level records even if the file checksums were regenerated. The ID sets for
push and merge are separate because the source uses separate tables.

Reconcile the four active human accounts from the checkpoint export with
the direct project members and effective grants from
`tools/e8/exchange.sh` (`e8_access_snapshot`). Use the same username suffixes
as `tools/e8/reverse/identities.sh`. The checkpoint export omits verified
email values. CE 19.6.2 creates a direct Owner membership on each personal
project in `app/services/projects/create_service.rb:190-197`. The Git and
registry fixtures in `tools/e7` also grant Developer and Reporter on both
projects. Check the four project IDs in `rounds.A.state.ce.projects`
against the repository index. Git owns the protected `feature-02`,
CI and registry have a protected main branch each and UI has no branch rule.
The outsider retains no grant after revocation. Require eight permanent,
active direct grants and the same eight grants in the effective export,
ordered by numeric project ID and username in the C locale. Report counts
only. Empty exports, unknown or duplicate principals, pending requests and
stale authorizations block publication of the clone.

Check the two JSON lines in `ce/issues` against the CE round A UI read,
work item IID, origin marker and deleted IID. Both issues must belong to
the fixture owner in the UI project and share a namespace. Only the work
item can have events. Require 44 alternating closes and reopens by the
owner, with increasing source IDs and times before marker creation.
Gaps between IDs are valid. Reject conflicting commit, merge request or
automatic closure records. Recomputing both checksums after substituting
one event's author must still block the clone.

The [E8 export](../../../tools/e8/exchange.sh) applies `AT TIME ZONE 'UTC'`
to issue creation and update times. Event creation times already have a
time zone in CE 19.6.2 `db/structure.sql:31400-31413`. Require offsets
and compare instants at PostgreSQL precision. The full rows can exceed
the 16 KiB index limit, so `ce/issues` has a 64 KiB limit.

Run `python3 -B scripts/compat.py run compat.benchmark.test_conversion_issues --timeout 90`
for offline controls. The copy report includes only the counts
`ui_issues` and `issue_state_events` for this check. These checks cover
the source export. They cannot establish that it came from the SQL dump
or that the converter restored permissions and history. Recheck the
target independently.

For the fixed round A fixture, verify both clients' LFS receipts using
the same seed and payload length as the capacity check. Require the
`ce/lfs` export to contain the one expected OID and size. Check the actual
65,536 bytes in each uncompressed storage tar, at the CE uploader path
and under exactly one GitCrab repository's `forge-lfs` directory. Missing,
duplicate, indirect, truncated and corrupt objects block the copy even if
the outer digests have been updated. The two successful byte checks are
reported as `lfs_origins_verified` and `lfs_bytes_per_origin`.

This check is specific to the one-object fixture. It leaves the Git pointer
and database-to-repository UUID mapping for the converter's project checks.
It does not authorize extraction of other archive members. A historical
input without both round A LFS receipts needs a fresh capture.

The check never unpacks a tar, loads a dump, starts a converter or changes the
paired launcher. It checks bytes at read time only. Keep the source fenced
and the checked copy isolated from other writers. A match cannot establish
that the capture was trustworthy, that the copy is an independent installation,
or that any converted object survived replay.

### Cross-check CI history before copying

Use the same round A command. Before publishing a clone, read
`ce/pipelines`, `ce/traces.sha256` and the selected files in `ce.tar`.
The [CI export](../../../scripts/export-project-ci-history.sql) and
[API trace inventory](../../../tools/e8/exchange.sh) must identify the
same 44 jobs. Check the CI project, owner, commit, first and last pipeline
IDs and 22 successful producer and consumer pairs. Global IDs can have
gaps. An API-only capture uses `main`. For a capture with the
`standalone_push` receipt, the second warmup must be the single
`e8-proof-a` push with IID 2.

Read archived traces at the hashed project, date, job and artifact paths.
For a job awaiting archival, read the live log by month, project and job.
Check each trace against its API digest. Recompute the expected
`assembled.bin` from the [E7 fixture](../../../tools/e7/ci.sh), pipeline
ID and commit. Require that digest in the consumer log, in the producer's
ZIP member and for the last pipeline in the manifest. Compare each ZIP
with its Workhorse 0.0.2 index using size, compressed size and CRC, as in
[the E8 stager](../../../examples/e8_ci.rs). The pinned CE encoder uses
big-endian lengths in `workhorse/internal/zipartifacts/metadata.go:113-128`.
The verifier reads members without unpacking the tar to disk. It streams
logs, limits the pipeline export to 512 KiB, each producer file to 1 MiB
and the decoded index to 4 KiB.

Run `python3 -B scripts/compat.py run compat.benchmark.test_conversion_ci --timeout 90`.
A valid clone reports `ci_pipelines=22`, `ci_jobs=44` and the count of live
logs in `ci_live_traces`. Replacing a trace, index or ZIP with one from
another pipeline must fail even after recomputing the export and archive
checksums. These checks cover files in the frozen capture. They do not
prove that the SQL dump contains the same rows, that a Runner executed
the jobs or that any CI history was restored.

### Cross-check both image registries before copying

The same command reads `ce-registry.tar` without extracting it. It checks
the Distribution v2 tree used by [the forward registry importer](../../../tools/e8/registry-conversion.sh)
against the CE project owner and the run's `-registry` project. The
[round A profile](../../../tools/e8/capacity-v1.json) publishes warmups
`0.0.1` and `0.0.2`, then `1.0.1` through `1.0.100`. Each tag must lead to
one image manifest through matching current, index and revision links.
Both repository blob links must identify the configuration and the
compressed layer with the exact descriptor type, size and digest.

Check the configuration against the uncompressed layer digest and the
single `payload.bin` against the [E7 version seed](../../../tools/e7/registry.sh).
The layer contains 65,536 payload bytes. The reader limits each versioned
file and each decompressed layer to 80 KiB and bounds the total stored
bytes by 80 KiB per tag. It rejects duplicate paths and indirect entries.
Runtime lock files outside the versioned tree are excluded.

Both clients' final round A receipts must identify the same manifest and
payload for `1.0.100` and record the expected denied requests. The check
reports counts only, `ce_oci_tags=102`, `ce_oci_blobs=306` and
`ce_oci_links=510`. The [reverse importer](../../../tools/e8/reverse-registry.sh)
reads the second Distribution store from `forge.tar`. Scan its registry
subtree separately from LFS, without extracting the issuer key. The E7
client builds the same bytes for both origins. Require the exact links
and blob bytes for every tag, including warmups, before reporting
`oci_origins_verified=2`. Archive entry order and runtime locks may differ.
A capture missing either graph cannot establish this check. Generic
packages, database ownership and permissions after import still need
their own verification. This check grants no live registry credit.

Run `python3 -B scripts/compat.py run compat.benchmark.test_conversion_registry --timeout 90`
for the synthetic controls. They replace full images, change links and
substitute a different repository while regenerating the outer receipts.
A plain file in place of the archive must prevent clone publication.

### Make a separate copy of the pinned inputs

For a new clone, point `--checkpoint` at the fenced round A capture and add
`--clone-into` with a **new** directory under a private parent you own
(mode 0700). Reserve space for another copy of both dumps, all three archives
and the covered exports. The destination must be outside the checkout and
the source tree, with no symlink components.

```bash
umask 077
pins=(--source "$SOURCE_SHA" --binary "$BINARY_SHA256" --driver "$DRIVER_SHA"
      --attempt "$ATTEMPT_ID" --e8 "$ROUND_A_INPUT" "$ROUND_A_SHA256")
tool=tests/compat/benchmark/conversion_copies.py
python3 -B "$tool" "${pins[@]}" --checkpoint "$FENCED_CAPTURE" --clone-into "$PRIVATE/clone"
python3 -B "$tool" "${pins[@]}" --checkpoint "$PRIVATE/clone/inputs"
python3 -B scripts/compat.py run compat.benchmark.test_conversion_clone --timeout 90
```

Require both commands to succeed and `clone_verified` to be true in the
first response. The copy uses fresh regular files and includes both
checksum lists. It omits unrelated files, logs and working directories.
The tool checks the staged bytes and the original again before publishing
`inputs` with mode 0400 on its files. A retry needs a fresh destination.
Keep the directory private even after a failed or interrupted command.
Only a verified `inputs` directory can serve as the copy of the pinned
data. The original manifest, lab isolation, independent credentials,
schema eligibility and converter checks are still required separately.

### Check generic packages on the copy

Before the forward importer, use the same pins on the isolated copy.
This separate command repeats the copy check. It streams the plain
[direct dump](../../../tools/e8/direct.sh) and the storage archive without
executing SQL, extracting files or starting services.

```bash
python3 -B tests/compat/benchmark/conversion_packages.py \
  "${pins[@]}" --checkpoint "$PRIVATE/clone/inputs"
python3 -B scripts/compat.py run compat.benchmark.test_conversion_packages --timeout 90
```

Read the two PostgreSQL COPY sections for `public.packages_packages` and
`public.packages_package_files` in `direct/ce.sql`. CE 19.6.2 defines these
tables in `db/structure.sql:27490-27502,28241-28266`. Select the registry
project and join by package ID. The [E7 client](../../../tools/e7/registry.sh)
publishes with the Developer's personal token. CE assigns that user in
`app/services/packages/create_package_service.rb:10-20,61-63`.
Require one default generic `demo` package and one local `payload.bin` per
version. IDs may have gaps and either table can appear first.

Match the full project hash, package ID and file ID in the CE archive
path used by [the forward importer](../../../tools/e8/forward-registry.sh).
Recompute each 65,536-byte payload from its E7 version seed. Check the
dump's SHA-256, optional SHA-1 and the archived bytes. The native
[package importer](../../../src/v4/packages/import.rs) rejects non-null
MD5 metadata. Check both clients' final file receipts and the Reporter
and outsider denials. Changing a warmup file and its database digest
must fail even with refreshed archive, dump and E8 checksums.

Exit 0 reports 102 packages, 102 files and 6,684,672 bytes, including two
warmups. `forward_files_sha256` is the SHA-256 of the sorted version and
digest TSV used in the forward comparison. Exit 2 rejects inconsistent
or unsupported inputs. This reader accepts plain pg_dump COPY text with
hex bytea and package rows below 64 KiB. It checks selected source columns
and storage only. SQL restore, timestamps, target data, live permissions,
reverse transfer and replay remain separate checks.

### Check the round A account and SSH key import

The copy check now requires the three regular account keys created by
`tools/e7/git.sh` and exported by `e8_access_snapshot`. It verifies the
developer, reporter and outsider against the four exported accounts.
Each public key must have the title and comment for that run and role,
the Ed25519 wire format and a distinct SHA-256 fingerprint matching the
export. Reject expired or expiring keys, alternate usage, ineligible
accounts, extra keys and keys for round B. An outsider can have a key
without a grant on any project. Only counts appear in the result.

For a separate native import diagnostic, use the pins above and a trusted
build stored outside the capture. Check its digest independently before use.
Set `TMPDIR` to a short private path outside the source tree with room for
a new copy of the inputs, the executable and a fresh PostgreSQL 17 cluster.
The candidate commit and migrations must be available in the checkout.

```bash
umask 077
python3 -B tests/compat/benchmark/conversion_keys.py "${pins[@]}" \
  --checkpoint "$FENCED_CAPTURE" --executable "$FORGE_BIN"
python3 -B scripts/compat.py run compat.benchmark.test_conversion_keys --timeout 90
```

This command makes and verifies its own temporary clone, checks a private
copy of the executable and initializes a native database on a private Unix
socket. It checks the SQLx history before importing the four accounts.
It invokes `import-ssh-keys` twice, reading the target independently after
each call. It compares all source account and key IDs, usernames, public
material without comments, titles, fingerprints, account eligibility and
usage. Target key IDs must stay unchanged on retry.

The probe rechecks the private cluster and deletes just the imported key
with the lowest source ID there. It checks that the source instance, key ID,
owner and fingerprint remain mapped to a null target. It checks the export,
then imports the original three keys a third time. The removed key must
stay absent. Both other keys, their target IDs and all account mappings must
remain intact before and after this replay. Finally it checks the source and
clone again. It never reads client private keys or starts SSH. This tests
import behavior after a database deletion. It does not exercise the key
removal API or prove authentication was revoked.

Exit 0 means this subset matched. Exit 2 means the inputs, lab or readback
failed verification. No dump is loaded, no project is converted and no
authentication is attempted. The full forward and reverse legs, application
restart and converted round B remain independent.

### Rehearse project and membership import on generated Git histories

Add `--project-grants` to the `conversion_keys.py` command above. Keep
the same verified checkpoint, executable, identity and SQLx pins. The
diagnostic consumes the account importer's mapping only after comparing
all four source IDs and names. It generates four bare Git repositories
with distinct content inside its private cluster directory. It never
unpacks the archived repositories. For each project it uses the cloned
branch rules and original API ID, requires a dry-run snapshot digest
before import and verifies the target against that digest at the end.

Run the membership importer twice per project, matching
`tools/e8/forward-core.sh`. After each round the diagnostic checks these records.

* Four project ID mappings, owners and local project names.
* Four non-owner membership receipts with source IDs, access level,
  user mapping and original creation instant at PostgreSQL precision.
* Eight effective grants including the four personal namespace owners.
  Neither an extra outsider grant nor a missing Reporter is acceptable.

Before importing memberships, then after each of the two passes, map
each preserved API ID to its native UUID. Read its bare repository from
the disposable cluster's own repository directory. Check Git object
integrity, symbolic HEAD, the complete branch set and parent links.
Each generated history has a root on `main` and a child on `feature-02`.
Verify both README byte strings independently and compare both commit
IDs with the generated source and the first readback. A different
message with the same trees must still fail. This covers eight
synthetic commits across four repositories. Never unpack a captured
archive for this rehearsal.

The synthetic membership export uses a UTC offset. CE 19.6.2 stores
`members.created_at` without a time zone and the E8 query in
`tools/e8/exchange.sh` applies `AT TIME ZONE 'UTC'`. A missing offset or
a timestamp requiring rounding blocks this diagnostic.

The output includes only counts and verification flags for this step.
It leaves `archive_history_verified` and `conversion_verified` false.
The original Git history, repository path remapping, web access, queued
work, reverse conversion and converted replay still require separate
checks. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_conversion_grants --timeout 90`.

### Import and edit the round A UI work item

Use the private pins and generated project setup above. Run this separately
from `--upload-api` so each rehearsal issues local credentials once.

```bash
python3 -B tests/compat/benchmark/conversion_keys.py "${pins[@]}" \
  --checkpoint "$FENCED_CAPTURE" --executable "$FORGE_BIN" \
  --project-grants --project-issues
python3 -B scripts/compat.py run compat.benchmark.test_conversion_issue_history --timeout 120
```

The probe imports the two verified rows from `ce/issues` twice, following
[the E8 forward driver](../../../tools/e8/forward-core.sh). The first
import must create both issues and 44 state events. The retry must create
nothing. Reject any skipped records. Compare the target project and issue
mappings, authors, IIDs, titles, null or empty descriptions, timestamps
and the ordered events against the export. Target IDs can differ from CE
IDs but must remain stable across retries.

A flat list of event IDs, authors, states and times cannot distinguish the
work item from the marker. Inside a transaction on the private target,
the control moves the first event to the marker. Check that only its
parent changed, require rejection and verify the original rows after
rollback. A matching run reports `project_issues.wrong_parent_rejected=true`.

The owner reads both issues and their timelines through the local API.
Match every event to its target ID, work item and mapped user. The marker
must have an empty timeline. Confirm the deleted IID returns 404. The other
three imported users and an anonymous reader cannot see the work item's
events. Only then does the owner close it with one PUT. Verify one new
local event without a CE ID, retry the original import, restart GitCrab
and repeat the independent reads. All 44 imported events must survive,
followed by the new closure.

Exit 0 confirms this native subset on generated repositories. A missing
read, overwritten edit or accepted control exits 2. The check observes
the deleted IID but does not allocate a new issue or verify the original
high-water mark from `internal_ids`. It leaves the full forward conversion,
reverse conversion and paired replay open and awards no behavioral passes.

### Reserve the deleted issue IID before the next write

A 404 alone cannot prove that a deleted number stays unavailable. Run both
commands below on the same pinned inputs. Each invocation creates its own
verified copy, PostgreSQL 17 cluster and GitCrab instance.

```bash
for mode in transfer omit-control; do
  status=0
  python3 -B tests/compat/benchmark/conversion_keys.py "${pins[@]}" \
    --checkpoint "$FENCED_CAPTURE" --executable "$FORGE_BIN" \
    --project-grants --project-issues --issue-counter "$mode" || status=$?
  case "$mode/$status" in
    transfer/0|omit-control/1) ;;
    *) exit 1 ;;
  esac
done
python3 -B scripts/compat.py run compat.benchmark.test_conversion_issue_counter --timeout 120
```

Before starting PostgreSQL, read the pinned plain `direct/ce.sql` dump
as COPY data. Bind both exported issue IDs, IIDs and authors to the UI
project and its `project_namespace_id`. The one namespace counter with
`usage=0` must equal the deleted IID from round A. A missing, stale,
ambiguous or unsupported dump exits 2. Never execute the dump.

After importing the two issues, verify the target counter equals the
largest visible IID. The `transfer` arm applies the counter update from
[forward-relations.sh](../../../tools/e8/forward-relations.sh) only to the
mapped project at that value. The `omit-control` arm skips the update.
Both arms close the work item, repeat the import and restart GitCrab.
Check the counter and all imported history before the owner creates one
issue through the API. Read the new row and counter through SQL, restart
GitCrab again, fetch the new issue by IID and repeat the SQL checks.
The identity, timestamps, two import mappings and 45 events must agree.

In `project_issues`, `iid_gap_after_import` and `iid_gap_before_write`
measure how far the native counter trails the source at each stage.
Exit 0 requires the new IID to follow the source high-water mark and
the deleted IID to remain absent. Exit 1 records a confirmed allocation
inside the reserved range. With visible IIDs 1 and 2 and deleted IID 3,
the transfer allocates 4 and the control reuses 3. With a wider gap,
`reused_deleted_iid` records only an exact collision. Inconsistent
evidence exits 2. Neither arm grants CE parity or full conversion credit.
