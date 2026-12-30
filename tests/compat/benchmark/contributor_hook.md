# R00 issue delivery after merge

Use the [local contributor prerequisites](contributor.md) and a private temporary directory on Linux.
The W10 receiver binds a single ephemeral loopback port. Only its origin is permitted for the
disposable application. Keep at least 655 MiB free before starting.

```sh
python3 -B tests/compat/benchmark/contributor_hook.py \
  --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" \
  --ce-source "$CE" --lfs --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_contributor_hook
```

The owner registers an issue webhook after the W01–W05 contribution has merged.
The developer updates the linked issue with the merge SHA. The W10 receiver checks
the issue, project, actor, changed description and destination. The first request
is received in full. The driver stops its own verified sender before the first
acknowledgement and checks for one pending delivery and an empty journal.
After restart the receiver returns 503 on automatic retry. An owner resend of
that log entry must succeed with 200. All three attempts must have distinct
delivery IDs, a shared idempotency key and byte-identical payloads.

After membership removal and once more after restart, the developer's edit must
return 404. The owner must see the previous issue description, the original hook,
and the same two ordered journal entries. The queue must be empty and the receiver
must still have exactly three attempts when the final child shuts down.
The JSON section `hooks` records route names, statuses, queue and journal counts
and source anchors. Credentials, payloads and callback addresses stay in memory.

Use `--fault wrong-issue` with a separate output. The developer edits a real second
issue. Its successful PUT and valid callback must fail the W10 `event_to_issue`
check. The base contribution's own fault setting remains unchanged.

Exit 0 means the selected local checks held. Exit 1 indicates a difference and
exit 2 a blocked run. The queue and journal rules are GitCrab observations.
The pinned CE specs are source anchors only. This run gives no paired, swap,
performance or component credit. It excludes other integrations and uses no CI jobs.

## Reconcile the release file with the delivered issue change

Add `--publication` to run the [package and release checks](contributor.md#extend-the-same-graph-with-a-package-and-a-release)
in the same project, before each callback checkpoint. With `--lfs` the
developer publishes the attachment materialized by the fresh merge clone.
Without it the source is the merged guide. Both modes publish a different
baseline file alongside the chosen one.

The issue change carries the merge SHA and the digest of a package file.
The receiver checks both the object and change fields of each delivery.
At all four checkpoints the delivered digest must match the bytes fetched
through the release asset. This includes retry, manual resend and denial
after membership removal. Only digests and the existing local projections
are recorded. The hook payload and its credentials stay private.

For the negative control use a new output and add `--publication --fault wrong-file`.
The real baseline digest is delivered for the correct issue. The callback
history, package files and release link must pass their own checks. Expect
exit 1 at W10 `event_to_package`. This control tests the link across the two
observations. Inspect the complete publication and hook schedules before
attributing that failure. The existing `wrong-issue` control fails earlier.
These are single-engine observations, with zero component votes. CI, the paired registry,
real deployments and CE execution remain open.

## Observe a release conflict

Run the first command with a fresh output and add `--publication --fault busy-release`.
The driver holds an exclusive lock on its one temporary bare repository
only during the release POST, after validating the tag creation response.
Expect exit 1 at W09 `release_status`. The last four publication steps should
show tag creation 201, release creation 409, tag GET 200 with
`tag_without_release` and release GET 404 with `not_found`. Both GETs run
as owner after the lock is released. No release write is retried.

On any release creation 409 the report includes `publication.release_conflict`.
GitCrab's known JSON responses map to `repository_busy`, `duplicate_release`
or `ref_transaction`. The last label identifies a failed ref transaction.
It cannot establish that the tag changed. Other envelopes yield `unclassified`.
Only the status, route and fixed diagnostic labels are retained. The two
reads are separate observations. They cannot establish atomicity or
turn a rejected write into a pass. These labels describe this GitCrab build.
Earlier reports containing a status alone cannot identify the cause.

Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_contributor_release`.

## Check the contributor notification

Add `--publication --mail` to the first command. A second loopback receiver
accepts one message to a fixed synthetic address. It never forwards mail.
The developer gets that address only after the merge. The owner mentions
the developer in a note containing the merged commit and file digest.
The developer must read the same note before and after the first restart.
The message must name that issue, link to that note and agree with the
delivery record, including its payload digest.

After revocation the owner posts two more mentions, one on each side
of another restart. Check the three notes as owner, require 404 as the
former developer and verify that neither the queue nor the receiver
gained another message through shutdown. The report keeps the file
digest and request outcomes. Mail content and addresses stay private.

Repeat with a fresh output and `--fault wrong-mail`. The owner mentions
the valid baseline file while the release and hook point to the merged
file. Expect all four checkpoints and 17 mail requests followed by exit 1
at W10 `mail_to_package`. This local check excludes external SMTP delivery,
inbound mail and CE behavior.

## Publish the merge artifact as a local OCI image

Use the private [W08O tools and SHA-256 pins](oci_local.md). Add the following
arguments to the first command, optionally with `--mail`.

```sh
--publication --distribution "$TOOLS/docker-registry" --skopeo "$TOOLS/skopeo"
```

Both executables are required together. The developer pushes one inert
image to the private project's registry under the tag `merged`. Its single
layer contains the same bytes as the published package. Its configuration
names the merge commit. The image never runs. Distribution serves the same
private store in four fresh processes, one per callback checkpoint. Only
the loopback GitCrab issuer provides credentials. The owner reads the
manifest by tag and digest, checks complete blobs and ranges, pulls by
digest through a fresh Skopeo home and compares the project REST listing
and tag metadata. The repository ID and manifest digest must stay fixed.

A fresh developer grant must allow reads twice before removal. After removal
and again after another GitCrab restart, fresh grants must deny both reads
and upload initiation. The owner checks the original bytes after each pair
of denials. This leaves previously issued tokens untested.

With `--fault wrong-oci` the developer pushes a valid image of the baseline
file under the correct commit label. All four registry and publication
checkpoints should complete, followed by exit 1 at W08O `oci_to_package`.
The report retains status codes, digests, the synthetic repository ID and
phase outcomes. This local Distribution run gives no GitLab Registry,
deployment, CI or paired compatibility credit.

## Link the reviewed push job to the release

Use the same private fixture as above with a different fresh output per run.
Add `--publication --protocol-ci`, then repeat with `--fault wrong-ci`.
Both accept `--lfs`, `--mail` and the pinned Distribution and Skopeo pair.

Only this mode enables builds on the disposable project. Its contribution
includes a fixed inert job filtered to the issue branch. The normal mode
still requires zero pipelines and jobs. After the discussion, before merge,
the [W07R protocol client](runner_protocol.md) registers a project runner,
checks the pending push job and verifies its assignment against the exact
project, topic ref, commit, pipeline and job. It uploads a synthetic trace,
a ZIP containing the contributor's guide or LFS attachment, and a synthetic
success update. It never executes a script or follows assignment URLs.

Check all 38 coordinator operations. Before merge and at the four callback
checkpoints, the owner reads the successful pipeline, job, trace, ZIP and
member. The developer must get the same member three times, then 404 on
removal and again on restart. There must be exactly one pipeline and one
job through both restarts. The owner deletes the registration and checks
the project runner list. The report keeps selectors, statuses, source pins
and digests. Credentials, raw assignments and file contents stay private.

For the control, the job succeeds with the **base** guide. Its trace,
archive and five readbacks must still pass independently. The release
continues to serve the merged file. Expect exit 1 at W07R
`artifact_to_package` after all publication and callback checkpoints.
A matching run exits 0. A blocked lab exits 2. The protocol exercise gives
no Runner execution, paired CE, deployment or release credit.

## Follow the same merge in Chromium

Use the [journey browser prerequisites](journey_browser.md). Supply a private
F01 directory and the SHA-256 of its `scope.lock.json` recorded independently
at compilation. Keep the report outside that directory and both source trees.

```sh
python3 -B tests/compat/benchmark/contributor_hook.py \
  --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" \
  --ce-source "$CE" --publication --browser-scope "$SCOPE" \
  --scope-receipt "$SCOPE_RECEIPT" --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_contributor_browser
```

These options also work with the LFS, mail, registry and coordinator checks
above. The browser runs before each callback checkpoint because the first
delivery intentionally interrupts the server. Check 32 selectors on the same
topic, merge and file, from merge through reload, restart and access removal.
A successful response for an unrelated issue must fail the identity check.
Inspect `browser.different` even when another component reports a failure.
A browser difference alone exits 1 with owner T04. A missing phase, invalid
receipt or failed decoy control blocks the run. This local check contributes
zero paired results and leaves other clients, roles and states open.

## Recheck the contributor's LFS access after removal

Add `--lfs --publication --member-reads` to the basic callback run. For
each of the four callback checkpoints, keep the contributor's original
clone and verify its topic and pointer. A fetch can exit zero after the
developer loses access if the attachment is already in the local cache.
Keep that result as a separate control.

Before the callback can stop the application, request the LFS batch as
both the developer and owner. Fetch the same pointer with pinned Git LFS
using a new empty storage directory for every role and phase. Check the
local endpoint and reference directories before using the client. Before
removal both users must fetch exactly the published bytes. After removal
and after restart, require a hidden batch, a corresponding client refusal
and no stored object for the developer. The owner must still fetch exactly
one matching object. Never infer denial from a connection failure.

The checks in `member_reads` bind eight reads to the topic and
attachment. They add no separate REST or performance results. They cover
only this disposable project and the pinned client. Run
`python3 -B scripts/compat.py run compat.benchmark.test_contributor_access --timeout 90`
for the offline controls.

## Read the published contribution through GraphQL

Add `--graphql-scope "$scope" --scope-receipt "$receipt" --publication`
to the callback command. Use the same private F01 directory and independent
receipt as Chromium when combining both clients. Run the
[standalone GraphQL checks](journey_graphql.md) separately for comparison.

At each checkpoint the two users make the same six GraphQL requests
before the callback can stop the process. The driver checks the REST
project, target, unrelated issue, review, discussion, notes and topic,
then verifies the requests and compares the responses. After removal the
contributor still has a viewer identity but the project must be null.
The guide counts as one changed file. LFS adds a pointer and its tracking
rule. The coordinator adds the CI configuration.

Repeat with a new output path and `--fault wrong-graphql`. The developer
requests the unrelated issue once after reload. Expect exit 1 and
`W04` at `reloaded.developer.R00Project` with 23 of 24 matching GraphQL
reads. The callback and any browser visits still target the original
issue. Their observations stay separate. A missing phase or mismatched
scope blocks the run. There are no additional component votes, Apollo
state checks or paired results.

Run `python3 -B scripts/compat.py run compat.benchmark.test_contributor_graphql --timeout 90`
and `python3 -B scripts/compat.py run compat.benchmark.test_journey_graphql --timeout 90`.

## Retain the published package after removing the CI archive

On the disposable contributor lab only, extend the synthetic coordinator
handoff with `--artifact-lifecycle`. The control and comparison need fresh
output paths and separate databases. The driver creates both private
databases on successive invocations.

```bash
for control in none wrong-retained-file; do
  python3 -B tests/compat/benchmark/contributor_hook.py \
    --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" \
    --ce-source "$CE" --publication --protocol-ci --artifact-lifecycle \
    --out "$OUT_DIR/$control.json" --fault "$control"
done
python3 -B scripts/compat.py run compat.benchmark.test_contributor_artifacts --timeout 90
```

The original 38 coordinator steps and four publication checkpoints still
apply. Inspect the extra `artifact_lifecycle` section for these three stages.

* With the developer still a member, confirm a finite expiry. Anonymous
  and Developer attempts to delete the archive must return 401 and 403.
  The Developer keeps it. The job must lose its deadline and retain the
  original ZIP, its byte count and the trace.
* After removing membership and restarting, require 404 for attempts to
  keep or delete the archive as the former Developer. The owner confirms
  the kept archive, deletes it and checks the job, trace, package and
  release link. The archive, tree and individual file must all return 404.
* Restart again and repeat those three missing reads **before** the owner
  repeats the deletion. Check the original job, trace and publication
  again. The database must still contain exactly one job and one pipeline.
  A new Git clone and ref advertisement must agree on the main tip, tag,
  both merge parents, file contents and CI configuration. Read the tag,
  release, environment and deployment through four additional GETs. Require
  the release link to match its detail and the recorded merge SHA to agree
  with the tag, release, deployment and last deployment. Both deployment
  views must preserve the project-local IID and the owner's identity.
  Check the release author against the same owner seen before the job
  assignment and verify that the testing environment remains available.
  Pointing either
  deployment record at the source branch fails this check even when the
  source and merged trees contain identical bytes. The local API stores
  deployment metadata only.

For `none`, require exit 0. For `wrong-retained-file`, require exit 1 and
`W08` at `restarted.package`. The last GET deliberately reads the baseline
file in the same package and must still return 200. Its SHA-256 must differ
from the reviewed file. Use the fixed loopback paths only. The driver
compares the release link with the expected path without following it.

The CE job artifact request spec anchors the access and retention checks.
Repeated deletion and the exact local storage readbacks are diagnostic
expectations. No scheduled expiry, real Runner, release deployment or
paired CE result is implied.

## Reconcile the commit history, review and push pipeline

Enable `--commit-reads` with `--publication --protocol-ci`. Run each
control against a separate fresh lab. The same options work with mail,
OCI, GraphQL, LFS and the artifact lifecycle above.

```bash
for control in none wrong-commit; do
  python3 -B tests/compat/benchmark/contributor_hook.py \
    --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" \
    --ce-source "$CE" --publication --protocol-ci --commit-reads \
    --out "$OUT_DIR/commits-$control.json" --fault "$control"
done
python3 -B scripts/compat.py run compat.benchmark.test_contributor_commits --timeout 90
```

At the four callback checkpoints the owner and contributor each make
seven fresh GETs. The review must contain just the topic commit. Its
parent must be the initial commit. Compare the three commit details
against Git, including the ordered parents of the merge. Only the topic
has a successful push pipeline, with the ID seen by the coordinator,
project, SHA and branch. The other two details must explicitly return
null status and last pipeline. Look up merge requests for each commit.
The initial commit must have none. Both the topic and the merge must
identify precisely this merged review. Check the total for each list.
After revocation and again after restart all seven contributor requests
must return 404 with only a denial message. Owner reads must still work.

Inspect `commit_reads`. The control requires 56 observations and exit 0.
With `wrong-commit` one owner lookup after the final revocation restart
uses the actual initial commit instead of the topic. This GET must still
return 200 and a consistent empty page. The missing reverse link must
produce exit 1 at W03 `after_revoked.owner.topic_reviews` with 55 matches.
The independently observed Git, review, CI and publication checks still
run. The report retains selectors, symbols for commit roles, counts and
statuses. The pinned CE request examples cover individual fields. These
single-engine checks add no component or paired votes.
