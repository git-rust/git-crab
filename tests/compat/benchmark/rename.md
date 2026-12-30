# R00 private project handoffs

Run the second journey of #888 on a disposable GitCrab. Use the same PostgreSQL 17
tools and short temporary path as [W07](pipelines.md). Provide a trusted local server
binary, its SHA-256, its declared source commit, the F01 lock directory and the
pinned GitLab FOSS 19.6.2 checkout. The driver validates source anchors in
`rename_data.RULES` and resolves the 24 borrowed REST keys in the lock before
creating data.

```sh
python3 scripts/compat.py run compat.benchmark.test_rename
python3 tests/compat/benchmark/rename_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --binary-sha256 "$DIGEST" --source-sha "$SOURCE" --out "$OUT"
```

Set OUT to a fresh file outside the source and lock directories. Do not set
DATABASE_URL, BASE_URL or FORGE_REPOS. The driver creates all credentials,
repositories and a socket-only PostgreSQL cluster locally. It discards the
temporary fixture when done. Git clones have no checkout and HTTP redirects
are inspected without following them. No job is executed.

The owner pushes twice, leaves an issue open and deletes another, creates a
private fork, uploads a Git LFS object and embeds a PNG in the wiki. A reporter
inherits the original group. A maintainer inherits the destination. Reads at
four checkpoints test the original path, the new namespace, the renamed project
and a new server process on the same storage. A transfer uses exactly one PUT.
By default the recorder observes its status but withholds the acknowledgement from the
caller. Recovery reads the stable numeric ID and each path independently.
This simulates an acknowledgement lost at the application boundary. It does
not interrupt the socket, kill the process mid-write or retry a mutation.

The response for an old path must have an absolute numeric Location with its
query intact, the bare CE message and no Content-Type. At each checkpoint
the driver checks fresh clones and the file API, the fork origin, the LFS
pointer and downloaded bytes, the wiki Markdown and image bytes over HTTP
and Git, search, inherited membership and actor access, pending job and
pipeline, and both ordered push events without duplicates. The graph check
crosses these object boundaries. The offline negative controls change one
join at a time while the other objects remain independently valid.

The JSON output contains selector names, status, role, owner and differences.
Project search is supplementary to the pinned route capture. Git, LFS and
image reads have no REST vote. Exit 1 signals a difference, blockage or restart
drift. Exit 2 signals an incomplete run. A clean run is still single-engine
evidence. The source SHA is declared, and the executable digest is checked
on both starts. CE runtime, DB swap, conversion, UI, real Runner, isolated versus
composed timing and crash recovery remain unverified.

## Lose a transfer response at the socket

Add `--disconnect-transfer` for the real client disconnect. Run the same
command again with a fresh output and `--fault wrong-transfer-readback`
for a negative control. Both runs can include `--lfs`.

The owner sends one PUT. The client waits for the first byte of the HTTP
response with a non-consuming socket peek, then closes the connection
without reading the status or body. The report counts the status as
`unobserved` separately from successful reads and differences.
An error before the first byte blocks the run. The client never repeats
the PUT, including on timeout.

Recovery opens a new connection to read the numeric project ID. Require
HTTP 200, the original identity, private visibility and the expected
destination namespace and path before proceeding to rename. The fault
control deliberately reads the private fork, requires its exact identity
and expects recovery to stop at `unconfirmed_transfer` with exit 1.
Check `recovery_control_matched` and the absence of any later writes.
The normal run continues through the old paths, fork, issue history,
access checks and restart. Any redirect or graph differences still fail.
This probes a lost response after the server starts replying. It does
not test a server crash during the write.

## Bind Git LFS downloads to the transferred project and its fork

Add `--lfs` to use the [T05 client pins](clients.tsv) for Git 2.56.1 and Git LFS
3.6.1. Without this option the driver keeps its original owner HTTP download
and Git pointer checks. For the two runs below, set `OUT_DIR` to an empty private
directory outside the source and lock directories. Use the same trusted inputs
as above.

```sh
run_handoff() {
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --lfs --fault "$1" --out "$OUT_DIR/$1.json"
}
run_handoff none
run_handoff wrong-fork-lfs
```

At each of the four checkpoints the owner uses the two fresh clones to run
`git lfs fetch origin HEAD`. A changed commit or pointer blocks the fetch.
The driver checks the origin, the endpoint from `git lfs env` and the absence
of a cached object before handing the LFS client an owner credential. It checks
the downloaded bytes by size and SHA-256 and runs `git lfs fsck --objects HEAD`.
Each REST project ID, current path and HTTP clone URL must identify the
repository used by the LFS client.

The eight W03 selectors end in `project.lfs.client` or `fork.lfs.client`.
Each records the synthetic repository path, commit, fetch and fsck exit codes,
size and digest. They add no REST keys, component votes or CE passes.

The control changes only the fork's LFS endpoint for the last fetch after
restart. The renamed source has the same commit, pointer and bytes. Both
fetch and fsck must still succeed. Expect exit 1, `lfs_control_matched=true`
and a `repository` difference at `restart.verify.fork.lfs.client` owned by W03.
An incomplete schedule or a different failure in the clone and LFS checks
invalidates the control with exit 2. Unrelated journey differences remain in
the report. Compare them with the run using `--fault none`.

## Check inherited Git access on old and current paths

Add `--git-access` to the normal run. Use Git 2.56.1 from the T05 matrix.
Repeat with `--fault wrong-git-actor` and a distinct private output. Both
modes work with `--lfs` and `--disconnect-transfer`.

Run each check on the current repository and all previous paths. This
gives one path before transfer, two after transfer and three after rename,
then the same three on restart. The source Reporter can read only before
transfer. The destination Maintainer can read only after transfer. The
outsider has no access throughout. Validate each of the 27 reads with an
independent smart HTTP advertisement and a fresh `git ls-remote`. Expect
nine reads of the exact main tip and eighteen denials with HTTP 404, no
refs and a corresponding Git failure. The CE anchors for moved downloads
and nonmember denials are in `spec/requests/git_http_spec.rb` at lines
1227 and 1241. No alias follows an HTTP redirect. These checks add no
REST votes. The report omits headers, URLs and Git diagnostics.

The control uses the destination Maintainer for the source Reporter's
first alias after restart. Both clients must read the correct tip for
this intentionally wrong actor. Expect exit 1 and
`git_access_control_matched=true` with one W03 access difference at
`restart.verify.git_access.0.reporter`. A missing selector, another Git
access difference or a failed control read blocks the control with exit 2.
All unrelated journey differences remain visible.

## Reconcile event pages across a lost response

Run the handoff with `--event-pages --disconnect-transfer --lfs --git-access`.
Repeat with a fresh output path and `--fault repeat-event-page`. The focused
offline suite is `python3 scripts/compat.py run compat.benchmark.test_rename_events`.

At each checkpoint, request single-event pages in ascending and descending
order, including the empty third page. Bind both pushes to the IDs from
the unpaginated history, the owner, the original project and the exact
branch and commit boundaries. This adds 24 W06 reads of the existing
project events route without adding votes. The pinned CE source declares
the sort and pagination options in `lib/api/project_events.rb`.

The control requests the first ascending page again in place of the
second after restart. Check that both real responses carry the same event.
Expect exit 1, `event_pages_control_matched=true` and a single new
`event` difference on `restart.verify.event_pages.asc.2`. A missing page
or unrelated event failure invalidates the control with exit 2. Keep
unrelated redirect differences in both runs.

## Distinguish a deleted issue from a live fork issue

Add `--fork-issues` to the handoff above. Repeat with a fresh output and
`--fault wrong-fork-issue`. For the complete local scenario, include
`--disconnect-transfer --event-pages --lfs --git-access` in both runs.
Run `python3 scripts/compat.py run compat.benchmark.test_rename_issues`
for the offline controls.

Before transfer the owner creates two issues in the private fork. Their
project-local numbers and titles must match the open and deleted issues
in the source. All four global IDs must differ. At each checkpoint read
both issues directly in each project and search each project for
`Pending`. The source must retain its open issue and return 404 for the
deleted one. Both fork issues must remain open. Check the exact search
results without relying on order, including project ID, global ID, IID,
state, title and the current work item URL. CE scopes issue lookup to the
project in `lib/api/helpers.rb` and search in `lib/api/search.rb`.

The two writes and sixteen additional reads reuse the existing W04 routes
and supplementary W06 search. They add no votes. In the control the first
fork read after restart requests the renamed source issue instead. Require
HTTP 200 and the complete source identity with the same IID and title.
Expect exit 1, `fork_issues_control_matched=true` and one new W04
`identity` difference at `restart.verify.fork_issues.active`. A missing
read, a substitute with the wrong identity or another issue failure blocks
the control with exit 2. Compare the unrelated redirects and the unobserved
transfer with the normal run.

## Distinguish pending jobs on the same commit

Add `--pending-ci` to the namespace handoff. Use an isolated local database
without Runners. The original push creates one pending pipeline. The owner
submits one API pipeline on the fork at the same commit. The two pipelines
share a project-local IID, branch and job name. They must have different
global pipeline and job IDs. Loss of the fork creation response blocks
the run without a second submission.

With the pinned inputs above and a fresh private `OUT_DIR`, run both cases.

```sh
run_pending() {
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --pending-ci --disconnect-transfer --event-pages --fork-issues \
    --git-access --lfs --fault "$1" --out "$OUT_DIR/$1.json"
}
run_pending none
run_pending wrong-pending-job
python3 -B scripts/compat.py run compat.benchmark.test_rename_pending --timeout 120
```

The two setup requests and 20 reads at each of four checkpoints add 82
W07 and W07R observations. Check the pipeline detail, pipeline jobs and
job detail against the original project, main tip, global and local IDs,
source, state and current URLs. Check the actor, absence of an assigned
Runner, start or finish times and artifacts. Require exactly one pending
job per pipeline. Looking up the other project's job or pipeline through
any of the three routes must return 404 without object data. The Reporter
can read the source job only before transfer, the Maintainer only after
transfer. The outsider cannot read it. None of these three users may read
the owner's personal fork job. CE scopes these calls in
`lib/api/ci/pipelines.rb:221,507` and `lib/api/helpers.rb:422`.

The negative control reads the actual source job instead of the fork job
after restart. Both requests return HTTP 200. Require
`pending_control_matched=true` and one new W07R `identity` difference at
`restart.verify.pending.fork.job`. A missing probe or another pending
failure invalidates the control with exit 2. Compare unrelated differences
and the unobserved transfer in both reports. These checks do not register
a Runner, execute CI jobs or award component or CE votes.

## Follow Wiki images and search results through the namespace change

Add `--fork-wiki` to the local handoff. The source and personal fork each
have a Home page that embeds an upload named `image.png`. Each upload has
its own path. Both PNGs are 68 bytes long. The source has a white pixel,
the fork a black one. The offline test verifies the chunk CRCs and the
two decompressed scanlines. The default run keeps the original binary
fixture, whose IDAT CRC is invalid. Its byte comparison cannot establish
that an image decoder accepted it.

```sh
run_wiki() {
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --pending-ci --disconnect-transfer --event-pages --fork-issues \
    --git-access --lfs --fork-wiki --fault "$1" --out "$OUT_DIR/wiki-$1.json"
}
run_wiki none
run_wiki wrong-fork-image
run_wiki wrong-wiki-search
python3 -B scripts/compat.py run compat.benchmark.test_rename_wiki --timeout 90
```

Use fresh output paths. The 58 extra W06 observations include three setup
requests, four page reads, four searches, four fresh Wiki clones and 43 HTTP image reads.
The fork's page ID and Markdown must survive transfer, rename and process
restart. Match its upload path and exact image bytes over Git and HTTP.
The Reporter can read the original project only before transfer, the
Maintainer only after transfer. Only the owner can read the private fork.
A readable old URL must return 301 pointing directly to the current
attachment on the same origin. Inspect the Location without following it.
Require 404 without a Location or image bytes for the denied roles,
including the outsider. These checks cover destination identity. The
separate W02 checks retain the exact REST redirect requirements.

CE anchors include `spec/requests/api/wikis_spec.rb:744-754`,
`app/controllers/concerns/wiki_actions.rb:30,457-459` and
`app/controllers/concerns/routable_actions.rb:6-9,45-55`. In the image control,
the owner's final fork HTTP request reads the renamed source upload.
Require HTTP 200 with its exact PNG bytes, `fork_wiki_control_matched=true`,
and one new `bytes` difference at `restart.verify.fork_wiki.fork.owner`.
Expect exit 1. A missing read or another Wiki failure invalidates the
control with exit 2. Compare unrelated differences and the unobserved
transfer across both reports. This single-engine run does not exercise a
browser or establish CE parity.

At each checkpoint the owner searches for `R00needle` in the source Wiki.
With `--fork-wiki`, repeat the search in the fork. Both pages have the
same name and first line. Require a single hit for the expected project,
`Home.md` path and filename, `Home` basename, `main` ref and start line 1.
Compare the complete two-line excerpt, including the upload link and
trailing newline, with the Markdown seeded for that project. Keep excerpts
and upload paths out of the report. The offline controls substitute only
the excerpt while preserving the correct project ID and filename.

The `wrong-wiki-search` control sends the last fork search to the renamed
source after restart. Require HTTP 200 with the source excerpt, exit 1,
`wiki_search_control_matched=true` and only `home` and `excerpt` differences
at `restart.verify.fork_wiki.search`. Missing or ambiguous evidence exits 2.
The CE sources in `lib/api/search.rb:20,382` and `lib/api/entities/blob.rb:6-17`
identify the search scope and response fields. The exact excerpt is a local
fixture check and contributes no CE votes.

## Fetch through the original URL after another project claims it

Add `--reclaim-path` to retain one Git client across transfer, rename
and two server restarts. Use the private inputs and client pins above
and two fresh output files.

```sh
for fault in none wrong-retained-fetch; do
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --event-pages --fork-issues --pending-ci \
    --git-access --lfs --fork-wiki --reclaim-path --fault "$fault" \
    --out "$OUT_DIR/$fault.json" || code=$?
  printf '%s exit %s\n' "$fault" "$code"
done
python3 -B scripts/compat.py run compat.benchmark.test_rename_reclaim --timeout 120
```

The owner adds the original `qa-source/origin` URL as a remote before the
transfer. Fetch `main` to a new local ref at each of the four existing
checkpoints. Require the original tip and the bytes of `proof.txt`.
A cached ref cannot satisfy the next fetch. The configured remote and
local Git directory must survive every phase.

After the first restart the owner creates another private project at
`qa-source/origin` in the source group. Confirm a fresh project ID before
pushing the same `proof.txt` under a different root commit. GitLab CE
19.6.2 removes conflicting redirects on creation in
`app/models/route.rb:27,73`. The client must now fetch the new project's
tip through the same URL. Repeat on a third process with the same storage.

At both of these checkpoints check the three paths as owner, original
Reporter, destination Maintainer and outsider. Only the intermediate path
still redirects for an authorized reader. For a denied request require a
404 without a Location header. Compare both numeric project and file
reads with the expected commits. The private fork must still refer to the
transferred project. The 42 extra observations reuse the existing REST routes
and grant no component votes.

Expect exit 0 with `none` on a matching run and one intentionally unobserved
transfer response. The control directs only the last fetch to the intermediate
alias. Expect six successful fetches with equal file digests, exit 1,
`reclaim_control_matched=true` and one W03 `commit` difference at
`reclaimed.restart.reclaim.fetch`. Confirm that `restart_drift` lists only
`reclaim.fetch`. An incomplete control exits 2. This tests the local Git
and REST clients. It leaves paired CE execution, project route reuse by
other owners and server failure during the transfer unverified.

## Check Git LFS after the old URL changes hands

Add `--reclaim-lfs` to the run with `--reclaim-path --lfs`. Both private
projects use `proof.bin`. Their 19-byte payloads differ by one byte. The
fork retains the original object. The replacement uploads its object to
the reclaimed URL before pushing its own pointer. The source anchors in
`app/controllers/repositories/lfs_api_controller.rb:63,70` select objects by
project and OID in GitLab FOSS 19.6.2.

```sh
for fault in none wrong-reclaimed-lfs; do
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --event-pages --fork-issues --pending-ci \
    --git-access --lfs --fork-wiki --reclaim-path --reclaim-lfs \
    --fault "$fault" --out "$OUT_DIR/reclaim-lfs-$fault.json" || code=$?
  printf '%s exit %s\n' "$fault" "$code"
done
python3 -B scripts/compat.py run compat.benchmark.test_rename_reclaim --timeout 120
```

The eight additional W03 observations cover the batch and upload, then
three fresh clones both before and after the final restart. Check the
source, fork and replacement against their expected Git tips, `proof.txt`
and exact pointers. Each clone starts without the requested LFS object.
Verify the configured endpoint, fetch, `git lfs fsck`, byte count and
SHA-256. A missing pointer blocks its read even if both processes agree.

A matching run exits 0. The control reads the source instead of the
replacement for the last clone only. All six fetches and object checks
must succeed. Expect exit 1 with `reclaim_lfs_control_matched=true` and
one difference at `reclaimed.restart.reclaim.lfs.replacement` covering
`repository`, `commit` and `bytes`. Only `reclaim.lfs.replacement` should
appear in `restart_drift`. An incomplete control exits 2. This local
owner check awards no component votes and leaves paired CE runs pending.

## Create an issue through the reclaimed path

Add `--reclaim-issues` with `--reclaim-path --fork-issues`. After the first
restart, the Reporter from the original group submits one issue through
`qa-source/origin` in the replacement project. It shares its title and IID
with the transferred issue and the private fork issue. Require a distinct
global ID, the replacement project, the Reporter as author and the correct
work item URL. A missing or ambiguous response stops the run without a retry.

```sh
for fault in none wrong-reclaimed-search; do
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --event-pages --fork-issues --pending-ci \
    --git-access --lfs --fork-wiki --reclaim-path --reclaim-lfs \
    --reclaim-issues --fault "$fault" --out "$OUT_DIR/claim-$fault.json" || code=$?
  printf '%s exit %s\n' "$fault" "$code"
done
python3 -B scripts/compat.py run compat.benchmark.test_rename_issues --timeout 120
```

Before and after the second restart, each of four actors reads each issue
by the encoded project path and searches for `Pending` by numeric project ID.
The owner sees all three projects. The Reporter sees only the replacement,
the Maintainer only the transferred project and the outsider none. Expect
10 successful reads and 14 project denials at each checkpoint, all without
redirects. Check the exact unordered search results, including the second
issue that lives only in the fork. Require the original author and current
work item URL on every hit. The CE anchors are `lib/api/issues.rb:371`,
`lib/api/search.rb:12,382` and `lib/api/entities/issue_basic.rb:23`.

A matching run exits 0. The control sends the owner's final replacement
search to the transferred project. Require HTTP 200 with the actual source
issue and exit 1 with `reclaim_issues_control_matched=true`. Expect a single
W06 `identities` difference at
`reclaimed.restart.claim_issues.replacement.owner.search` and only
`claim_issues.replacement.owner.search` in `restart_drift`. Missing or
ambiguous control evidence exits 2. The 49 additional W04 and W06
observations add no REST keys, component votes or paired CE evidence.

## Recheck Wiki images after the old URL changes hands

Add `--reclaim-wiki` with `--fork-wiki --reclaim-path`. The owner writes
a third Home page in the replacement project and uploads a gray pixel
as `image.png`. All three uploads have the same filename and size. Their
bytes and upload paths must differ. A lost write response blocks the run
without a second write.

```sh
for fault in none wrong-reclaimed-image; do
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --event-pages --fork-issues --pending-ci \
    --git-access --lfs --fork-wiki --reclaim-path --reclaim-lfs \
    --reclaim-issues --reclaim-wiki --fault "$fault" \
    --out "$OUT_DIR/claim-wiki-$fault.json" || code=$?
  printf '%s exit %s\n' "$fault" "$code"
done
python3 -B scripts/compat.py run compat.benchmark.test_rename_wiki --timeout 120
```

Before and after the second restart, read each page and its search
excerpt by project ID. Check the attachment bytes in three fresh Wiki
clones. Independently read the images over HTTP without following redirects.

| Link and upload | Owner | Reporter | Maintainer | Outsider |
| --- | ---: | ---: | ---: | ---: |
| Renamed source | 200 | 404 | 200 | 404 |
| Private fork | 200 | 404 | 404 | 404 |
| Original project path with replacement upload | 200 | 200 | 404 | 404 |
| Original project path with source upload | 404 | 404 | 404 | 404 |
| Intermediate project path with source upload | 301 | 404 | 301 | 404 |

Require exact PNG bytes on success. Only the intermediate path may
redirect, to the renamed source attachment on the same server. Neither
redirects nor denials may contain a PNG. Reports omit upload paths and
image bodies.

A matching run exits 0. The control reads the real source image in place
of the owner's final replacement request. Require HTTP 200, exit 1 and
`reclaim_wiki_control_matched=true`. Expect a single `bytes` difference at
`reclaimed.restart.claim_wiki.replacement.owner` and only
`claim_wiki.replacement.owner` in `restart_drift`. An incomplete control
exits 2. The 61 additional W06 observations give no component or CE votes.

## Check push events at the reused URL

Use `--reclaim-events` with `--event-pages --reclaim-path`. Run the two
history cases and the full access check in separate disposable fixtures.

```sh
check_push_history() {
  mode=$1
  shift
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --event-pages --fork-issues --pending-ci \
    --git-access --lfs --fork-wiki --reclaim-path --reclaim-lfs \
    --reclaim-issues --reclaim-wiki --reclaim-events "$@" \
    --out "$OUT_DIR/claim-events-$mode.json" || code=$?
  printf '%s exit %s\n' "$mode" "$code"
}
check_push_history history
check_push_history control --fault wrong-reclaimed-event
check_push_history access --reclaim-event-access
python3 -B scripts/compat.py run compat.benchmark.test_rename_events --timeout 120
```

Read ascending single-event pages through the first empty page, before
and after restarting with all three projects present. The owner reads by
numeric ID and by encoded path. The Maintainer reads the renamed source
by path and the Reporter reads the new project at the original URL.
Expect the two original pushes on the renamed source, none on the fork
and exactly one new push on the replacement. Check each event against
the project, author, branch and both ends of the Git commit transition.
Pin the replacement's distinct event ID on its first valid numeric read.
The 34 reads must agree across restarts. A matching run exits 0.

The control requests the renamed source's first push instead of the
replacement's first push on the final owner path read. Both are HTTP 200
singletons for a new `main` branch by the same owner. Require exit 1,
`reclaim_events_control_matched=true` and a single `event` difference at
`reclaimed.restart.claim_events.replacement.path.owner.1`. Only
`claim_events.replacement.path.owner.1` should appear in `restart_drift`.
An incomplete control or another event difference in the control exits 2.

`--reclaim-event-access` adds 14 denied path reads across the two phases.
Require a direct 404 on all three projects for the outsider, on the source
and fork for the Reporter and on the replacement and fork for the Maintainer.
The pinned CE `spec/requests/api/project_events_spec.rb:102-107` checks
the non-member status. The expected `{"message":"404 Project Not Found"}`
body is inferred from `lib/api/project_events.rb:41` and
`lib/api/helpers.rb:158-160,186-196,636-641,1341-1353`. Confirm it in a
paired run. A generic `{"message":"Not found"}` is recorded as
`denial_shape=generic` and a `hidden` difference, even when stable across
both phases. The report omits event payloads. All reads reuse W06's
events route and add no CE or component votes.

## Recheck CI collections when the old path belongs to a fresh project

Run `--reclaim-ci` with `--pending-ci --reclaim-path` in an isolated lab
without Runners. The replacement has Auto DevOps disabled and no CI file.
Its only commit requests `[skip ci]`. No pipeline or job is submitted by
these extra reads.

```sh
for fault in none wrong-reclaimed-jobs; do
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --pending-ci --reclaim-path --reclaim-ci \
    --fault "$fault" --out "$OUT_DIR/claim-ci-$fault.json" || code=$?
  printf '%s exit %s\n' "$fault" "$code"
done
python3 -B scripts/compat.py run compat.benchmark.test_rename_pending --timeout 120
```

Before and after the second restart, the owner reads each project's
pipeline and job lists by numeric ID and encoded path. Require 24 direct
HTTP 200 responses. The renamed source and fork must each retain their
own single pending pipeline and job at the original commit. Check both
URLs, the nested pipeline identity, the actor and the absence of Runner
activity. Both replacement lists must be empty arrays. A matching run
exits 0. The CE source scopes the lists to the requested project in
`lib/api/ci/pipelines.rb:96` and `lib/api/ci/jobs.rb:69`. Confirm the
empty-project behavior separately on CE.

The control reads the renamed source's job list in place of the final
replacement path read. Require the actual pending source job, exit 1,
`reclaim_ci_control_matched=true` and a single `empty` difference at
`reclaimed.restart.claim_ci.replacement.path.jobs`. Only
`claim_ci.replacement.path.jobs` should drift. A malformed substitute
or another pending CI difference blocks the control with exit 2.
These reads reuse W07 and W07R routes and add no component or CE votes.

## Verify repository files after the original path is reclaimed

Use `--reclaim-files` with `--reclaim-path`. Set `OUT_DIR` to an empty
private directory and use a fresh lab for each run.

```sh
check_reclaimed_files() {
  mode=$1
  shift
  code=0
  python3 -B tests/compat/benchmark/rename_local.py \
    --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
    --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --disconnect-transfer --reclaim-path --reclaim-files "$@" \
    --out "$OUT_DIR/claim-files-$mode.json" || code=$?
  printf '%s exit %s\n' "$mode" "$code"
}
check_reclaimed_files history
check_reclaimed_files control --fault wrong-reclaimed-file
check_reclaimed_files access --reclaim-file-access
python3 -B scripts/compat.py run compat.benchmark.test_rename_files --timeout 120
```

Before and after the second restart, read `proof.txt` by numeric
project ID at the pushed commit and by encoded project path at `main`.
The owner reads the renamed source, its private fork and the replacement.
The inherited Maintainer reads the source and the inherited Reporter
reads the replacement. Require 20 direct JSON responses with HTTP 200
and exit 0. Check the file metadata, Git blob ID, exact Base64 bytes,
SHA-256, commit and last change against the fixture and Git pushes.
The source and fork share a history. All three projects share the same
file bytes and blob ID. The replacement alone has a different commit.
The pinned `lib/api/files.rb:51-65,183-199,386-403` binds these fields
to the requested project and ref.

The control substitutes the renamed source for the owner's final read
of the replacement path. Require a real HTTP 200 with matching bytes
and both commit fields identifying the source. Expect exit 1,
`reclaim_files_control_matched=true`, a single W03 `history` difference
at `reclaimed.restart.claim_files.replacement.path.owner` and only
`claim_files.replacement.path.owner` in restart drift. A malformed
substitute or any other journey difference blocks the control with exit 2.

`--reclaim-file-access` adds 28 denied ID and path reads across both
phases. The outsider cannot read any of the three projects. The Reporter
loses access to the renamed source, the Maintainer has no access to the
replacement and neither inherits the fork. Require direct HTTP 404 and
`{"message":"404 Project Not Found"}`. The pinned CE spec checks the
private project response for anonymous users and the inherited Reporter's
successful read in `spec/requests/api/files_spec.rb:655-659,713-725`.
The expected response for authenticated nonmembers is inferred from
`lib/api/helpers.rb:158-160,186-196,636-641,1341-1353` and needs a
paired run. Record a generic
`{"message":"Not found"}` as `denial_shape=generic` and a `hidden`
difference even when stable across restarts. These probes omit file
payloads and reuse the W03 route without adding component or CE votes.
