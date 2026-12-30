# Synthetic tenants for paired REST checks

The offline command prints a versioned plan. Use a 32-bit unsigned integer for both seed
and shard. The same inputs reproduce synthetic names, issue titles, role expectations and
origin markers. Each profile or shard uses a different namespace. The plan includes the
pinned GitLab FOSS revision and a digest of the [E8 capacity baseline](../../../tools/e8/capacity-v1.json).

```sh
python3 -B tests/compat/benchmark/fixtures.py --profile populated --seed 35 --shard 0
python3 -B scripts/compat.py run compat.benchmark.test_fixtures --timeout 90
```

| Version 2 profile | New accounts | Groups | Projects | Issues | Nonempty pages at 20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| small | 6 | 4 | 4 | 1 | 1 |
| populated | 6 | 4 | 4 | 21 | 2 |
| capacity | 6 | 4 | 4 | 101 | 6 |

The tenant has a public root, an empty private subgroup and a private team nested under a
division. The four projects are public and internal projects under the root, a private team
project and its private fork under the owner's personal namespace. Issue titles include
Unicode.

## Issue identity and time

For each issue the owner checks the creation response, the paginated list and an
independent `GET /projects/:id/issues/:issue_iid`. All three must identify the same
open issue, project, author and title. Each project-local IID must be a unique
positive integer. The client bounds creation by the UTC interval of that issue's
POST, allowing five seconds of clock skew at each end. The initial `updated_at`
must fall between `created_at` and the upper bound, inclusive. The fixture
never edits these issues, so both instants must stay unchanged on each read,
including after a restore. Different UTC offsets can express the same instant.

The default list must run from newest to oldest, including across page boundaries.
Tied timestamps are allowed. The client checks the final empty page and compares
the order of logical issue aliases across installations. Checkpoint reads use the
original bindings. Only the live client checks the physical IDs, IIDs and timestamps.
Offline reports omit these values and cannot repeat the check.
See the pinned [list defaults](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/issues.rb#L107-110)
and [issue lookup](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/issues.rb#L337-340).

## Repository checks

The owner commits synthetic binary files to the private team project. The first three
commits create, delete and recreate `проверка.bin` with different bytes. The table counts
files at the final `main` tip of **each** repository. The historical file remains available
at the first commit and on `point-000`.

| Profile | Commits | Branches | Files at tip | Bytes per file at tip | Original bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| small | 3 | 2 | 3 | 1,024 | 1,024 |
| populated | 21 | 2 | 21 | 1,024 | 1,048,576 |
| capacity | 64 | 32 | 64 | 8,192 | 1,048,576 |

The [fork API](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/projects.rb#L655-720)
copies all branches. The client polls the new project up to 60 times with a one-second
delay between requests. It requires a finished import and the expected upstream ID and
path. The owner then creates `retired` in the source only. The Reporter must see that
branch in the source while the owner cannot see it in the fork. After deletion, branch
and file lookups by that ref must return 404.

The Reporter reads the source and the owner reads the fork. The outsider must receive
404 for a private file and the Reporter must receive 404 for the same path in the fork.
Both repositories must have the complete ordered history, exact parent links, branch
tips and final tree. For each file, the client validates the tree's blob ID against the
[file response](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/files.rb#L183-198),
checks its commit and last change, decodes the base64 data and compares the byte count
and SHA-256 with the independent plan. The original bytes must also match, and the path
must be absent at the second commit. The two installations can produce different commit
IDs. Cross-origin checks use the zero-based commit positions, titles and content hashes.

## Access matrix

Each actor reads every project. The following expected outcomes are hypotheses for the
provisioning checks. Validate them on both real products before counting coverage.

| Actor | Source of private team access | Private team | Internal | Public | Personal |
| --- | --- | ---: | ---: | ---: | ---: |
| Anonymous | None | 404 | 404 | 200 | 404 |
| Outsider | Temporary Guest grant revoked | 404 | 200 | 200 | 404 |
| Guest | Project 10 | 200 | 200 | 200 | 404 |
| Reporter | Project 20 | 200 | 200 | 200 | 404 |
| Developer | Team 30 | 200 | 200 | 200 | 404 |
| Maintainer | Project 40 | 200 | 200 | 200 | 404 |
| Owner | Group 50 | 200 | 200 | 200 | 200 |
| Administrator | Instance | 200 | 200 | 200 | 200 |

The client checks both direct and effective member lists, and verifies the outsider's
denial, successful read during the temporary grant and denial after revocation.
It evaluates all 32 project reads per origin after checking the seeded data. A status
mismatch reports the side, role, project alias and expected and actual HTTP status.
Even identical denials on both sides fail provisioning when the plan requires access.
The administrator has no project or group membership. The expected private reads come
from CE's [project policy](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/policies/project_policy.rb#L334-336)
and [administrator role](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/config/authz/roles/admin.yml#L2-6).

## Supervisor contract

The CLI has no network mode. A trusted supervisor can import `fixtures` and call
`provision(reference, candidate, seed=35, profile="small", shard=0)`. Each argument is
an `Origin(lease, verify, admin)` with a disposable administrator token held in memory.
A `Lease` binds a literal IPv4 loopback HTTP endpoint, administrator ID, owning run ID and
canonical database and repository store identities. The supervisor must derive them from
its own resources, isolate outbound traffic and disable delivery. Before each request,
`verify()` must independently re-read the current lease or abort. Returning a cached
object cannot prove ownership. The in-process tests simulate this interface.

The two installations must have empty project lists, different endpoints, independent
credentials and disjoint ownership and storage identities. The second origin must still
be empty after the first is seeded. The client creates users and projects in different orders,
checks that their physical IDs vary, and verifies distinct markers in each root description.
Each generated token must resolve to its intended synthetic identity. Measure the UTC
interval for each `POST /users` from dispatch after the lease check through receipt
of the response. The creation time read from `GET /user` must fall within that interval
with five seconds of tolerance on either side and match any timestamp supplied by
the creation response. For example, a creation time 20 seconds after the response
fails even if later provisioning takes 30 seconds.

Both origins share a ten-minute budget measured independently by the UTC clock
and a monotonic timer. Check both before and after each REST request and once
more after the final callback. A backwards UTC step blocks the run. Injected clocks
must return an aware datetime on every sample. Per-request timeouts still apply
while waiting for a response. These checks cover provisioning through the access
cycle. Checkpoint readbacks after provisioning have their own lifecycle.

Both sides use a single expiry two UTC calendar days after the start. Ordinary
provisioning can cross midnight with that fixed expiry.

On success the return value contains synthetic aliases, counts, plan and observation digests,
markers, expiry, the access matrix and counts of differing IDs. A complete matrix with any
status mismatch raises `AccessMismatch`, a `FixtureError` with `graph` and `access` attributes.
Use `access_differences(error.graph, error.access)` to identify every mismatch. Keep
this evidence private. The result excludes passwords, tokens, email addresses,
physical ID values, storage paths, file bodies and raw responses.
The offline `graph` retains `planned_only` even in the result. Only a successful `provision`
returns `repository_sha256`, the digest of the normalized, verified Git readback.
On failure discard both disposable installations through their owner. Retrying in the same
namespace is rejected. Never point the client at a shared installation.

## Local GitCrab diagnostic

On Linux with Python 3.11+, Git and PostgreSQL 17 tools on `PATH`, set `BIN` to a
reviewed `forge-server` executable and `DIGEST` to its expected SHA-256. Run as a
non-root user with room for two temporary PostgreSQL clusters. Keep the report
outside the checkout. Use a fresh directory for each run.

```sh
work=$(mktemp -d)
(
  umask 077
  test -n "$work" || exit 2
  rc=0
  python3 -B tests/compat/benchmark/fixtures_local.py \
    --binary "$BIN" --binary-sha256 "$DIGEST" --profile small --seed 35 \
    > "$work/access.json" || rc=$?
  test -s "$work/access.json" || exit 2
  sha256sum "$work/access.json" || exit 2
  exit "$rc"
)
```

The diagnostic accepts no server address or credentials. It starts two copies of that
binary with separate Unix-socket databases, repository directories and generated operator
tokens. It checks each database for existing projects independently of API visibility.
It runs the full provisioning checks, requires zero CI pipelines and jobs even on a
visibility mismatch and removes both temporary installations. Use the same command
with `populated` or `capacity` for larger fixtures.

A completed diagnostic emits one JSON object on stdout. Keep stderr separate. Format
version 1 stores 64 HTTP statuses in `access[side][role][project]`. The `differences`
list gives `side`, `role`, `project`, `status` and `expected` for each mismatch. Both
installations use GitCrab. All reports have `paired=false` and `behavioral_passes=0`.

* Exit 0 means `outcome=local_match`. Only this record includes Git readback digests.
* Exit 1 with `outcome=difference` blocks provisioning. Identical mismatches on both
  installations remain separate.
* A failed setup, lost lease, incomplete probe or failed teardown emits no JSON.
  Discard an empty file. Never interpret a missing report as a complete matrix.

## Check an instance administrator grant and revocation

Add `--admin-cycle` to capture and replay to require format version 2. This retains
the 64 reads above and adds 24 more. After the regular reads, each installation
creates two fresh accounts through the local CLI. The probe operator is separate
from the administrator used for setup. The probe outsider has never had the Guest
grant. Neither probe receives project or group membership.

| Phase | Operator on private and personal | Outsider on private and personal |
| --- | ---: | ---: |
| Before granting instance administration | 404 | 404 |
| Grant active | 200 | 404 |
| After revocation | 404 | 404 |

These expectations assume CE's [default instance setting](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L14655).
When the instance enables Admin Mode, the [base policy](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/policies/base_policy.rb#L10-19)
also requires the administrator to activate it. Confirm the setting in a paired lab.

Each phase checks both identities and their admin flags via `GET /user` with
unchanged credentials. The owner verifies the complete effective member lists
of both projects. The operator and outsider then read both projects by numeric ID.
The driver attempts revocation even if an active probe fails, provided it still
owns the installation. It discards the disposable installation on exit.

Use the prerequisites above. Keep the checksum independently for replay.

```sh
work=$(mktemp -d)
(
  umask 077
  test -n "$work" || exit 2
  rc=0
  python3 -B tests/compat/benchmark/fixtures_local.py --admin-cycle \
    --binary "$BIN" --binary-sha256 "$DIGEST" --profile small --seed 35 \
    > "$work/cycle.json" || rc=$?
  test -s "$work/cycle.json" || exit 2
  sha256sum "$work/cycle.json" || exit 2
  exit "$rc"
)
```

In `cycle[side][phase][role]`, each row includes `is_admin`, `member`, `private`
and `personal`. The latter two fields are HTTP statuses. Phases are `before`,
`granted` and `revoked`. Roles are `operator` and `outsider`. The original tenant
counts exclude these two additional accounts. Cycle differences include `phase`.

Exit 0 requires all 88 statuses to match. Exit 1 preserves all 88 observations
even when both installations deny the same administrator reads. Exit 2 with no
JSON means the lab could not establish a complete result, including a changed
identity, missing grant, failed revocation, altered membership or failed cleanup.
The extra probes earn zero CE votes.

## Check a shared project, blocked account and revoked link

Use `--share-cycle` for format 3. Run this separately from `--admin-cycle`.
It retains the 64 baseline reads and uses the existing outsider after the
temporary Guest membership has been removed. The owner gives the outsider
Developer (30) in the empty sibling group, then [shares the private team
project](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/projects.rb#L1039-1087)
with that group at Reporter (20). The administrator [blocks and unblocks
the outsider](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/users.rb#L1046-1104)
while the link remains active. The owner then revokes the link before
removing the group membership. The outsider uses one credential throughout.

| Phase | Account | Private project | Personal fork | Main branch | Effective project level |
| --- | ---: | ---: | ---: | ---: | ---: |
| before | 200 | 404 | 404 | 404 | 404, absent |
| shared | 200 | 200 | 404 | 200 | 20 |
| blocked | 403 | 403 | 403 | 403 | Unmeasured |
| restored | 200 | 200 | 404 | 200 | 20 |
| revoked | 200 | 404 | 404 | 404 | 404, absent |

These are local expectations. Account means the outsider's `GET /user`.
The administrator independently reads the account state. The owner checks
the project link, direct members and fork members in every phase. With an
active account the owner also checks the sibling membership and probes
`members/all/:id`. Both membership probes are omitted while blocked.
Successful branch reads must identify the seeded tip of `main` and report
`can_push=false`. The client does not push. The final group membership
removal must be observable. All writes stay in the disposable installations.

```sh
work=$(mktemp -d)
(
  umask 077
  test -n "$work" || exit 2
  rc=0
  python3 -B tests/compat/benchmark/fixtures_local.py --share-cycle \
    --binary "$BIN" --binary-sha256 "$DIGEST" --profile small --seed 35 \
    > "$work/share.json" || rc=$?
  test -s "$work/share.json" || exit 2
  sha256sum "$work/share.json" || exit 2
  exit "$rc"
)
```

Inspect `share_cycle[side][phase]`. Exit 0 requires the baseline and both
cycles to match. Exit 1 preserves all phases and the original differences.
Each extra difference identifies the side, phase, role, probe, expected and
observed value. Exit 2 with no capture means the setup, identity, response
shape or cleanup could not be verified. For offline replay set `RECEIPT`
to the independently retained checksum of this capture.

```sh
python3 -B tests/compat/benchmark/fixtures_local.py --share-cycle \
  --verify "$work/share.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile small --seed 35
```

## Check a direct grant across the UTC expiry boundary

Use format 4 separately from the share and administrator cycles. The outsider
first has no membership. The owner grants Reporter until two days after the
fixture date, edits the expiry to the current UTC day, grants Reporter again
and revokes it. GitCrab treats the current date as expired. The diagnostic
uses only the membership API. It does not adjust clocks or edit database rows
directly. The same provisioning clock must still show the starting UTC date
at every sample from the first expiry check through completion. A rollover
stops further requests and the supervisor discards both disposable installations.
Non-null expiry dates in direct and effective member records must be canonical
`YYYY-MM-DD` dates. A value such as `2027-1-2` invalidates the run before
conversion to relative days.

On each of the five steps, check the actor identity, the direct and effective
roster entries, the private project, its private fork and the main branch.
A visible branch must have the expected tip and exclude push permission.
Only the two active steps allow reading the private project. The fork stays
private throughout. Capture expiry relative to the fixture date in days.
Never include actual account IDs, dates or tokens in the report.

```sh
(
  umask 077
  set -C
  test -n "$work" || exit 2
  rc=0
  python3 -B tests/compat/benchmark/fixtures_local.py --expiry-cycle \
    --binary "$BIN" --binary-sha256 "$DIGEST" --profile small --seed 35 \
    > "$work/expiry.json" || rc=$?
  test -s "$work/expiry.json" || exit 2
  sha256sum "$work/expiry.json" || exit 2
  exit "$rc"
)
```

Inspect `expiry_cycle[side][phase]` and retain the checksum for offline replay.
Baseline differences remain visible even when all ten steps match. The same
exit codes apply as for the share cycle. This checks local grant semantics
at the UTC boundary. Scheduled deletion and paired CE behavior remain open.

```sh
python3 -B tests/compat/benchmark/fixtures_local.py --expiry-cycle \
  --verify "$work/expiry.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile small --seed 35
```

## Replay the access decision

Retain the printed file checksum independently as `RECEIPT`. Supply the original
binary digest, profile, seed and shard. Verification runs offline without a server
binary or a database.

```sh
python3 -B tests/compat/benchmark/fixtures_local.py \
  --verify "$work/access.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile small --seed 35
```

For the grant check, set `RECEIPT` to the checksum of `cycle.json` and run

```sh
python3 -B tests/compat/benchmark/fixtures_local.py --admin-cycle \
  --verify "$work/cycle.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile small --seed 35
```

The verifier reconstructs the plan and all expected project statuses. It rejects
missing roles, changed labels, malformed statuses and contradictory outcomes.
Exit 0 confirms a local match. Exit 1 reproduces a difference. Exit 2 indicates
invalid evidence or a setup error. Replay checks the structure of the success
metadata. It cannot authenticate the original capture or recover project content
from its digests.

## Evidence boundary

Offline tests provision two in-memory HTTP fixtures with seeds 35, 35 and 36 for every
profile. They reject altered credentials, missing grants, lost revocation, clock drift,
changed stores, stalled or misdirected forks, shared refs, incorrect parents, stale files
and identical content corruption on both sides. These controls test the client.

Paired CE and GitCrab runs still need the [lab supervisor](lab.md) to supply verified
leases. The share cycle checks project links to a sibling group on GitCrab only.
Paired runs for shared access, blocking, expiry, group invitations, bots,
service identities and checkpoint restore remain pending. The capacity profile
supplies no performance evidence.

## Repeat local content and access checks

Use a private working directory and a trusted GitCrab binary on a machine
with the [local diagnostic prerequisites](#local-gitcrab-diagnostic).
Run each profile independently. A series provisions seeds 35, 35 and 36 on
three fresh pairs of the same GitCrab binary. The driver rechecks the binary
digest before each attempt. It checks PostgreSQL system identifiers before
tenant writes and again after the readback, retaining only digests. A reused
cluster blocks the series.

```bash
umask 077
tool=tests/compat/benchmark/fixtures_repeat.py
python3 -B "$tool" --binary "$BIN" --binary-sha256 "$DIGEST" \
  --profile populated --shard 0 > "$work/repeated.json"
```

Retain the original report checksum separately. Replay the captured decision
offline with the same profile, shard and binary digest.

```bash
python3 -B "$tool" --verify "$work/repeated.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile populated --shard 0
python3 -B scripts/compat.py run compat.benchmark.test_fixtures_repeat --timeout 90
```

Each attempt reads the namespaces, grants, issue pages and both repositories
again after the role probes. The report retains the order of synthetic issue
indices, content digests and role statuses. Replay reconstructs expected
titles, branch tips and file digests from the plan. Equal corruption on both
sides still fails verification. Seed 35 must repeat the same content, order
and access statuses. Seed 36 must change both issue and repository digests.

Both commands return 1 on observed differences, including a consistently
wrong access decision, and 2 on invalid evidence or setup failure. Exit 0
means the local controls matched. A receipt cannot authenticate the capture.
This series does not restore shards or compare the candidate with CE.

## Project and group bot access

Use `--bot-cycle` on both the capture and replay commands for the local
diagnostic. Format 5 keeps all 64 ordinary project reads. On each fresh
GitCrab installation, the owner issues separate Reporter credentials with
only `read_api` on the private project and its team. Each expires two UTC
dates after the run begins. The operator verifies the resource, identity,
scope, expiry and access level by reading the grant again. A reused
credential, switched identity or unexpected secret in the grant readback
blocks the run. The supervisor discards both installations on exit.

Each bot performs the following reads. Rotation must keep the bot identity
and change both the credential and its ID. The owner revokes the replacement
before the final phase.

| Credential | Current user | Private project | Personal fork | Main branch |
| --- | --- | --- | --- | --- |
| Issued or rotated | Bot, 200 | 200 | 404 | 200, expected tip, cannot push |
| Replaced or revoked | 401 | 401 | 401 | 401 |

Inspect `bot_cycle[side][project or group][phase]`. The four phases are
`issued`, `replaced`, `rotated` and `revoked`. The 64 extra reads retain
HTTP statuses and push permission only. Any access difference still
blocks the fixture, including an unrelated administrator mismatch.
Replay requires the original receipt and the same binary digest, seed,
shard and profile. Neither operation grants CE credit.

See CE 19.6.2 `lib/api/resource_access_tokens.rb:16-17,87,137,156-174`
and `lib/api/entities/resource_access_token.rb:7-33`. For dedicated service
accounts, see [instance service accounts](#instance-service-accounts).

```bash
python3 -B scripts/compat.py run compat.benchmark.test_fixtures_bot --timeout 90
```

## Reset one candidate shard on a private lab host

Use the same disposable Linux, PostgreSQL 17 and Git prerequisites as the
[repeat series](#repeat-local-content-and-access-checks). Reserve space for five
clusters, a custom database dump and two additional repository copies.
Use a short private TMPDIR and unset BASE_URL, DATABASE_URL and FORGE_REPOS.
The command accepts a binary and its independently known SHA-256. It has
no external server, backup or restore-target option.

```bash
umask 077
tool=tests/compat/benchmark/fixtures_restore.py
python3 -B "$tool" --binary "$BIN" --binary-sha256 "$DIGEST" \
  --profile small --seed 35 > "$work/restore.json"
python3 -B scripts/compat.py run compat.benchmark.test_fixtures_restore --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_fixtures_restore_git --timeout 90
```

Two independent GitCrab installations per shard exercise synthetic
reference and candidate roles. After provisioning both shards the driver
stops the candidate application on shard 0. It checks the original
cluster and repository identities and the absence of other database
clients. It keeps a database dump and a separate copy of repository
files under private temporary storage. The receipt stays in memory.

The [D01](snapshot.md) isolation checks require a fresh archive with
exactly the dump and repository tree. Reject symbolic links, shared
file inodes, nonempty Git `objects/info/alternates` or `http-alternates`
and a redirected Git common directory. Apply these checks to the
source, backup and restored repository files. A matching content hash
can conceal a hard link. Even `git fsck --full --strict` can succeed
by reading a missing commit from the original object pool.

After restart the owner creates an issue and a branch. Revoke the
Reporter's direct project grant, then the Developer's inherited team
grant. Read the original membership, effective project level, issue,
branch tip and push permission after each change. Require owner reads
to prove the objects still exist when access is denied. Check the
other three graphs before proceeding.

Stop the application. Using the disposable source cluster's `template1`
connection, require zero other clients in `postgres` and disable new
connections there. Move the original repository directory out of its
serving path. Before restoring and after the receiver restart, require
the same source system identifier, zero clients, a fresh connection
refused specifically by the database gate, the original directory
identity in its parked location and an absent serving path. Keep both
addresses unavailable throughout the receiver exercise. Ordinary
exceptions and interrupts unwind both changes without overwriting a
replacement directory. Host loss or SIGKILL still requires operator review.

Load the checkpoint into a fifth, empty installation. The owner, Reporter and Developer must all see the
post-checkpoint objects as absent. Recheck users, issue pages, direct and
inherited access, commit history, file bytes and the fork. Only the
target database identifier may change.

For every shard sample and all six access phases, the owner lists groups and
projects and opens each by its original ID. Match exactly four groups and
four projects in each installation, independent of list order. Check names,
paths, visibility, group parent IDs and project namespaces against the seeded
graph. Resolve the owner's personal namespace separately from the user ID.
The personal project must still be a finished fork of the private team
project, and the source's fork list must contain exactly that project.
Identical Git contents alone cannot establish these links.

The administrator and outsider keep their original grants throughout the
reset. Each shard sample checks their four numeric project reads against
the same projects addressed by URL-encoded full path. In all six access
phases, repeat both lookups against the target's pre-mutation statuses
before any Git probes. A transient change blocks the run even if a later
restart would undo it. A successful lookup must identify the original
project, path and visibility. The administrator's user ID must be a
positive integer distinct from every fixture user ID.

These live checks distinguish a change during recovery from a difference
already present at setup. A consistent administrator denial still counts
as a difference against the access matrix. The report retains the numeric
statuses. Replay cannot repeat the extra lookups.

Only the private team project may contain issues. At each sample and
access phase, the owner lists issues in the public project, the internal
project and the personal fork with `scope=all&state=all&per_page=1`.
Each list must be empty. A closed issue or a copy of the marker in
another project blocks the run even when the private project still has
the expected issue count. These live checks add no issue data to the
report. Offline replay cannot repeat them.

At the same checkpoints, the owner reads each project's default branch,
`empty_repo`, branch list and tag list. The public and internal repositories
must stay empty. The private project and its personal fork must keep all
seeded tips with only `main` marked as the default branch. No project may
have tags. Check each branch name and commit ID once, regardless of list
order. A full 100-row page would leave completeness uncertain and blocks
the run. The largest current profile needs at most 35 branches per project.

Only the private project may add its own checkpoint marker and the exact
Developer branches already accepted on that copy during `--git-cycle`.
These REST checks run even without the optional Git writes. They catch a
new commit in an empty sibling project and a changed fork default even
when the marker and both original branch tips are still readable.
Branch IDs and raw lists remain private. Offline verification cannot repeat
these reads or establish that an older capture performed them.

Write a different issue and branch in the restored installation. Restart
it, then reopen the original separately. Each owner must see only its own
branch and the expected issue title, even if both databases allocated the
same issue IID. Recheck unaffected shards and the checkpoint bytes.

Each copy keeps its own marker alongside the original issues. Validate
the new issue against the owner's POST and its request time window. At
all six phases, including both restarts, the owner reads every issue
page through the first empty page and checks each detail against the
creation response. Verify ID, IID, project, author, title, open state,
creation and update times. A change to an older issue's update time
blocks the run even when the marker and Git history still match.
These live checks precede any optional Git writes in that phase. Offline
replay cannot repeat the issue reads or recover individual timestamps.

The private version 6 report binds six access observations to the two
cluster identities. Its `source_isolation` record contains the two
checks of the stopped source. It stores no credentials, account IDs or
raw responses. The namespace ID contributes only to the alias digest.
Offline replay verifies the record against the source identity. It cannot
repeat the live graph reads, authenticate the worker or prove separate
physical disks.

For every shard sample, before creating either marker and at all six
phases, the owner reads direct and effective member lists for all four
groups and all four projects. This includes both restarts and precedes
each optional Git write. Match each member's numeric ID and username to
the original local actor. A repeated, unknown or expiring grant blocks
the check. For the private team project the report retains role aliases
and access levels. Guest (10) and Maintainer (40) must remain direct
members, Owner (50) must remain effective, and the revoked outsider must
stay absent. Reporter (20) and Developer (30) follow the transitions below.

On these GitCrab fixtures each group and the personal fork have a direct
Owner. Only the team also has a Developer while the inherited grant is
active. The public and internal projects have no direct members and
inherit only the Owner. For example, granting the outsider Developer on
the public project would leave its GET status at 200. The membership
check must still block the run on any shard. The extra lists are checked
live and stay out of the offline report.

The Maintainer also reads each issue and branch using its own credential.
The branch must advertise push access. For example, downgrading Maintainer
to Reporter after restarting the restored copy can leave project reads at
HTTP 200 while removing push access. This blocks the run even if the two
actors undergoing the planned revocations still have the expected rights.

| Phase | Reporter | Developer |
| --- | --- | --- |
| Original write | Read | Read and push |
| Direct grant removed | Hidden | Read and push |
| Both grants removed | Hidden | Hidden |
| Restored write and subsequent restart | Read | Read and push |
| Original restart | Hidden | Hidden |

Format 6 records the branch API's `can_push` value. For actual Git HTTP
operations add `--git-cycle` to **both** commands, including verification.
This requires a format 7 report. Retain formats 2–5 as historical evidence.
They lack the isolation checks. Collect a new report before claiming
an independent restore. All five installations are discarded after the run.

For each of the six phases the Reporter and Developer fetch the marker
and prior writes into separate empty repositories. A hidden fetch must
leave no Git objects. Each actor attempts a new branch from the original
main tip even after losing read access, as a user retaining a local copy
could. A Reporter with access must receive HTTP 403 for a push. Both
operations must hide the repository after revocation.

The owner checks every private and fork head before the first push and
after each attempt. A separate fetch checks parents, the recreated binary
file on the marker and a unique binary payload for each accepted write.
The restored copy must start without the two original writes. After the
restarts the original and restored installations must each retain only
their own two new Developer branches alongside the original heads and
their own marker. The report retains outcomes and content digests.
It excludes the local repositories, credentials, raw Git output and
commit IDs.

Keep the report checksum independently. To recheck comparisons and
role differences offline, supply the same profile, seed and binary digest.

```bash
python3 -B "$tool" --verify "$work/restore.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile small --seed 35
```

Exit 0 means the local controls and access matrix matched. Exit 1 retains
access differences even when the reset preserved them exactly. Exit 2
means the run was blocked, including failed identity or isolation checks.
Replay does not recapture the services. This local diagnostic provides no
CE, live shared-volume, production recovery or performance evidence.

## Separate group invitations from direct project shares

Use `--group-share-cycle` in both the local provisioning command and the
offline verification command. Format 6 retains all 64 base project reads
and adds `group_share_cycle` for both local GitCrab installations. This
cycle uses the existing private team and its private sibling under the
root. The outsider receives Developer in the sibling. The team invites
that group with Reporter as the maximum role. The owner checks the group
detail, invited groups and received invitations in both directions. A
direct project share or direct team grant would invalidate this fixture.

| Phase | Sibling membership | Invitation | Expected effective project role |
| --- | --- | --- | --- |
| before | Developer | Absent | None |
| shared | Developer | Reporter | Reporter |
| detached | Removed | Reporter | None |
| restored | Developer | Reporter | Reporter |
| revoked | Developer | Absent | None |

The outsider cannot remove the invitation. Read the team and its access
level, private project, personal fork and main branch with the same token
in each phase. As owner, read the effective project membership by user
ID. When both grants exist, the outsider sees the same main tip without
push permission. Losing either grant must remove visibility. The personal
fork stays private throughout. Remove the remaining membership on exit.

The source endpoints are in CE 19.6.2 `lib/api/groups.rb` at lines 546,
572 and 819 onward. Expected access remains a hypothesis until measured
on a live CE origin. A discrepancy on both local installations still
counts twice. An invalid grant, wrong group or stale report blocks replay.

## Instance service accounts

Use `--service-cycle` on both the local capture and its replay. Format 7
preserves the ordinary 64 reads, then checks the instance directory on
each disposable installation. Anonymous, project owner and instance admin
reads should return 401, 403 and 200 respectively. Create one synthetic
account as admin, omitting the external flag. A response other than 201
records a difference and skips all dependent operations on that side.
Never substitute an ordinary user or a project token.

Verify the new ID, username and default external status in the directory.
Use a fresh `read_api` credential with the same bounded expiry as the
other identities. Only the owner grants and removes Reporter access.

| Phase | Current user | Private project | Private fork | Internal project |
| --- | ---: | ---: | ---: | ---: |
| Before membership | 200 | 404 | 404 | 404 |
| Direct Reporter | 200 | 200 | 404 | 404 |
| Membership removed | 200 | 404 | 404 | 404 |
| Credential revoked | 401 | 401 | 401 | 401 |

The private report records statuses, never identifiers or tokens. The
supervisor discards the installations and accounts. A failure to verify
identity, issue an independent token or clean up blocks the run.
Do not count the skipped phases as measurements.

These expectations use CE 19.6.2 `lib/api/service_accounts.rb` lines
7–90, `app/services/users/service_accounts/create_service.rb`,
`lib/authn/service_accounts.rb` (free instance limit), `lib/api/users.rb`
lines 1345–1399 and `lib/api/personal_access_tokens.rb` lines 108–124.
They still require a paired run. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_fixtures_service --timeout 90`.

## Overlapping direct and inherited membership

Run `fixtures_local.py` with `--overlap-cycle` and the binary, profile,
seed and private output options above. Use the same flag with `--verify`
and the independently recorded `--sha256` for replay. This cycle uses
format 8. Check both GitCrab instances independently. The base access
matrix still determines the outcome alongside the cycle.

Give the outsider Reporter on the private project, then Developer on
its team. Remove the team membership with `skip_subresources=true` and
check that Reporter remains. Promote the project grant to Maintainer,
add the weaker team grant, then remove only the direct grant. Verify
Developer remains before revoking team access. Recreate both original
grants and remove the team membership with the CE default. This last
operation must remove the direct grant as well. See CE 19.6.2
`lib/api/members.rb:209-227`.

At each of the ten phases verify both explicit grants, the effective
member and member list, the private project and the separate personal
fork. Check the tip and protection flags of both `main` and `point-000`.
Expect Developer to have push permission on the unprotected point.
The protected default branch requires Maintainer. These are branch API
observations. No push is attempted. A missing grant blocks setup and a
different effective permission remains a difference in the report.
No paired CE result follows from this local run.

## Verify REST branch changes under overlapping grants

Use `--branch-cycle` for format 9. It includes all ten phases and reads
of format 8 plus two branch mutations per phase and installation. This
diagnostic needs the same disposable local installations. Keep the report
private and pin its checksum independently before replay.

```sh
umask 077
work=$(mktemp -d) || exit 2
rc=0
python3 -B tests/compat/benchmark/fixtures_local.py --branch-cycle \
  --binary "$BIN" --binary-sha256 "$DIGEST" --profile small --seed 35 \
  > "$work/branches.json" || rc=$?
test "$rc" -le 1 && test -s "$work/branches.json" || exit 2
sha256sum "$work/branches.json"
```

Set `RECEIPT` to the SHA-256 retained at capture. Replay the same
profile against the recorded executable digest.

```sh
python3 -B tests/compat/benchmark/fixtures_local.py --branch-cycle \
  --verify "$work/branches.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$DIGEST" --profile small --seed 35
```

Each `overlap_cycle[side][phase]` row records the actor's POST and DELETE
statuses alongside the owner's independent GET after each request.

| Effective access | `create` | `after_create` | `delete` | `after_delete` |
| --- | ---: | ---: | ---: | ---: |
| No grant | 404 | 404 | 404 | 200 |
| Reporter | 403 | 404 | 403 | 200 |
| Developer or Maintainer | 201 | 200 | 204 | 404 |

The probe starts with a unique, absent branch name for the phase. It
targets the first commit in the private project. When creation leaves no
branch, the owner creates it and checks the tip before the deletion
attempt. A 404 on DELETE must refer to an existing branch hidden from
the actor. The owner checks that any remaining ref is unprotected and
still points to the chosen commit, then removes it and verifies absence.
The personal fork must never gain this ref. See CE 19.6.2
`lib/api/branches.rb:230-265` and `lib/api/helpers.rb:470-472`.

Exit 1 retains differences, including the base administrator results
and any change hidden behind a denied response. Exit 2 rejects incomplete
controls or an inconsistent replay. Format 8 cannot substitute for these
writes. This checks REST operations on disposable unprotected refs. Git
transport, protected writes and paired CE behavior require separate runs.

Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_fixtures_overlap --timeout 90`.

## Push temporary branches under overlapping grants

Use `--push-cycle` for format 10. Run the two commands in the
[REST branch diagnostic](#verify-rest-branch-changes-under-overlapping-grants)
with `--push-cycle` in place of `--branch-cycle` and a fresh output directory.
Use the same mode for capture and verification. Retain the report digest
independently. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_fixtures_push --timeout 90`.

The cycle keeps all ten membership phases, REST writes, owner reads and
base access checks from format 9. In each phase the outsider also uses
Git over HTTP to push a fresh synthetic commit to an unprotected temporary
branch in the private project. The same actor pushes a second commit to
the same branch name in the personal fork. The owner compares the complete
branch list and exact tips from `git ls-remote` before and after each push,
removes any created probe branches and checks the original tips again.

| Effective access | `git_push` | `git_ref` | `fork_push` | `fork_ref` |
| --- | --- | --- | --- | --- |
| No grant | hidden | false | hidden | false |
| Reporter | forbidden | false | hidden | false |
| Developer or Maintainer | created | true | hidden | false |

`created` requires a successful Git porcelain response for the exact new
ref. An up-to-date ref cannot qualify. The two denial labels require Git
to report the expected repository as missing or forbidden. Transport
errors, unexpected refs, changed leases and incomplete cleanup block the
run with exit 2. A successful response without a matching ref or a denied
push that changes the ref counts as a difference, with exit 1.

Only the leased loopback endpoints are eligible. Each phase has a fresh
Git home. Redirects are disabled and only the network commands receive
process-local HTTP credentials. The report retains the four observations per phase without
URLs, credentials, command output or Git object IDs. These controls do
not exercise protected writes or establish paired CE compatibility.

## Compare fast-forwards before and after a grant changes

Use `--protected-cycle` for format 11. Run the two commands in the
[REST branch diagnostic](#verify-rest-branch-changes-under-overlapping-grants)
with this flag in place of `--branch-cycle`, using a fresh private output.
Retain the binary and report digests independently. Run the offline
controls with
`python3 -B scripts/compat.py run compat.benchmark.test_fixtures_protected --timeout 120`.

The test keeps the ten membership transitions and REST checks from
format 9. On each installation the owner creates two temporary branches
at the original `point-000` commit. The owner protects only `f04-guard`,
requiring Maintainer for writes and merges with force pushes disabled.
The other branch, `f04-control`, stays unprotected. Both branches persist
through promotion, loss of a direct grant, revocation and cascading removal.

At each phase the outsider reads both branches and attempts a single
fast-forward on each. Each candidate is a new child of the last observed
tip. A denied commit cannot enter the next update's history. Compare the
branch API's `can_push` with the Git result and the independently observed
change to the ref.

| Effective access | `control_push` | `protected_push` | Expected effect |
| --- | --- | --- | --- |
| No grant | hidden | hidden | Neither moves |
| Reporter | forbidden | forbidden | Neither moves |
| Developer | forward | protected | Only the control moves |
| Maintainer | forward | forward | Both move |

A protected rejection requires the exact target in Git's porcelain
response and the branch policy reason from the server. An unrelated hook
failure, an up-to-date result or a transport error blocks the run. The
owner verifies the full branch set and exact tips in both repositories
with `git ls-remote` and reads the affected private branch via REST after
each push. A denial with a changed ref or a reported success without the
intended update is a difference. The report retains the two read statuses,
permissions, outcomes and movement flags for each phase.

The owner checks the rule again, removes it and both temporary branches,
and verifies the original private and fork heads. The test never writes to
`main`, changes its protection, requests a forced update or pushes to the
fork. The separate [format 10](#push-temporary-branches-under-overlapping-grants)
tests branch creation in both repositories. These local runs do not
establish paired CE behavior.
