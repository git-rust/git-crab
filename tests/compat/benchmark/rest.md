# REST v4 registration and the T02 branch and commit contracts

The [register](rest.py) reconciles all 1,544 exact method and template IDs with
the CE 19.6.2 route capture, an [F01 lock](inventory.md), the pinned E8 export,
the DB Swap case map and the Rust routes at the lock's GitCrab commit. The CE
source pin is `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Read all inputs
from local files or Git objects. No service is contacted. The
[registration export procedure](../README.md#rest-routes) uses
`tools/ce/api/ce_routes.rb` from the pinned
[compatibility helpers](https://github.com/git-rust/git-crab-compat/blob/e8a5aad39cfd9b90ae951d9daa8569bb7de272bd/api/ce_routes.rb).
The offline register checks the exported fixture checksum and reads CE
sources and schemas directly from the pinned FOSS commit.

## Build the register

Use a private working directory outside the checkouts. Supply the F01 lock
directory, the original E8 TSV and the pinned FOSS checkout. The GitCrab object
database must contain the lock's commit. Run from the repository root.

```bash
export GIT_NO_LAZY_FETCH=1
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_rest
python3 -B "$b/rest.py" --scope "$scope" --ce-source "$ce" --e8 "$e8" --out "$work/register"
```

* `rest.jsonl` retains parameter names, wildcard names, optional path forms,
  normalized DB Swap keys, the CE mount blob, CE OpenAPI, documentation and
  request spec references where located, E8 intent and static Rust dispatch
  hints. A dispatcher can still reject the operation. Missing static hits
  need live investigation. CE registration originates in the pinned capture,
  without reloading Rails. The adapter checks both mounts and ten Ruby
  declarations for the repository reads below.
* `review.jsonl` proposes ten F01 mappings. `profile.json` describes their 30
  role cases. Review each mapping and merge it once with other F01 reviews by
  exact key. Resolve duplicate proposals such as the W03 branch detail
  contract before compiling. This profile requires all ten exact bindings.
  A previous branch-only lock or receipt cannot supply the new observations.
  Keep the existing lock and recompile from a clean candidate checkout.
  An incomplete F01 lock exits 1 with blockers.
* `status.json` lists the unassigned and uncovered IDs for this adapter in each
  phase. E8 registration and the legacy DB Swap map give no execution credit.
  Even a complete diagnostic slice records zero global behavioral passes.

```bash
python3 -B "$b/inventory.py" --ce-source "$ce" --e8 "$e8" \
    --reviews "$work/register/review.jsonl" --out "$work/reviewed"
```

## Run the read-only slice

The [repository adapter](rest_branches.py) needs an isolated A pair, private
project `swap-lab/sample`, default branch `main` and exactly one other branch
`zulu`. Both point at the same known, empty root commit. Use no tags, comments,
pipelines or merge requests. Keep merge requests and the repository enabled.
Use Reporter, authenticated nonmember and anonymous sessions.
Set `use_new_branches_finder_api` and
`branch_list_keyset_pagination` off and `only_positive_pagination_values` on.
Confirm these preconditions independently on both instances before recording
`fixture_ok`. Let the owning lab remove its disposable data. This adapter
creates no project, identity, token or repository.

The lab calls `rest.capture(reviewed_directory, run, request, bundle_directory)`.
Use `pathlib.Path` arguments, a fresh destination and [F02 run metadata](ledger.md)
bound to the new scope, fixture, configuration and exact profile. Keep the
returned receipt independently. The trusted callback
`request(side, role, relative_target, method)` performs one GET or HEAD against
the selected disposable loopback origin with redirects disabled. Keep
credentials inside the transport. Return an [F05 observation](oracle.md) with
the actual `method`, relative target in `request`, status, parsed JSON, contract
headers, transport and setup flags, and observed effects. An empty HEAD
response has a null body.
Include Content-Type, Link, X-Page, X-Per-Page, X-Prev-Page, X-Next-Page,
X-Total, X-Total-Pages and any Location when present. Preserve missing headers,
repeated values, nulls and real HTTP errors. Exclude secrets, Date and request
IDs. Do not invent a successful response on transport errors. Raise
`OSError` for connectivity failures.

The [request plan](rest_requests.py) sends 52 requests per side, 32 for the
Reporter and ten for each denied session. All project paths use the escaped
namespace. Each denied GET must return the private project 404 envelope.
HEAD compares the status and absence of a client-visible response body.

| Route under `/projects/:id/repository` | Reporter controls |
| --- | --- |
| GET `branches` | Two pages, search for the second branch, empty search result, zero page and malformed page size |
| GET and HEAD `branches/:branch` | Both names, missing name, malformed ref on GET, 204 on successful HEAD |
| GET `commits` | One full offset page, empty continuation and a page size of 100 |
| GET `commits/:sha` | Default zero statistics, omitted statistics through the other branch, stable positive project ID, null pipeline and status |
| GET `commits/:sha/refs` | Both pages of branches, empty tag filter |
| GET `commits/:sha/sequence` | Count one with default and first-parent traversal |
| GET `commits/:sha/diff`, `comments`, `merge_requests` | Empty lists with pagination headers |

The six individual commit routes also check an unknown ref. The comparator
checks link origins, target paths, filter retention and page identities.
Commits and refs omit both totals and the last link. A full commit page
advertises one more page even at the end of history. Replay rechecks six
compiled CE schemas against their Git blobs. Only the null pipeline variant
of commit detail is supported. Preserve the full commit object in private
evidence. The driver records the five other legs as blocked. Only one
attempt is supported.

```bash
python3 -B "$b/rest.py" --scope "$work/reviewed" --ce-source "$ce" --e8 "$e8" \
    --bundle "$bundle" --receipt "$receipt" --commit "$commit" \
    --reference-origin "$reference" --candidate-origin "$candidate" --out "$work/replay"
```

Exit 0 means the register was built or every role in the requested A slice
matched. Exit 1 preserves an unsuccessful slice, including invalid controls
and lab errors. Exit 2 reports unavailable or inconsistent inputs. Inspect the
case states before attributing a discrepancy. One differing role leaves its
route uncovered and keeps independent routes visible. Even a full match here
leaves 1,534 routes outside this adapter and all transfer legs unverified.
The [offline controls](test_rest.py) inject a transport,
tamper with one role, mutate a field, drop a filter and reject bad schemas.
They do not demonstrate live parity.

## CE evidence and boundaries

* [Branches registration](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/branches.rb#L53-106)
* [Offset request examples](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L53-97)
* [Validation examples](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L255-277)
* [Escaped path and anonymous denial](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L385-409)
* [Pagination headers](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/pagination/offset_header_builder.rb#L20-73)
* [Schema root](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/fixtures/api/schemas/public_api/v4/branches.json)
* [Branch GET and HEAD checks](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L697-738)
* [Commit offset continuation](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/commits.rb#L353-359)
* [Reference filters and omitted totals](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/commits_spec.rb#L2970-3075)
* [Commit detail](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/commits_spec.rb#L3105-3127)
* [Commit subresources](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/commits.rb#L454-535)
* [Merge requests for a commit](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/commits.rb#L811-825)

## Focused HTTP client

[rest_client.pair](rest_client.py) supplies the GET and HEAD callback for the lab.
Inside the owning F03 supervisor, pass dictionaries keyed by `reference` and
`candidate`. An origin has an immutable F04-style lease with `base`, `owner`,
`database` and `repositories`, and an independent `verify()` method checking
the running process or container and resources. Credentials stay in memory
under `reporter`, `outsider` and `anonymous` (empty). A trusted
`observe(side, role)` returns a boolean fixture check and the cumulative
effects list. Never replace the observer with a constant on a live run.

```python
request = rest_client.pair(origins, credentials, observe)
receipt = rest.capture(reviewed_directory, run, request, bundle_directory)
```

The transport rechecks the lease before each request. It uses direct HTTP
on a checked IPv4 loopback port and accepts only the planned role targets.
The supervisor still owns boot, provisioning, observation and teardown.

## GitCrab only

The [local diagnostic](rest_local.py) creates a temporary PostgreSQL 17
cluster over a Unix socket and starts a loopback GitCrab twice. It uses
synthetic accounts and a private repository. It pushes both branches over
Git HTTP and checks their exact heads and membership before and after each
read batch. A restart reuses the same PostgreSQL, repository and port. The
second run opens fresh connections. It compares all 55 status, selected
header and parsed body observations with the first batch. No capture is
promoted to a CE control.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_rest_client
python3 -B tests/compat/benchmark/rest_local.py --ce-source "$ce" \
    --binary "$bin" --binary-sha256 "$known_sha256" --source-sha "$build_commit" \
    --out "$work/gitcrab-only.json"
```

Supply the digest and source revision from the build record. The binary
digest is checked, the source association is a declaration. Keep the output
outside both source trees. Put PostgreSQL 17 utilities and Git on PATH.
Choose a private TMPDIR with a short pathname for the socket. Unset
BASE_URL, DATABASE_URL and FORGE_REPOS. Exit 0 indicates local agreement
with the assertions and stable reads. Exit 1 indicates a local discrepancy.
Exit 2 indicates unavailable prerequisites or a blocked run.

For the [selector inventory](selector_inventory.md), retain the finished
report as `rest.json` or `rest-<label>.json` in the private evidence directory.
Version 1 includes the SHA-256 of the ordered plan with fixed placeholders for
the fixture commit and project ID. The [coverage audit](coverage_audit.md)
can reproduce all 110 local calls without assigning parity credit.

Two additional controls use the numeric ID that the CE request spec uses
by default. A Maintainer also checks malformed per_page by escaped path.
The [disabled flag cases](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L280-302)
retain the error for nonnumeric per_page. The page-zero assertion is specific
to the enabled flag. The
[offset helper](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/pagination/offset_pagination.rb#L113-118)
requires at least one page even for zero results.

Live paired execution, the remaining route fixtures, keyset pagination,
write verification, multipart, binary and conditional requests,
retries, transfer witnesses and performance checks remain separate work.

### Check private tag pagination separately

Add `--tag-pages` to the GitCrab-only command with a fresh `--out` path.
Keep this diagnostic outside the selector inventory. Its mode, fixture
and plan digest differ from the branch and commit evidence. The run
pushes five lightweight tags to the empty root in one atomic Git push
and rechecks the exact remote refs before and after each HTTP batch.

Each batch sends 24 fixed GET requests. It uses both the numeric project
ID and escaped path, with ten Reporter pages and two denied reads each.
The assertions cover a short final page, exhaustion, anchored search
before slicing, empty results, two cursor transitions, private access,
the exact tag targets and nested commit IDs. The client checks Link
relations against the owned origin and query parameters without following
any returned URL. Reports contain status and differing field names.
Raw headers and bodies stay in memory for the restart comparison.

CE 19.6.2 defines the route at `lib/api/tags.rb:56`. The examples in
`spec/requests/api/tags_spec.rb:86-241` include the project ID in Link
queries, keep the page parameter in keyset links and omit a previous
page beyond the bounded offset. See also `app/finders/tags_finder.rb`
and `lib/gitlab/pagination/gitaly_keyset_pager.rb`. The extra path
and filter combinations are source-derived expectations pending a CE
run. No list request earns paired credit or covers the W03 tag detail.

### Bind the tag list capture to an F01 draft

Run this separately from the ten-route empty-repository slice. Retain the
original SHA-256 of the private `--tag-pages` report and the clean driver
commit independently. Provide an unapproved F01 inventory with its prior
reviews and profile. The exact tag list route must still be unbound. The
output must be a fresh private directory outside both checkouts.

```bash
set -eu
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_SHA256" --ce-source "$CE_SRC"
      --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256" --reviews "$REVIEWS"
      --capture "$TAG_REPORT" --receipt "$TAG_SHA256" --driver-sha "$DRIVER_SHA"
      --source-sha "$BUILD_SHA" --binary-sha256 "$BINARY_SHA256" --out "$DRAFT")
python3 -B "$b/rest_tag_bindings.py" write "${args[@]}"
python3 -B "$b/rest_tag_bindings.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_tag_bindings --timeout 90
```

Both commands check two ordered batches of 24 calls. Inspect `selectors.jsonl`
for the zero-based request index in the named batch and the status and differences
for each call. The six cases separate numeric and escaped project addressing
for Reporter, outsider and anonymous sessions. A single failure survives the
roll-up. A changed raw response can also make the restart unstable even if
the projected rows match. The digest binds the existing report. The adapter
cannot reconstruct discarded response bodies or authenticate the recorder.

Exit 0 confirms the draft matches the capture, including any differences.
Exit 2 rejects an inconsistent capture, pin or package. Recompile the resulting
`reviews.jsonl` against the [prior inventory](inventory.md) and check the diff.
Only the tag list ID should change. None of the six legs earns behavioral credit.

### Unsigned commits and lightweight tags

Run the single-engine command with `--unsigned-refs` on a new disposable
fixture. This mode and `--tag-pages` are mutually exclusive. The driver
checks the unsigned root, the pushed heads and the five lightweight tags.
It requests commit signatures by SHA and branch, the signature of one
existing tag and both missing-object controls. Each batch covers numeric
and escaped project paths as Reporter, outsider and anonymous. It repeats
all 30 calls after restarting the application.

For a Reporter, distinguish the exact 404 messages for a missing signature,
commit or tag. For private denials expect the project error. These expectations
come from the pinned CE request specs and the private project contract.
Check status, JSON media type, unexpected contract headers and the full
error envelope. Retain only known message classes and header names.

Use the same binding commands as above with `--unsigned-refs` added to
**both** write and verify. Supply the new report, matching pins, an unbound
pair of signature routes and a fresh output path. Review the expected and
observed message classes for each call in `selectors.jsonl`. No successful
signature response is exercised in this fixture. A matching local result
still needs paired CE replay.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_rest_signatures --timeout 90
```

## Private file and blame metadata

Use `--file-head` on a fresh single-engine run, then on both
`rest_tag_bindings.py` commands. Supply a new output path and matching
receipts each time you prepare a draft. The tag and signature modes use
a different Git fixture and cannot share this capture.

The driver pushes one non-executable text file under a directory. It checks
the tree mode, blob ID and exact path before the push. For both file and
blame HEAD, send a percent-encoded path with an encoded slash and space.
Read by branch and full commit SHA, omit the required ref, request a missing
file and a missing ref, then check denial as outsider and anonymous. Run
each set using the numeric project ID and the escaped namespace path.
Repeat all 28 calls after restarting the application.

CE 19.6.2 `lib/api/files.rb` defines the media type, blob fields and HEAD
handlers. The driver compares status, JSON media type, redirect and
pagination headers and all ten metadata fields, including the Git blob ID,
content digest and last commit. Denied and invalid requests must omit
metadata. Retain only field names and comparison results. The HTTP client
exposes an empty body on HEAD by design, so this probe cannot detect
extraneous bytes on the wire. Check CE behavior on the isolated pair
before interpreting a local difference.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_rest_file_head --timeout 90
```

## External commit status history

Pass `--commit-statuses` to the single-engine driver and to both binding
commands above. Start with a fresh private project and output directory.
The owner posts four terminal statuses on the same commit and pipeline.
The final failed scan supersedes the first successful one. Stop before
reading if the POSTs do not yield distinct increasing IDs and the expected
pipeline, author, state, ref, timestamps and commit. These writes prepare
the fixture only. They do not cover the POST route.

For the numeric ID and escaped project path, read all pages of the three
latest statuses in ascending order. Include retries and traverse all four
attempts in reverse order with a pipeline ID tie. Filter the two scans
before taking one row per page. Also check pipeline, ref and stage filters,
a branch name instead of a literal SHA, malformed parameters, an unknown
commit, outsider and anonymous access. Compare each body against the setup
IDs and expected order. Never follow a response Link. Restart and repeat
all 34 requests. The capture keeps only status codes, header difference
names and body verdicts for each step.

See CE 19.6.2 `lib/api/commit_statuses.rb:22-72`,
`lib/api/entities/commit_status.rb:5-39` and
`spec/requests/api/commit_statuses_spec.rb:142-196`. Link expectations
use the request parameters including project ID, SHA and default
`order_by` from `lib/gitlab/pagination/offset_header_builder.rb:59-66`
and the route definition. Validate these source-derived expectations
on the paired instance before attributing differences to either server.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_rest_statuses --timeout 90
```

## Project Markdown uploads across restart

Use `--markdown-uploads` in the [local command](#run-the-read-only-slice)
and in both `rest_tag_bindings.py` commands in the
[review procedure](#bind-the-tag-list-capture-to-an-f01-draft).
Use new paths and the upload report digest. The flag selects a separate
**writable** disposable fixture. It never accepts an existing server URL.

The Reporter sends three multipart files to one private project. Compare
the ID, link, caption and Markdown, then list newest first as Maintainer.
After two refused Reporter deletions, read the corresponding bytes as
Maintainer by ID and as Reporter by secret and filename. Delete one file
by each address as Maintainer and repeat each deletion. A third binary
has 524,289 bytes, including a final zero byte beyond two 256 KiB chunks.

Repeat the last 16 of 32 requests after restarting the application.
Check the surviving bytes, list membership and deleted references as
well as Reporter, outsider and anonymous access. The summary contains
status and comparison flags. Raw addresses, upload secrets, bodies and
tokens stay out of the capture. A failed setup or unusable upload identity
blocks the run. A different comparison produces a draft with differences.

The six T02 routes belong to W06. Each case needs the same ordered
fixture operations. Preserve both phases when reviewing the 48 selectors.
CE 19.6.2 sources include `lib/api/markdown_uploads.rb` lines 83–221
and `spec/requests/api/markdown_uploads_spec.rb` lines 181–489.
Repeated deletion, denial envelopes and binary media types are hypotheses
for paired testing. Workhorse authorization remains separate.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_rest_uploads --timeout 90
```

## Group Markdown uploads and isolation

Select `--group-uploads` in the same local and review commands. The group
plan has its own digest, six REST routes, 19 case IDs and a distinct
fixture. It does not accept the project report or project proposal IDs.
The driver creates two private groups with the same Owner, Maintainer
and Reporter. It checks their paths, visibility and complete memberships
before and after each phase. Only the first group receives files.

Run the same byte, metadata, role and deletion checks with group routes
and the `/-/group/<id>/uploads/` prefix. The Maintainer also attempts to
read and delete the surviving file through the empty sibling group by
both addresses. Expect 404 for each and an empty list in the sibling.
Check the original file again. Repeat the last 19 of 37 requests across
restart, including both sibling reads and the empty list. The two sibling
deletes occur only in the first phase.

A server may refuse an anonymous or unauthorized multipart request before
reading all bytes. If the write breaks, inspect the actual response on the
same connection. Never resend the upload. Missing or incomplete replies
and successful statuses after a broken write block the run.

Review all 56 observations against CE 19.6.2
`lib/api/markdown_uploads.rb` lines 232–415 and
`spec/requests/api/markdown_uploads_spec.rb` lines 535–806. The sibling
checks are local isolation expectations. A passing capture gives no CE
or transfer credit.

## Group hierarchy and shared projects (W02)

Pass `--group-hierarchy` to `rest_local.py` and both `rest_tag_bindings.py`
commands above. For the offline checks run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_hierarchy --timeout 90`.

The [fixture](rest_hierarchy_fixture.py) creates two private trees. The
first has two children and one grandchild. The Owner sees both trees.
The Developer and Reporter inherit access to the first tree. A Maintainer
belongs only to the separate group. A fifth account inherits Developer
and then Reporter access at the grandchild. Check both grants from that
account and the Owner before revocation. Include the revoked account and
an anonymous visitor in both read batches.

Five projects reuse the short path `sample` in different namespaces.
Share two more projects from the separate group with the first tree and
verify the Developer's effective Reporter cap. Before and after each batch,
check individual group and project details, effective members and shares.

The [plan](rest_hierarchy.py) compares 203 GETs before and after restart
across the group list, subgroups, descendants, projects and shared projects.
Check numeric IDs and encoded paths, filters, every one-item page, an
exhausted page, absent groups and invalid pagination. Bind only stable
responses with the expected identities, ordering, navigation and denial
envelopes. Keep group field differences, missing route IDs in Link queries,
previous-page differences and validation message differences visible by role.

The CE 19.6.2 expectations use `lib/api/groups.rb`, group and project
entities, finder and pagination code and request specs. Page zero assumes
`only_positive_pagination_values`. Raw responses stay in memory. Teardown
removes both trees with the disposable database. All six paired legs still
require an isolated CE run.

## Group and project transfer destinations (W02)

Pass `--transfer-locations` to `rest_local.py` and to the write and verify
commands of `rest_tag_bindings.py`. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_transfer_locations --timeout 120`.

The [destination plan](rest_transfer_locations.py) creates seven private
groups and a private project. The source subgroup and the project share
the parent `zulu`. The Owner can transfer the subgroup to its sibling
`zulu/delta` or to `mu`. The parent, the subgroup itself and its descendant
are excluded. The project can move to any of the parent's three descendants,
to `mu` and to the Maintainer destination `lima`. The Guest destination
`nova` is excluded from both lists. No transfer is submitted.

Run 39 GET requests before a restart and repeat them on the new process.
Use numeric IDs and encoded paths. Check the Owner's full lists against
single-item pages through the first empty page. An inherited Developer
must receive 403. Check private resource denials for an authenticated
outsider and an anonymous caller, plus missing IDs for the Owner.
Recheck group details, grants, project path and inherited access around
each read batch. Keep raw replies in memory.

CE 19.6.2 declares the routes at `lib/api/groups.rb:730` and
`lib/api/projects.rb:1304`. Its default order uses the short path and ID
(`app/finders/groups/base.rb:8`). Short queries such as `al` require an
exact match, while `alp` can match Alpha (`lib/gitlab/sql/pattern.rb:48-83`).
Verify all six fields exposed by `Entities::PublicGroupDetails` and its
base, including the nullable avatar. Check counts, previous and next page
numbers, and the complete Link relations including filters and resource ID.
On an out-of-range page expect an empty `X-Prev-Page` and no `prev` link.
This expectation follows the shared offset paginator and
`spec/requests/api/search_spec.rb:263-266`. Both destination routes still
need a paired run to confirm it. Check the full effective project membership
and absence of group shares as well as each expected inherited grant.

Known local order, substring, entity, pagination and denial variants
remain visible as differences. Unknown shapes, inconsistent pages,
unstable captures or changed source pins block a proposal. The two routes
yield eight planned role cases. All six paired legs remain outstanding.

## Direct and inherited group members (W02)

Pass `--group-members` to `rest_local.py` and both `rest_tag_bindings.py`
commands above. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_group_members --timeout 120`.

The [membership plan](rest_group_members.py) creates a private parent,
a private subgroup and a private project under that subgroup. The Owner
gives one user Reporter access on the parent and Maintainer access on
the child. A second user starts as a Developer on the child alone.
The Owner attempts a past expiry and a downgrade below the inherited
level, then promotes the Developer to Maintainer through 2099-12-31.
Deleting the first user's direct grant must leave Reporter access
through the parent. Retry the deletion once and try to edit the
inherited grant. Both must return 404. The Reporter, authenticated
outsider and anonymous caller also try to change the remaining grant.

The four route IDs cover GET on direct and effective member details and
PUT and DELETE on direct members. The 64 initial requests include 12
write attempts. Repeat the final 46 GETs on a new process and fresh
connections, using numeric group IDs and encoded paths. Check the user,
grant creation time, expiry and effective access level, plus creator
identity and the Owner's two-factor field. Cross-check direct and
effective group lists and child project access before the writes and
around both read batches. These checks add no route votes. Only stable
readbacks with the expected grants and recognized response shapes can
enter a proposal. Raw responses stay in memory and teardown removes the
fixture. The 18 proposed cases still require all six paired legs.

The pinned CE `lib/api/members.rb:99-132,188-229` distinguishes direct
finds from the highest effective grant. The group creator service sets
`created_by` in `app/services/members/creator_service.rb:254-259`.
`lib/api/entities/member.rb:6-24` and
`spec/requests/api/members_spec.rb:577-613,1253-1281` anchor inherited
reads, visibility, owner-only fields and expiry behavior. The missing
member PUT spec's title says 409, but its assertion expects 404.
The child-only member's parent lookup expects 403 on the effective route.
The direct route uses the same authorization check. Keep a direct 404
with the missing-group message visible as both a status and a body
difference. Missing creator and two-factor fields and differing error
envelopes also remain differences. The offline stale-level control changes
one Reporter's effective read after restart, checks the exact role and
phase in the route gaps, and rejects it even if both reads are stale.

## Group and project badges

Use the same private binary, FOSS 19.6.2 and F01 inputs as for group uploads.
Pass `--badges` to `rest_local.py` and to both `write` and `verify` on
`rest_tag_bindings.py`. Start each run in a new private folder. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_badges --timeout 90`
for the offline controls.

Create a private group with a single private project. Its Reporter inherits
read access. An Owner previews, creates, edits and deletes badges. Repeat an
update and a delete. Check that the group's badge is visible in project
lists but project detail and write routes cannot address it. Test both
directions of the ID mismatch, numeric and encoded paths, separate
anonymous, outsider and Reporter decisions, missing image URL validation,
case-sensitive name filters and all pages at one badge per page.

The initial 57 requests end in 33 reads. Repeat those reads after a server
restart using the original IDs. Compare response bytes and contract headers
across processes. Keep only status, differing header names and verdicts in
the capture. No badge link or image is fetched. The scratch database and
repositories disappear on teardown. A failure to create a required badge
blocks the run instead of creating a placeholder identity.

Source expectations come from `lib/api/badges.rb`, its helpers and entities,
`app/models/badge.rb` and the request specs. The Link checks retain the
route ID from the merged request parameters, as in
`lib/gitlab/pagination/offset_header_builder.rb:59-66`. The missing field
check expects a Grape error naming `image_url`. Keep Link and error envelope
differences visible until checked on the paired CE instance. A locally
reproduced draft can include differences and grants no behavior credit.

## Group and project labels

Use the same pinned inputs and fresh private output directories as for
badges. Select `--labels` on `rest_local.py` and both `rest_tag_bindings.py`
commands. Run the offline checks with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_labels --timeout 90`.

The Owner creates a private group and project. An inherited Reporter and a
Guest have separate credentials. Verify their membership levels, an outsider
and an anonymous reader. Six project labels are fixture setup. Keep the
existing W04 cases for `POST /projects/:id/labels` unchanged. The review
proposes cases for the other 19 label routes.

Exercise path and collection edits and deletes, duplicate creation, invalid
parameters, forbidden writes, repeated subscription changes and both forms
of label promotion. Expect new group identities after promotion based on
`app/services/labels/promote_service.rb` lines 14–18 and 101–107. Check the
old IDs, group and project views, encoded names, inheritance, archive state,
subscription visibility, filters, totals and pagination through the first
empty page. Verify the four upstream schema files under
`spec/fixtures/api/schemas/public_api/v4/labels` and compare full typed
responses including counts and nullable fields.

Run 112 requests and repeat the last 56 reads after restart. Preserve
mismatches in the private capture even when both processes return the same
response. Keep tokens, response bodies and raw identifiers out of the report.
The disposable databases and repositories are discarded on exit. These
expectations still require execution against a live CE instance.

## Group and project milestones

Use the same private capture, write and verify commands as for labels,
selecting `--milestones` in all three. Use fresh output paths. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_milestones --timeout 90`.
The disposable project has a README, default branch main and builds disabled.
The owner prepares three project milestones. The group and project each have
a milestone with one issue and one open MR, plus another with neither.
The existing W04 project creation and deletion cases stay separate. The
review binds 11 W04 routes and two W05 merge request lists.

The 110 calls cover five actors, group creation and deletion, invalid
parameters, closing and reactivation, promotion and retry, numeric and
encoded project paths, date ordering, state, date and text filters,
inheritance and pages through the first empty result. Repeat the final 77
reads after restarting the application. Check IDs, scope, state, links,
dates, timestamps and typed milestone fields. For nested issue and MR
lists, check the exact linked IDs, project, title, state and milestone.
Preserve status, body, media and paging differences, including old
project IDs that still resolve after promotion. The CE promotion service
creates a separate group milestone and destroys the originals.

The two date checks deliberately report separate results. The pinned
`lib/api/milestone_responses.rb` lines 13–14 describe date-only inputs.
Check their round trip as calendar dates. The pinned
`spec/fixtures/api/schemas/public_api/v4/milestone.json` requires the
`date-time` format for non-null dates. Check this independently on
successful milestone objects and pages. A body match can have a schema
difference. Related issues and MRs use the field checks above. Do not infer
CE runtime behavior from these source expectations or count a restart as
a paired result. Only synthetic selectors and comparison outcomes appear
in the capture.

## Project and group boards

Use `--boards` in both `rest_local.py` and the `rest_tag_bindings.py`
write and verify commands above. The local operator creates a private
group and project, grants Reporter and Guest access and creates the
single group board through GraphQL. The GraphQL call and six label
creates are setup only. The SSH listener uses an ephemeral loopback
port. The advertised clone port is fixed at 2222 so the restart can
compare complete response bytes. No SSH connection is made by this plan.

Exercise all 18 board and list REST routes. Keep two project boards,
rename the first and remove a third. On each parent create three label
lists, move the last to the front and remove the middle one. Read each
survivor through its own URL, in individual pages and in the enclosing
board. Check the empty page, removed IDs, unrelated parents, clone URLs,
visibility flags, label identity, order and positions. Repeat all 79
reads after restarting the process. Include Guest, anonymous and outsider
write attempts alongside the owner's writes.

Compare each response against the CE 19.6.2 source assumptions pinned in
[rest_boards.py](rest_boards.py). The public v4 board schema supplies the
embedded list definition for both embedded and direct list responses.
Keep schema findings separate from fixture values. In particular, check
the nested duplicate-label error from `render_api_error!` separately
from Grape's missing-name error. Pagination links and the previous page
on an out-of-range request still need confirmation on the paired CE host.

The private summary groups differing steps by route, phase and role case
in `route_gaps`. A role-specific failure survives successful reads by
other users. Check `unchanged` separately for byte-level restart drift.
Local matches confer no paired credit. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_boards --timeout 90`.

Five project routes already have reviewed W04 cases using the
`two-projects` fixture. Preserve those exact case IDs and assignments.
The board review puts observations for those routes in `additional.json`
and keeps their failures in the overall verdict and route gaps. Only
previously unbound routes extend the F01 profile and selectors. Other
existing assignments block the draft for review.

## Inactive pipeline schedules

Select `--schedules` for both the local capture and binding commands above.
Use fresh private output and a clean driver. Check the CE API, permission
policy, finder, request specs, entities and three schema pins in
[rest_schedules.py](rest_schedules.py). Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_schedules --timeout 90`
for the offline controls.

The owner creates two inactive schedules on a private project with an
initial branch and Auto DevOps disabled. Exercise ownership by the current
owner, rename, variable creation, edits, deletion and repeated deletion.
Only use synthetic variable values. The play requests cover denial and
a deleted ID. Successful execution and scheduling still need a separate
isolated worker. Check all 12 routes with the owner, Reporter, outsider
and anonymous client. Repeat 23 reads after a process restart, including
scope filters, a terminal page, empty history, the encoded project path,
revoked visibility of deleted objects and the remaining variable through
both detail endpoints. Reporter must receive neither inputs nor variables
in the schedule detail.

Keep shape and fixture comparisons separate. The pinned CE schedule
schema requires a string owner avatar URL. The fixture also checks owner
identity, activation, ref, UTC timestamps, cron and the exact variable.
The CE entity conditions for inputs and variables use the supplied user
option. Only the list and detail reads supply it. Check the error field
on invalid inputs separately from the status. These expectations and
pagination headers require confirmation against running CE. Review
`route_gaps` by phase and role and check the separate restart comparison.
No paired leg receives credit here.

## Task integrations and service aliases

Select `--task-integrations` in both `rest_local.py` and
`rest_tag_bindings.py`. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_integrations --timeout 90`.

Use an empty private project inside a private group. The owner configures
Asana, Assembla and Pivotal Tracker, updates the project settings through
the legacy services alias, disables selected settings and restores Asana
inheritance. All keys are synthetic. Do not push commits or trigger
deliveries to these integrations. Check each of the 18 method and path
keys as owner, Reporter, outsider and anonymous. Repeat the last 48
reads after process restart. The capture retains projected checks only.

The CE list schema references `integration.json` with additional properties
forbidden. The CE list entity omits the optional vulnerability flag. The
detail and update handlers use the extended entity with `properties`.
Check its one public option separately and reject leaked credentials.
The update service sets `inherit_from_id` on the existing project row
and propagates the parent settings. Compare the immediate restore response
and subsequent reads separately. Both project paths must keep the original
project integration ID, distinct from the group ID. Review the individual
`route_gaps` and compare the restart snapshot even on a failed response
check. These source-derived expectations still need live CE verification.

## Integration validation

Select `--integration-validation` in both `rest_local.py` and
`rest_tag_bindings.py`. Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_integration_validation --timeout 90`.

The other 42 production integrations have three PUT routes each. Use the
required strings in the pinned CE OpenAPI request schemas. The two schemas
without required fields still declare the Boolean inheritance switch.
First submit a malformed switch as anonymous, outsider, Reporter and owner
to distinguish parent authorization from parameter validation. Then omit
one required field at a time. Check the exact error and read the settings
as owner. The step belongs to the PUT case and makes a GET request. It
does not replace the existing list or detail bindings.

The CE group guard checks `params[:slug]` on detail reads. Expect the
unavailable message for the three project-only slugs there. The PUT path
has a literal slug and declares its parameters separately. The expected
order of these validation failures needs confirmation on a live CE server.

Use Emails on push as a successful write control with reserved addresses,
both push events disabled and no delivery. Check a rejected update against
the stored recipients. The legacy alias must update the same ID. A group
write must use a different ID. Repeat the final 126 reads after restart.
Captures retain verdicts, without raw responses or credentials. This
schedule does not test successful setup for the other 41 integrations.

## Registry protection rules

Use `--registry-rules` for both `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_registry_rules --timeout 90`
for the offline controls. This mode requires OpenSSL 3 to generate a
one-day issuer in the temporary directory. The private key never leaves
the fixture. The test only calls GitCrab's local management routes.
It does not start a registry, push an image or prove enforcement.

Check empty and populated lists, malformed and absent rule IDs, role
denials, missing patterns, invalid levels, duplicate patterns and the
surviving rule by numeric and encoded project path. For package and tag
rules create a second rule, partially update the first, delete the second,
repeat both writes and verify state again after restart. Lists are compared
by rule ID within a family. A response missing the CE entity's project ID
fails even when the new ID and pattern allow subsequent reads. A conflicting
project ID blocks further writes. The CE package deletion flag defaults
to off, so the delete level must be null in the package entity.

Repository rules have a separate contract. Test creation, its duplicate
and subsequent lists. PATCH and DELETE cover missing and malformed IDs
and permissions only. Keep absent handlers visible as differences.
Successful repository edits and removals, feature-on behavior and live
comparison against CE with a supported registry are still outstanding.

## CI variables

Use `--ci-variables` for both `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_variables --timeout 90`
for the offline controls. This fixture creates an additional administrator
in the disposable PostgreSQL cluster only. Verify the operator identity
and the private group and project memberships before and after each pass.
No pipeline runs. Variable values are synthetic and stay out of captures.

Use the same key with distinct values at instance, group and project level.
Only the operator can manage instance variables. Test the group owner,
Reporter, outsider and anonymous client for the two private resources.
Create protected files, require hidden values to be null, check duplicate
and absent keys, edit a scoped value without changing the wildcard value,
and repeat deletion. Check each single-item page, the first empty page,
pagination links and the encoded path after restart. A missing scope must
not select another row. An ambiguous key must point the caller to the
environment filter.

Use the CE CI variable entity and the three REST request specs for response
shape. The generic `variable.json` requires an ID and a string value.
The entity has no ID and returns null for a hidden value. The generic
`variables.json` requires a wrapper while these endpoints return arrays.
Pin both schema files to detect upstream changes. The fixture's shape
verdict checks the entity fields. It does not certify conformance to those
generic schemas. Verify the order, conflict messages, links and each
role against live CE before assigning any paired credit.

## Personal and project snippets

Use `--snippet-files` in both `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_snippets --timeout 90`
for offline controls. Work only on the disposable local fixture.

Give three snippets the same title. Keep one public personal snippet,
one private personal snippet and one private project snippet. Check
creation by different authors, rejection of missing files, edit and
delete permissions, repeated deletion and a moved nested file. Compare
the exact UTF-8 bytes including the last newline. Check the original and
moved paths, the first blob, an absent ref and both project and global
lookups. Verify clone and file URLs against the local origin. The public
SSH port in the responses is fixed for the restart comparison. The actual
listener still uses an ephemeral port.

Read each visible page and the first empty page as the owner, Reporter
and outsider. Probe anonymous access separately. Repeat 85 reads after
restarting the process. A successful response for another snippet must
still fail the case and its route. Only projected checks leave the fixture.

The CE `BasicSnippet` entity exposes HTTP and SSH repository URLs. The
pinned `public_api/v4/snippets.json` array schema forbids extra fields
and omits these URLs. Its author avatar field also requires a string.
The driver checks the entity with both URLs and permits a null avatar
on this isolated fixture. Check the array schema independently and retain
the differences. Verify all responses, pagination and URL expectations
on running CE before assigning compatibility credit.

## Issue and merge request notes and reactions (W04 and W05)

Use `--issuable-awards` with both `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_issuable_awards --timeout 90`
for the offline controls. The 24 route keys cover 16 reaction operations
on parents and notes, plus eight operations on notes. The existing issue
note creation and detail bindings stay intact. The driver uses those
operations to set up notes and verify writes independently.

The two private projects each have issue 1 and merge request 1. Their
global IDs differ from the target IIDs. The owner uses the numeric project
ID and Reporter uses the encoded project path. Both users award the same
emoji to each target. Check the user, target type and ID, timestamp order
and null custom URL. Verify edited text and note visibility, a deleted
reaction, missing fields, duplicate awards, second-project lookups and
rejected writes. Check anonymous access separately because the notes API
requires authentication before the project lookup. The pinned API helpers
distinguish a hidden project from a missing record in the error body.

The local schedule sends 182 requests and repeats its 96 final reads from
a new process. Verify ascending and descending note pages, the last and
empty pages, pagination links and totals. Check the pinned notes list
schema and the entity fields separately. The owner and Reporter also
read each surviving note by ID and verify both vote counts and the number
of notes on each parent. These 12 supplementary GETs per phase contribute
an `alternate` verdict on the relevant page. A changed author or an
incorrect total must survive replay as a role-specific route gap even
with HTTP 200. Only the local process compares response bytes across
restart. The review package contains projections. All six paired legs
remain blocked until both engines and the transfer cases run.

## Manual job and pipeline retries (W07 and W07R)

Use `--job-transitions` with `rest_local.py` and both `rest_tag_bindings.py`
commands. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_job_transitions --timeout 90`
for the offline checks. The [plan](rest_job_transitions.py) covers the
`play`, `cancel` and `retry` POST routes on `/projects/:id/jobs/:job_id`
and the retry POST on `/projects/:id/pipelines/:pipeline_id`.

The [fixture](rest_attempt_fixture.py) pushes three revisions to a branch
in a private project. Every pipeline starts with one manual job. No runner
is registered and no script executes. The owner, Maintainer and Developer
each cancel an untouched job, retry its pipeline, play the restored manual
job, cancel it while pending and retry the job directly. Require three
distinct attempts per pipeline. The two canceled attempts remain readable
and only the last attempt is pending. Check the job actor separately when
the pipeline retry clones an unplayed job.

After each of the 64 POSTs, compare the full pipeline history with
`include_retried=true`, its default latest view and a direct pipeline GET.
Verify that a denied request, missing ID, repeated play, force cancellation
on a pending job, retry of a superseded job and repeated pipeline retry
leave the expected history intact. Compare the original job's identity,
creation and cancellation times across further attempts.

Read each attempt and pipeline by ID as all seven roles, including
Reporter, Guest, outsider and anonymous callers. Repeat these 84 GETs
after restart. Cross-check the project job list and Git refs before
and after each read phase. Validate pending wait times against successive
observations before comparing stable responses. Only projected results
leave the run. A draft binding requires successful actions and matching
readbacks. Preserve status, error body and actor differences on the
affected selectors. All six paired legs remain unverified.

## Project resource groups and waiting jobs (W07 and W07R)

Use `--resource-groups` with `rest_local.py` and both `rest_tag_bindings.py`
commands. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_resource_groups --timeout 90`
for the offline checks. The [plan](rest_resource_groups.py) covers
`GET /projects/:id/resource_groups`, GET and PUT on `/:key`, and GET on
`/:key/current_job` and `/:key/upcoming_jobs`. Each route exercises the
owner, Maintainer, Developer, Reporter, Guest, outsider and anonymous roles.

The [fixture](rest_queue_fixture.py) pushes five revisions into a private
project. A manual job keeps one resource group idle. A deployment holds
the second while two newer deployments wait. A sixth job in the test
stage prevents the last deployment from becoming ready. Two local
registrations use the coordinator protocol without running job scripts.
Require an empty 204 from the competing runner while the resource is held.

Walk the full queue and individual pages for all four process modes.
Oldest and newest first include the later stage. Newest ready first
excludes it. Compare every job with the independent project jobs response,
including the commit, pipeline and job IDs. Check the exact JobBasic field
set and compare the advancing wait clock against surrounding observations.
Read both groups as owner after each PUT, including denied writes, invalid
modes, missing keys, retries and omitted parameters. Check stable IDs and
timestamps. Release the first holder and require the second runner to
receive the newest ready deployment.

The initial 125 observations include 16 PUTs. Repeat the final 83 GETs
after restarting GitCrab. Require matching selections, bodies, usable
pagination and persisted state for draft bindings. Keep differences in
error responses, pagination parameters and the waiting job status visible.
The source-based expectations for links and out-of-range pages still need
a paired CE run. Only projected checks leave the local process. All six
paired legs remain unverified.

## Parent and child pipeline links (W07R)

Use `--trigger-jobs` with `rest_local.py` and both `rest_tag_bindings.py`
commands. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_trigger_jobs --timeout 90`
for the offline checks. The [plan](rest_trigger_jobs.py) exercises
`GET /projects/:id/pipelines/:pipeline_id/trigger_jobs` with public jobs
disabled on a private project.

The [fixture](rest_trigger_fixture.py) pushes two main revisions. Local
includes produce one child for the first parent and two for the second.
Each child has a distinct manual job within its parent. The second parent
also has an unplayed trigger without a child. Both parents have a regular
manual job. No runner registers or executes a script.

Derive the graph from push and child pipeline lists, details and ordinary
jobs before checking each edge against the deprecated `/bridges` alias.
Verify project membership, the branch tip, commit and actor, timestamps,
pipeline IDs, IIDs, job order and the exact child linked to each bridge.
Check these controls before and after each batch. Repeat all 77 reads
after a GitCrab restart, including numeric and encoded project paths,
empty and out-of-range pages, scalar and repeated scope filters, invalid
scopes, child and missing pipelines, and seven roles.

Draft bindings require matching selections, including populated owner,
Maintainer, Developer and Reporter responses. Require HTTP 404 for the
outsider. Distinguish the CE Guest and anonymous expectations from other
denial statuses. Reject unknown error payloads and unusable page links.
Report extra job fields, omitted link parameters, previous-page and error
differences even when a response still selects the right jobs. Only
projected checks leave the process. The source expectations and all six
paired legs still need a CE run.

## Latest pipeline and JUnit reports (W07)

Use `--pipeline-reports` with `rest_local.py` and both `rest_tag_bindings.py`
commands. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_pipeline_reports --timeout 90`
for the offline checks. The [plan](rest_pipeline_reports.py) exercises
`GET /projects/:id/pipelines/latest`, `GET /projects/:id/pipelines/:pipeline_id/test_report`
and `GET /projects/:id/pipelines/:pipeline_id/test_report_summary`.
It repeats 95 reads after restarting GitCrab. Each phase includes owner,
Maintainer, Developer, Reporter, Guest, outsider and anonymous requests.

The [fixture](rest_junit_fixture.py) creates four pipelines from Git
pushes into an isolated private project with public jobs enabled.
The local coordinator claims six jobs, uploads five JUnit artifacts and
reports their terminal states. No job script or external runner executes.
The first main pipeline has no reports. Its successor fails with three
reports at different access levels. Two more recent branches exercise a
multi-member gzip and a valid gzip with an empty XML document.
Before and after each phase verify refs, pipeline and job IDs, source,
status, runner identity, report metadata and every compressed byte by job ID.

Check the default and explicit ref against the branch tip and a direct
pipeline read, including a failed main tip. Read detail and summary in both
role orders. Compare visible job names, build IDs, counts, case order,
messages, files, declared suite times and accumulated case times. Verify
that the summary agrees with the independent detail response. The parser
error case requires a failed suite, zero tests and an error message. Keep
wording differences visible. Include missing pipeline and ref responses.

Draft bindings require actual 200 responses and matching data for every
normal owner, Maintainer, Developer and Reporter read in both phases. A
denial or an empty result cannot replace a populated report. Keep Guest
and error differences on their specific selectors. Only projected checks
leave the run. The paired CE, E8 and conversion legs remain unverified.

## Artifact retention, cleanup and log erasure (W07R)

Use `--artifact-cleanup` with `rest_local.py` and both
`rest_tag_bindings.py` commands. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_artifact_cleanup --timeout 90`
for the offline tests. The [plan](rest_artifact_cleanup.py) covers
`POST /projects/:id/jobs/:job_id/artifacts/keep`,
`DELETE /projects/:id/jobs/:job_id/artifacts`,
`POST /projects/:id/jobs/:job_id/erase` and `DELETE /projects/:id/artifacts`.

The [fixture](rest_cleanup_fixture.py) uses an isolated private project
with public jobs enabled. Four pushes produce six jobs with distinct
equal-length ZIPs and individual logs. Local coordinator calls upload
the archives with a one-day expiry and finish the jobs with the byte
count and CRC32 of each log. No job script or external runner executes.

Check the initial expiry windows, job IDs, commits and pipeline status.
Exercise seven roles, including a Developer trying to erase someone
else's topic job. Verify the full project job inventory after each
write. Check job detail, archive bytes, ZIP layout, member and log by job
ID for the affected jobs. Only the selected expiry can change on keep.
Project cleanup must preserve the latest completed and latest successful
pipelines per ref. Check that both older archives lose member access,
then wait up to 45 seconds for the local collector. Keep both logs.
Verify that deleting one archive leaves its log and that erasure clears
the log, removes any remaining archive and sets a fresh erasure timestamp.

The first batch has 37 mutation requests and 42 job reads. Repeat all 42
reads after restart. Full controls also run before and after both batches.
Require actual successful actions, matching byte and state checks, and
unchanged denials and retries. Keep differences in denial messages, Guest
access and the project cleanup 202 envelope visible. The job reads are
readbacks of the four actions. Only projected results leave the run.
All six paired legs remain unverified.

## Private job artifacts by ref (W07R)

Use `--job-artifacts` with `rest_local.py` and both `rest_tag_bindings.py`
commands. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_artifacts --timeout 90`
for the offline checks. The [plan](rest_artifacts.py) covers
`GET /projects/:id/jobs/artifacts/:ref_name/download` and
`GET /projects/:id/jobs/artifacts/:ref_name/raw/*artifact_path`. Each
phase runs 88 GETs as owner, Maintainer, Developer, Reporter, Guest,
outsider and anonymous visitor. The second phase follows an application restart.

The [fixture](rest_artifact_fixture.py) pushes four pinned Git revisions
into an isolated private project. A local coordinator client registers
a project runner, claims six jobs and uploads only synthetic in-memory
ZIPs. It never executes job scripts or starts a runner process. It retries
an empty queue up to 20 times while the push is processed. Two successive
successful main pipelines contain a producer. A separate branch named
`topic/qa` and a newer failed main pipeline also have producer archives.
Check the latest successful main selection against these alternatives,
a sibling job and an older job accessible only through
`search_recent_successful_pipelines=true`.

Before and after each phase, verify Git refs, pipeline and job identities,
terminal states, ZIP metadata and byte-exact archive and file reads by
job ID. Those checks add no route credit. Verify the complete ZIP, member
names and contents, `assembled.bin`, a different nested file with the
same basename and an empty entry. Exercise conditional requests with
strong SHA-256 validators derived independently from the uploaded data
and entry paths. Include stale tags, missing jobs, refs and paths, bad
parameters, denials and both transfer modes on local storage.

Draft bindings require every positive read in each phase to return 200
with the selected bytes, structure, exact validator and no redirects or
pagination. Report media, disposition, transfer and error differences
separately even when the archive bytes match. A denial or a 304 cannot
substitute for a download. Only projected verdicts leave the local run.
CE header and error expectations remain subject to paired verification.
The E8 assignment, external runner, object storage, parent/child pipelines
and transfer legs remain outside this diagnostic.

## Private repository archives (W03)

Use `--archive` with `rest_local.py` and both `rest_tag_bindings.py` commands.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_archive --timeout 90`
for offline checks. The [plan](rest_archive.py) targets
`GET /projects/:id/repository/archive`. Test the default format and
all ten CE suffixes using both numeric and URL-encoded project paths.
HEAD exercises the GET alias without adding a route. Repeat the same
100 requests after restart. Use an owner, Maintainer, Developer,
Reporter, Guest, authenticated outsider and anonymous visitor.

The [fixture](rest_archive_git.py) pushes two commits to a disposable
private project. A branch and a tag share a name but point to different
commits. Check both explicit ref types, the implicit tag choice, qualified
names, a short commit ID and full IDs. Filter by exact file, subdirectory,
link and exclusion list. Cover empty paths, comma-separated lists, arrays,
whitespace, duplicates and reordered exclusions. Test missing refs,
missing paths, missing exclusions and malformed parameters.

Compare a local `git archive` against the selected fixture tree, including
export-ignore, export-subst, an executable, a symbolic link, long names,
empty files and binary data. Upload one synthetic LFS object to the local
GitCrab instance. Verify its contents and the remote refs on both passes.
Check the object and the Git pointer under opposite LFS settings. Parse
TAR, gzip, bzip2 and ZIP in memory with size limits. Compare the commit
embedded in the archive, directory prefix, names, member types, executable
bits and every file. No remote file is written or executed.

Check private Cache-Control, strong ETags, cache variants, download
filenames, transfer encoding, media types and error bodies separately.
Use a previously observed validator for conditional GET and HEAD. Preserve
HTTP differences even if the bytes match. A draft binding requires actual
200 downloads in each phase for all suffixes, all authorized roles,
both sides of the shared ref name, path and exclusion selections and
both LFS representations. A HEAD, 304 or denial cannot meet that condition.
The local capture contains projected checks. A paired CE run and the
transfer legs remain outstanding. The private denial and parameter
validation cases use a strict `no-store` expectation pending live CE
evidence. CE explicitly resets that header on missing archives.

## Repository writes, submodules and changelogs (W03)

Use `--commit-actions` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_commit_actions --timeout 90`
for the offline controls. This plan has 45 role cases for nine routes.
Create a private group and a project with builds disabled. Test the owner,
Maintainer, Reporter, outsider and anonymous user separately. Seed the
branches with Git in the disposable workspace. The submodule fixture uses
a Git tree entry of mode `160000` and two known local commit IDs. It never
initializes or fetches a submodule.

Create a UTF-8 path containing a space and a plus sign. Update it with
binary content and the executable bit, then delete it. Exercise stale
file revisions and verify both historical commits after deletion. Check
that a failing third action in a batch leaves the branch untouched. Send
a valid batch, a separate move and mode change, and a submodule update.
The pinned CE commits route advertises `200` in its description. Its
request spec expects `201` for creation, which this plan checks.

Run successful, empty and conflicting cherry-pick and revert previews.
Submit actual writes independently and check for the resulting commits.
A missing commit remains a discrepancy when a later GET of the original
branch returns `200`. Exercise a changelog with and without a matching
trailer. Publish an explicit version twice. Check the original head, file
bytes and number of release headers after retry. The pinned CE committer
skips a release whose header already exists.

Compare public branches and tags over Git HTTP, ordered parents, complete
tree IDs, authors, messages and the commit detail response. Validate file
metadata and bytes or the gitlink through the alternate endpoint. Repeat
36 GET requests after restart, following the first 88 requests. Readbacks
stay attached to the original write cases. Keep projections and counts in
the capture. The CE, Workhorse and transfer runs are still outstanding.

## NuGet project feeds and group diagnostics (W08)

Use `--nuget` with `rest_local.py` and both `rest_tag_bindings.py` commands.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_nuget --timeout 90`
for the offline controls. The [project plan](rest_nuget.py) covers 15 routes,
each as an owner, Maintainer, Developer, Reporter, authenticated nonmember
and anonymous visitor. It records 128 initial steps and repeats the 100
reads after restarting GitCrab. Keep the group and project private with
default duplicate package settings. Pass the API key for the owner's writes
and use HTTP Basic for other authenticated requests.

Publish ZIPs with versioned manifests and distinct contents through
multipart PUTs on v2 and v3. Attach synthetic symbol archives, replace a
release with different bytes, attempt denied writes, delete two versions
and retry both deletions. Recheck metadata and file contents independently
as a Reporter after each write. The symbol upload can take up to 48 polls
within 12 seconds. Missing or altered readbacks fail the write comparison.
Check all retained archives and both removals again after restart. Compare
a suffix range and require a 304 for an If-Modified-Since request using the
Reporter's verified Last-Modified value. Readbacks and the conditional check
remain attached to the originating step.

Check the service index, registration, search and version responses against
the six pinned CE schemas, including dependency groups. Compare names,
published times across reads, download links, dependency ranges and
version order independently. Include short versions under old and modern
client headers. Traverse single-result pages after excluding prereleases
and check the empty page and invalid limits. Compare XML namespaces, child
order, nesting, values and attributes. The v2 policy check accepts fresh
nonces in the expected format and retains only the verdict. Public OData
descriptors can reference a package whose archive does not exist.

Run `rest_local.py --nuget-groups` separately with the usual binary,
source and output arguments. The [group probe](rest_nuget_groups.py)
populates and verifies project packages before checking six group routes
with 50 reads per phase. Group discovery uses group URLs. Version and
archive links still identify the project. This diagnostic adds no bindings.
An HTTP 404 by itself cannot establish whether a route was dispatched.

Both modes keep credentials, archives and response bodies out of the capture.
The CE and transfer runs remain outstanding, as do NuGet CLI execution,
Workhorse authorization and individual debug symbol retrieval.

## Helm channels and chart archives (W08)

Use `--helm` with `rest_local.py` and both `rest_tag_bindings.py` commands.
The live reader needs PyYAML. Run
`python3 -B scripts/compat.py run compat.benchmark.test_rest_helm --timeout 90`
for the offline controls. The [plan](rest_helm.py) covers three REST routes
in a private project. Each route has an owner, Maintainer, Developer,
Reporter, authenticated nonmember and anonymous case. Use HTTP Basic.

Publish eight synthetic archives across three channels. Reuse a name and
version with different contents across channels. Replace one chart and
repeat the upload. Send a tarball without a nested Chart.yaml and attempt
three denied publications. After every POST a Reporter reads the index
and file. Check the original channel after publishing a matching release
elsewhere. Missing files, stale data and wrong ordering fail the readback.
Repeat the 46 planned reads after restart, including an empty index,
absent files, wrong channels and a suffix range.

Check chart fields, quoted appVersion, nested metadata, exact relative
URLs, SHA-256 and archive bytes. Reject aliases, duplicate mapping keys
and explicit tags in the YAML response. Validate generation time separately
from each file's creation time. Omit only the variable generation timestamp
from the normalized index digest. The CE query selects the newest file per
package in each channel and orders a batch by descending package ID.
Record an ordering difference separately from a changed or missing chart.

GitCrab reads follow writes immediately. CE uses an extraction worker and
may serve a cached index. The paired harness must wait for extraction and
cache refresh before comparing the same results. CE, transfer, Helm CLI
and the internal Workhorse authorization route remain outstanding.

## Composer packages and Git archives (W08)

Use `--composer` with `rest_local.py` and both `rest_tag_bindings.py` commands.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_composer --timeout 90`
for offline controls. The [plan](rest_composer.py) exercises six routes
in a private group and project. Use HTTP Basic with an owner, Maintainer,
Developer, Reporter and authenticated nonmember. Repeat without credentials.

Push a main branch and five tags from six fixed commits. Publish two versions
of one package, a second package and a branch version. Repeat the branch
publication, try three denied roles, an invalid manifest and two missing refs.
After each POST a Reporter checks version metadata and archive availability.
The 31 extra requests contribute to the write verdict only. `alternate_ok`
requires all readback checks. `state_ok` isolates content and status checks
from source transport, archive layout, challenge and media differences.
Recheck all Git refs and repeat the 46 scheduled reads after restart.

Request both Composer index formats. Use the v1 advertised SHA-256 digests
to request the provider map and individual package records. Verify the actual
response bytes against each digest. Use only local paths and validated hashes.
An absent digest cannot pass the integrity check. Exercise the v1 route
without a digest separately. Check the pinned CE schemas, exact version
sets, stable unique IDs, distribution URLs, private SSH clone URL and commit
references. Read ZIPs in memory and check the commit ID, complete tree,
directory prefix, response headers and file bytes. Keep HTTP clone URLs and
different ZIP layouts visible as differences even when the contents match.

The local capture contains only the projected checks. CE and transfer runs
and a Composer CLI installation against the private registry remain outstanding.

## Project Conan revisions, manifests and files (W08)

Use `--conan` with `rest_local.py` and both `rest_tag_bindings.py` commands.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_conan --timeout 90`
for the offline controls. The [plan](rest_conan.py) covers 31 project
routes across v1 and v2. Use HTTP Basic in a private project with an owner,
Maintainer, Developer, Reporter and authenticated nonmember. Repeat without
credentials. Use the pinned CE defaults with FIPS disabled and
`conan_structured_error_responses` off.

Request the v1 capability header and upload URL maps. Check each URL
against a local path. Never follow a returned URL. Upload deterministic
recipe and binary files with the manifest last. Send an identical file
again and check the original receipt. Exercise v1 checksum probes, v2
conflicting data, denied writes and deletion of disposable revisions.
After each PUT or DELETE a Reporter checks exact file bytes. After deletion
the retained file must still be available. Verify the deleted revision
has disappeared and that the previous latest revision is visible.

The 124 independent readbacks contribute to their write verdicts only.
`file_ok` checks the expected file, `ready_ok` checks the latest revision
and `alternate_ok` requires every readback to match. Check `latest` before
and after the manifest because CE excludes revisions still in processing.
Keep two recipe revisions and two binary revisions on the newer recipe.
Distinguish shared search across all references from revision-specific
metadata. Check the v2 fallback to revision zero for v1 files. Both
default revisions use the package creation timestamp in CE.

Repeat 174 GET requests after restart. Compare file contents, available
checksums, grant outcomes, revision order, timestamps, search results
and URL maps. MD5 and SHA-1 are Conan wire fields. Fixtures include
opaque tarballs and inert recipe text. No downloaded recipe runs.
CE uses an asynchronous worker for conaninfo.txt. Wait for extraction
before paired metadata comparisons. CE, transfer, Conan CLI, user-token
endpoints, internal Workhorse authorization and instance routes remain open.

## Maven releases and timestamped snapshots (W08)

Use `--maven` with `rest_local.py` and both `rest_tag_bindings.py` commands.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_maven --timeout 90`
for the offline controls. The [project plan](rest_maven.py) covers GET and
PUT for the owner, Maintainer, Developer, Reporter, authenticated nonmember
and anonymous reader of a private project. Use HTTP Basic for signed-in
roles. Allow duplicate packages. Disable FIPS, Maven Central forwarding
and `maven_problem_details_errors` for this fixture.

Publish release 1.2.0, replace the 1.10.0 JAR at the same coordinates
and retry the replacement. Publish two timestamped builds of 2.0-SNAPSHOT.
Upload POMs, source archives, metadata and stored SHA-256 and SHA-512 files.
Check the registry's virtual SHA-1 and MD5 files separately. A matching
SHA-1 upload returns 204. A stale digest or a trailing newline yields
409. MD5 uploads return 200 and leave the actual digest unchanged.
A Reporter reads the target file and both virtual checksums after each
of the 39 PUTs, including rejected writes. Keep these 117 readbacks
in the write verdicts.

Resolve the stable release from the root metadata and the latest build
from the version metadata. Check the POM, JAR and sources classifier
for each selection. Compare exact bytes before parsing the synthetic XML
and ZIP contents in memory. Reassemble the release JAR from three byte
ranges and check each response against the full file checksums. Repeat
the 83 project GETs after restart. Check `If-None-Match` with a wildcard
and a different tag. A 304 must have an empty body and denial statuses
must stand even with the wildcard. Metadata selections contribute to
`resolution_ok`. Only the last range carries `assembly_ok`. The local
capture contains 205 primary observations including the initial writes.

Run `rest_local.py --maven-scopes` separately with the same pins.
The [group and instance diagnostics](rest_maven_scopes.py) require
23 successful project uploads and 50 project read controls before each
batch of 70 group and 63 instance reads. Upload only on the first pass.
For the instance endpoint the package path must match the project path
before the version segment. Omit versionless metadata on that endpoint.
These diagnostics have no route bindings. A missing endpoint cannot
earn coverage through matching denial statuses. CE, transfer, Maven
CLI and internal Workhorse authorization remain outside the local run.

## PyPI simple indexes and wheels (W08)

Use `--pypi` with `rest_local.py` and both `rest_tag_bindings.py` commands.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_pypi --timeout 90`
for the offline controls. The [project plan](rest_pypi.py) covers one
upload and three read routes. Each has an owner, Maintainer, Developer,
Reporter, authenticated nonmember and anonymous case. Keep the project
and group private. Use HTTP Basic for authenticated requests.

Upload five deterministic wheels with recorded sizes and hashes. Publish
`Quartz._Tools` as two stable releases and one prerelease. Give two builds
of `1.10.0` different interpreter requirements. Add `Atlas-Client` with
no Python constraint. Retry the same file, try replacing its bytes, send
a malformed digest and attempt uploads from three denied roles. After
each POST a Reporter checks the package listing and downloads the expected
file or verifies its absence. These reads count towards the originating
write. Repeat the 49 planned reads after restarting GitCrab.

Compare PEP 503 HTML and PEP 691 JSON against the pinned CE presenters.
The HTML index has a link per release with the last upload's constraint.
The JSON index lists unique normalized names in sorted order. Both package
views retain each wheel's own constraint, filename, SHA-256 and download
link with a matching digest fragment. Check Accept negotiation, Vary,
case folding, the optional trailing slash, exact bytes, a suffix range,
conditional retrieval and two incorrect name and hash combinations.

Run `rest_local.py --pypi-groups` separately. The [group probe](rest_pypi_groups.py)
requires five successful project publications and readbacks before issuing
49 group requests per phase. It adds no bindings. A 404 alone cannot confirm
group dispatch. Both modes target a verified loopback listener and ignore
response URLs for navigation. Captures omit credentials, bodies and wheel
contents. The CE and transfer runs, Workhorse authorization and end-to-end
package manager runs against the registry remain outstanding.

## Terraform module archives and namespace discovery (W08)

Use `--terraform` with `rest_local.py` and both `rest_tag_bindings.py`
commands. Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_terraform --timeout 90`
for the offline controls. The [plan](rest_terraform.py) exercises nine REST
routes in a private group and project. It records ten PUTs and 95 reads
and repeats the reads after restart. The owner, Maintainer, Developer,
Reporter, authenticated nonmember and anonymous visitor each exercise
eight routes. The file route uses grants for the four members and checks
anonymous access without a grant. A nonmember cannot obtain a private
download link.

Publish synthetic archives for `quartz/local` in the order `1.2.0`,
`1.10.0`, `1.3.0`, then vary the provider and module separately. Repeat
one upload, try to overwrite the same version with different bytes and
attempt to publish an absent version from three denied roles. After each
write, read both the project and namespace as a Reporter. Verify the
original bytes or both expected absence responses. Attach the readback
to its PUT. Check suffix ranges, lengths and exact archive contents.

Compare five CE schemas and the presenter fields, including source,
provider and all nested version entries. The CE finder for a project
orders version text descending, so the plan expects `1.3.0` under C
collation. Namespace discovery selects `1.10.0` by semantic version.
Version lists follow creation order. A detail response lists only its
selected version. These expectations come from pinned sources and need
a paired run. The redirect also has a strict local check for an empty
body and no media type.

Use a private token for publication, HTTP Basic for project downloads
and Bearer for namespace discovery. Compare redirects and discovery
headers against the precise fixture path. Never follow a response URL.
For each member file read, request a fresh locator, validate its relative
path and query, and use only the opaque grant in a new request to the
verified loopback listener without an Authorization header. Reject an
invalid locator before sending a file request. Captures omit grants,
addresses, headers' values and bodies. The internal Workhorse authorization
route, Terraform CLI, CE and transfer runs remain outstanding.

## Scoped npm packages and dist-tags (W08)

Use `--npm` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_npm --timeout 90`
for the offline controls. This plan has 84 cases on 14 routes in a private
group and project. Check Owner, Maintainer, Developer, Reporter, outsider
and anonymous requests separately. The disposable fixture disables builds.

Publish three versions of one scoped package in the order `1.10.0`,
`1.2.0`, `1.3.0`. The driver builds its own archives with no install
scripts. No npm CLI, registry forwarding, advisory or audit requests are
needed. The pinned CE controller returns the initial processing record.
The worker checks for duplicate versions later. Check the acknowledgement
and the visible versions independently. After a successful new upload,
poll for the version, tags and exact archive for up to 48 attempts with a
12-second polling deadline. Repeat a version with a different tag to check
that a duplicate cannot alter which version a tag selects.

Try creating, repeating, moving and deleting tags at project, group and
instance scope. Cover forbidden operations, blank input, missing versions
and deletion retries. Verify each write through a Reporter in a different
scope. Deleting the explicit `latest` must resolve to `1.10.0` even though
the last upload was `1.3.0`. Check version-specific dependencies, tarball
URLs and checksums. Track additional metadata fields separately from a
wrong association. The pinned defaults disable `npm_metadata_time` and
`npm_allow_packages_in_multiple_projects`.

Compare full archives, prefix and suffix ranges and an If-Modified-Since
request using the observed Last-Modified date. Construct all downloads
locally instead of following links in responses. The initial 108 steps
include 53 reads repeated after restart. Auxiliary readbacks stay attached
to their write steps. Store verdicts without raw archives, bodies or
credentials. The CE and Workhorse runs, internal upload authorization and
transfer legs remain outstanding.

## Merge previews, rebase and detached pipelines (W05)

Use `--merge-actions` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_merge_actions --timeout 90`
for the offline controls. This plan has 25 role cases on five routes, with
53 initial requests and 36 repeated reads. It uses a private group with an
owner, Maintainer and Reporter. Check access by an outsider
and the result of anonymous access separately.

Create two diverged source branches before advancing `main`. One contains
a UTF-8 file and binary data. The other adds the same path as `main` with
different content. Check merge preview commit IDs against ordered parents,
file modes and all file contents in the disposable bare repository. Compare
raw diffs byte for byte with Git, including the binary notice. Rebase both
branches with `skip_ci`. Poll for the changed head on the first and an
error on the other. Compare the conflict message with the pinned CE rebase
service. Confirm the original conflicting head survives, and compare public
branch and tag refs over Git HTTP after the requests.

A third branch contains an MR-only pipeline with a blocking manual job.
The diagnostic does not register a runner or start jobs. Observe one
automatic pipeline, create a second synchronously and a third asynchronously.
Check the empty `202` response described by CE separately from completion.
Poll at most 48 times within a 12-second acceptance window. Match IDs,
actors, manual state, ref, project, commit and MR head pipeline. Verify
descending IDs, single-row pages through the empty tail, navigation headers
and the absence of pipelines on the rebased MR. Restart the same local
installation and compare the selected GET responses and private digests.

Use `--merge-cancellations` only with `rest_local.py` and a separate output
file. It probes both cancellation routes on a review with auto-merge off.
Check the current `409` and the legacy `201` with embedded `406`, missing
review and role denials. Verify the parent stays open with the same head
and automatic merge disabled. Repeat the 12 probes after restart. These
negative controls add no binding until a successful cancellation is tested.
All results are local diagnostics. The CE and transfer runs are outstanding.

## Group and instance issue and merge request indexes (W04 and W05)

Use `--group-issues` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_group_issues --timeout 90`
for offline controls. This plan adds 67 cases on 11 routes. It creates a
private group, a child group and a separate private project outside both.
The owner sees all three projects. A Maintainer, Reporter and Guest inherit
membership through the parent group. Test an outsider and an anonymous
caller separately. Only the global issue detail case uses the disposable
instance administrator, as required by CE's `GET /issues/:id`.

Keep the first IID and selected titles identical across projects. Interleave
creation in parent and child projects. Confirm the global ID, project, IID,
author, timestamps, state and URL for every record. Test the default order
against a sequence where MR IIDs do not sort by creation time. Check the
compact MR projection separately. Read full and single-item pages through
the empty tail, including a search whose matches are separated by unrelated
tasks. Test the group path with a percent-encoded subgroup separator.

Count all issue states for the visible projects, including a request with
`state=closed`. CE's statistics endpoint ignores that list filter.
Requery the list with the remaining filters to verify each count. Check
the effect of confidentiality, assignment and filtering by author. Use a
real comment and a closing MR as controls for participants and `closed_by`.
The spare issues exercise both denied and successful deletion. Check the
parent after each attempt and repeat the absence checks after restart.

There are 322 initial steps and 311 repeated reads. The restart compares
the ordered projections and private response digests. A missing route,
schema difference, extra row or changed aggregate stays visible by role
and phase. Only projections are exported. This is a local diagnostic.
The CE comparison and the paired transfer legs remain outstanding.

## Private review drafts and resource events (W04 and W05)

Use `--drafts` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_drafts --timeout 90`
for offline controls. The 15 routes have separate cases for the owner,
Maintainer, Reporter, outsider and anonymous caller. Two private projects
share an issue IID and an MR IID. The Reporter uses the encoded project
path. This plan covers ordinary drafts without a diff position.

Create identical draft text as three authors. Check each private list by
ID and author without imposing an order. Test attempts to edit, delete
or publish another author's draft and to substitute the other project.
Edit one draft, delete another, publish one individually, then submit two
together with a summary. Retry stale actions. Keep a new unpublished
draft per author through restart.

Read the MR and its comments independently. Compare the public count,
stable IDs, parent, author and exact text before and after publication.
An `alternate` difference records a visibility or identity mismatch.
A separate `threads` difference records a mismatch in discussion state.
The pinned CE `spec/requests/api/draft_notes_spec.rb` expects a resolvable
discussion for a published draft without a position. A bulk summary is
a plain note. Check these expectations even after a successful 204.

Add and remove a label, close and reopen both parents and assign and
remove an MR milestone. Verify each edit through a second reader.
Use only event IDs returned by the five validated histories. Stop if a
fixture cannot supply both transitions. Verify event detail against its
collection and reject lookups in the other project. Check MR histories
as complete lists, one-item pages in the observed order, empty tails
and invalid page sizes. The existing issue list routes remain controls.

The 247 initial requests end with 161 reads repeated after restart.
Additional checks read the public notes, MR or event list on 51 initial
steps and 33 restarted steps. Only verdicts enter the review package.
No live CE comparison or transfer runs are implied.

## Merge request reviews and contextual commits (W05)

Use `--approvals` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_approvals --timeout 90`
for offline controls. This plan adds 14 routes for the owner, Maintainer,
Reporter, outsider and anonymous caller. Two private projects share an
MR IID. Test the Maintainer's denied deletion in the second project and
let the owner delete a spare MR in the first. Verify both results after
restart. The existing MR detail and repository commit routes serve as
controls and retain their original cases.

Assign a reviewer, reference a closing issue and approve the initial
revision as two different people. Check timestamps, reviewer state,
withdrawals, duplicate attempts, user-specific eligibility and the exact
approver set. Advance the source branch while the author's approval
remains. CE's `Approvable` checks approvals on the MR. The documented
setting for removing approvals after new commits applies to Premium and
Ultimate. Test retention as a CE expectation pending a live comparison.
A stale approval attempt must return 409 with the current head. Approve
the revised commit as the Maintainer and check both the parent GET and
`git ls-remote` against the known fixture revisions.

Keep contextual commits on their own branch. Verify commit ancestry
on creation, then test the cached GET representation with null parents
and the additional `CommitWithLink` fields. Cover the 20-entry limit,
an unknown SHA, duplicate addition and repeated removal. Verify the
exact hunk and paths on `/changes` with and without unified diff headers.
Check the full participants set before walking pages in the returned
order. Validate list filtering, one-item pages, empty tails, total counts
and same-origin pagination links.

The 161 initial requests end with 98 reads repeated in a fresh process.
There are six extra MR detail and Git checks initially and three more
after restart. Only verdicts enter the review package. This plan has no
project bot for a successful `reset_approvals`, no Workhorse comparison
for `raw_diffs` and no paired CE evidence. Those obligations remain open.

## Personal queues, subscriptions and issue links (W01, W04, W05 and W06)

Use `--subscriptions` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_subscriptions --timeout 90`
for offline controls. This plan covers 14 routes for the owner, Maintainer,
Reporter, outsider and anonymous caller. Two private projects each have
an issue and a merge request with IID 1. Link the issues across projects.
Check the other issue from each list, preserve source and target orientation
on both detail paths, reject duplicate links and delete a second link.
A third issue in the same project must never expose the surviving link.

The author starts subscribed. A Reporter can mark a merge request as a
to-do but lacks the update permission required to subscribe to it.
Exercise state transitions and empty 304 retries. Check the subscription
flags through both parent GETs for each member before and after restart.
The CE default for `work_item_legacy_url` is off. Expect ordinary issue
links under `/-/work_items/` and merge requests under `/-/merge_requests/`.

Check pending and completed to-dos by ID, target, author, timestamps and
project. Traverse one-item pages through the empty page and check combined
author, group and project filters at a page size of 100. Verify the default
pending filter, invalid pagination, action and target filters, foreign IDs,
single-item retries and bulk completion. Each actor has a distinct final
queue. For `GET /user_counts` include both open merge requests without a
reviewer in the author's assigned counts, as in `User#assigned_open_merge_requests_count`.
Changing only one Reporter's count on HTTP 200 must leave a role-specific
route gap.

The checks use the required fields in the pinned issue, merge request
and link schemas for these unassigned fixtures. They also check the
to-do and user count entities. The plan makes 183 initial requests and
repeats 43 reads after restart, plus six parent GETs in each phase.
Only the local process handles raw responses. The package retains
verdicts and leaves the six paired legs blocked.

## Branch and tag mutations and protections (W03)

Use `--protections` with `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_protections --timeout 90`
for offline checks. The 16 routes cover branch and tag creation and
deletion, merged branch cleanup, both legacy protection methods and nine
protected branch and tag operations. The private project has an owner,
Maintainer and Reporter. Check outsider and anonymous requests as well.
Use numeric and encoded project identifiers and nested names. Create
branches and lightweight tags with identical names on different commits.

After each repository mutation, including rejected requests, verify the
exact names and object IDs of all heads and tags with `git ls-remote`.
For each accepted cleanup, start with known merged ancestors. Allow at
most 40 reads within ten seconds, passing the remaining time to Git.
Only the selected obsolete branches may disappear. A moved tip, a
reappearing ref, a missing protected ancestor or deletion of another
name at the default tip is a `refs` failure even on HTTP 202. The second
cleanup gets a fresh obsolete branch. The final seven refs must survive
restart. The driver never contacts a remote outside its local fixture.

Check the protected rule and access IDs, per-role permission levels,
descriptions and force-push setting. Cross-check legacy updates through
the rule endpoint. The pinned APIs do not promise a sort order for
protected refs. Compare the full set before checking the single-item
pages against its order, including filtered and empty pages. The tag
creation example in `doc/api/tags.md` documents a null message on
lightweight tags. For readback use the empty Gitaly message checked in
[the Git content suite](git_content.md). The shared tag schema permits
both values. Recheck the distinction on live CE.

The schedule contains 149 initial requests and 51 repeated reads from a
fresh process. Fifteen additional GETs per phase verify the branch or
tag behind each surviving and removed protection. A mismatched response
is an `alternate` difference for that role. The package records verdicts
without raw refs or response bodies. Local evidence leaves all six paired
legs blocked.

## Commit, issue and merge request discussions (W03, W04 and W05)

Use `--discussions` with both `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_discussions --timeout 90`
for the offline controls. The 22 new operations cover eight commit
discussion routes, posting a commit comment, nine issue discussion routes
and four merge request discussion note routes. Existing merge request
creation and reply selectors supply the fixture and retain their bindings.

The owner and Reporter start separate threads, reply, edit and delete
notes in a private project. The Reporter uses the encoded project path.
Use a second commit and another project with identical issue and merge
request IIDs to check parent isolation. Check outsider and anonymous
requests, missing fields, denied edits, retries and deleted notes. On the
issue, read back a denied resolution before the owner resolves, retries,
reopens and resolves the thread again. Check every member, resolver and
timestamp. Commit threads omit resolution fields. For a single note,
the pinned `Discussions` GET delegates to `NotesHelpers#get_note` with
the parent and note ID. A different discussion ID on the same parent
therefore has a separate expected result from a different parent.

The driver sends 150 requests and repeats the final 78 reads after
restart. Verify ordered pages through the empty tail, maximum page size,
links and totals. Check the fields exposed by the pinned CE entities for
these non-diff notes, including import metadata, command changes and
conditional fields. The commit comment schema permits a null avatar.
Twelve additional GETs per phase check ordinary notes and the two
commit comment lists, including authors and edited text. Preserve
`schema` and `alternate` differences even on HTTP 200. Only the local
process compares the response bytes across restarts. The review package
contains projections and leaves all six paired legs blocked.

## Project snippet discussions and awards

Use `--snippet-notes` for both the local driver and the tag binding
commands. The private project contains two snippets with the same title.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_snippet_notes --timeout 90`
for the offline controls.

Exercise the 21 W06 note, discussion, reply and award routes as owner,
Reporter, outsider and anonymous. Verify a standalone note and a thread
with matching text, the authors, reply order, edits and deletions. Compare
the individual and nested reads with every page and the empty tail.
The Reporter uses the encoded project path. For awards, check the target
type and ID as well as the actor. A snippet and its note can both have
the same emoji and even the same numeric award ID. Replacing the note
award with the snippet award must fail even if the request returns 200.

The setup and 120 initial requests run in a disposable local cluster.
After a process restart repeat the final 61 reads without reissuing any
writes. Keep missing child routes and failed edits visible. If a parent
cannot be created, stop before assigning results to dependent requests.
Discard the private data after capture. Bind the projections to the
locked routes and all six legs without granting behavioral credit.

For notes on snippets the CE Note entity emits a null `noteable_iid`.
The generic array schema in `public_api/v4/notes.json` requires an integer
when that property appears. The list projection records this conflict
under `schema` separately from the entity check. Run the full schema
validator on the private arrays independently. Confirm permissions,
ordering, pagination parameters and error envelopes on live CE before
using the results in a paired comparison.

### Global and project template catalog (W06 and W07)

Use `--template-catalog` on both `rest_local.py` and `rest_tag_bindings.py`.
This mode checks ten GET routes across owner, reporter, guest, outsider
and anonymous requests. It uses a private project, a numeric ID and an
encoded project path. Each pass makes 510 requests including an empty
page after the last result, license popularity filters, missing names,
literal and encoded plus signs, and permission checks. Repeat the same
reads after restarting the application. Bind all 50 route and role cases
separately so one changed template remains visible in the route gaps.

Read Dockerfile, gitignore and CI template blobs from the pinned CE commit.
Follow only CE's three known gitignore aliases, within the same Git tree.
Compare listing order, page headers and links. Compare names as well as
content on selected lookups, including aliases with identical bytes.
CE lists 71 CI templates. The finder checks exclusion patterns against
the full path for a list but the bare name for a lookup. This allows
Android.latest, OpenTofu.latest and both Browser-Performance variants to
resolve by name. SAST uses an additional lookup directory.
GitLab's global route excludes plus signs while the project route accepts
them. The project list uses key and name even for licenses. Global license
lists and both license detail endpoints use the full license shape.
MIT and AGPL exercise escaped holder and project names and the UTC year.

The Licensee dataset is external to the CE source tree. The 46 licenses
are pinned separately to the anonymous API snapshot in
`src/v4/templates/licenses.json` at `1bdb5aa5607b20e08375543e64a3f6d297af6aba`.
This fixture is shared with the candidate. A matching snapshot cannot
establish independent license data parity. The CE API source, request
specifications, schemas and ordered catalogs are checked by digest.
Keep responses and generated reviews outside the checkout. This scenario
does not exercise custom instance templates, repository issue and merge
request templates or a live CE application. All six legs remain blocked.

### Work items under the default CE feature flag (W04 and W05)

Use `--work-items` with `rest_local.py` and `rest_tag_bindings.py`.
The GitLab FOSS 19.6.2 source ships `work_item_rest_api` disabled.
The benchmark checks the flag file, API helpers, endpoint classes and
request specifications at the pinned revision. For each of the project,
group and namespace mounts, 30 operations authenticate before checking
the flag. Anonymous requests must return 401. Authenticated requests
must return 404 even for the owner. Compare the exact JSON error as well
as the status so an unrelated fallback can remain visible. These 90
routes have denial cases only. An identical 404 cannot establish that
an endpoint is implemented. An enabled-flag run remains outstanding.

The list endpoint at each mount works independently of this flag. Seed
three private issues including two with the same title, plus a discussion
with a real note. Resolve requests using the actual project and group IDs,
encoded paths, issue IIDs, child IDs and discussion handles. Check the
fixture from the separate issues API before and after the probes on both
starts. All writes target the disposable installation only.

Exercise owner, reporter, outsider and anonymous requests. Compare the
ordered default fields including global IDs, the empty closed filter,
size limits, malformed cursor and explicit offset refusal. Traverse
forward and back by cursor. Rebuild requests on the original owned
endpoint and never follow a supplied URL. Check the next link, cursor
headers, filters and absence of offset counts. A missing continuation
cursor blocks traversal. Repeat all 252 reads after the 420 initial
requests. The 372 role and route cases preserve the default flag state.
Keep missing operations, other response differences and the six blocked
legs visible. No enabled-mode coverage or paired pass follows from this
single-engine experiment.

## Feature flag audiences and settings (W10)

Use `--feature-audiences` with both `rest_local.py` and
`rest_tag_bindings.py`. Check the 17 required keys against the locked
CE source. Run the focused tests with
`python3 -B scripts/compat.py run compat.benchmark.test_rest_feature_audiences --timeout 90`.

The owner seeds a list in a separate private project. The two lists in
the target project must have distinct global IDs and project-local IIDs.
Use the IID in a list path and the global ID in a flag strategy. A missing
or ambiguous handle blocks dependent requests. Change the members while
the strategy is attached. Check the attempted removal, the new membership
through both endpoints, the scope, pagination with filters, the disabled
flag and the deleted controls. Check the private group and its roles on
both starts. After raising the management threshold to owner, the
maintainer must still read flags but lose list access and writes.

The driver runs 87 initial requests and repeats the last 32 reads after
restart. The 60 route and role cases include five anonymous Unleash
denials. No client instance is provisioned. Successful registration,
metrics, SDK consumption and rollout evaluation remain untested.

The pinned public v4 flag schemas and the API entities define the
expected shape. Check the exact keys, nested types, lengths and timestamps
of these fixtures. This is a stricter projection for the seeded rows than
the optional schema fields. Standalone list and settings checks use the
CE entities. Replay validates the stored projections and plan. Keep raw
bodies, account data and tokens out of the report. An unchanged restart
can still contain differences. All paired legs remain blocked.

## Time entries on issues and merge requests (W04 and W05)

Select `--issuable-time` for `rest_local.py` and `rest_tag_bindings.py`.
Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_issuable_time --timeout 90`
for offline controls. This fixture uses the default working calendar,
including eight hours per day and five days per week.

Create a private issue and an open merge request with the same project-local
number and different final totals. Record a commit on the source branch
with CI disabled. The pinned Reporter role has `admin_issue` but lacks
`admin_merge_request`. Check the four writes as Reporter on the issue
and the four refusals on the merge request. Guest can read the issue and
cannot change the time. Verify hidden resources separately from missing
IIDs and check anonymous GET and POST behavior independently.

The 79 initial requests exercise the ten time tracking routes. Repeat the
last eleven reads after restart. Check zero, malformed and negative
estimates, time subtraction, overdraft, reset retries, exact seconds and
human-readable values. On each successful statistics read, independently
request the parent issue or merge request and compare the project, ID,
IID, state and embedded statistics. A mismatch appears as `parent`
even when the statistics endpoint still returns the right values.
Supplementary parent reads add no route votes.

The public v4 issue and merge request schemas place the names of the four
fields directly under `time_stats`. They do not enforce a JSON Schema
`properties` constraint there. Check the exact projected fields against
the pinned entity and formatter. Retain the difference between projected
shape and value. The local run gives no CE or exchange credit.

## Deployment records and freeze periods

Use `--deployment-windows` with the local runner and both binding commands.
The disposable private project starts with a README and no automatic
deployment. The driver reads the real main commit on each boot. It posts
deployment metadata to the API. It never schedules a deployment.

A maintainer registers a running deployment, the owner completes it and
retries creation with the same revision and status. Check that the retry
returns the original deployment, that running and current deployments
cannot be removed, and that superseding one allows removal. Exercise a
failed deployment in another environment. Check numeric IDs separately
from IIDs, the creator, null job, branch, environment and status.
The public deployment schema omits the environment documented in the CE
entity. Check the environment separately. The deployment review route
belongs to W05 and covers the empty association only.

Create freeze periods in UTC, partially edit one across time zones,
try an invalid cron and remove a different entry. Read both resources by
ID and project path, including denial, filtering, final and empty pages.
Repeat the last 40 requests after restart. A missing creation leaves a
visible failed step. Follow-up requests for that record use a missing
ID instead of another fixture. The local run grants no paired credit.

Run `python3 -B scripts/compat.py run compat.benchmark.test_rest_deployment_windows --timeout 90`
for the offline controls.
