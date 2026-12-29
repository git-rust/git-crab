# W02 private project and group lifecycle

This first [T02](rest.md) client follows one private nested project, a
personal project and a separate explicit-false creation. Run it with an
[F01 scope](inventory.md), a local GitLab FOSS CE checkout pinned to
19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d`, Linux, Python 3.12,
Git, PostgreSQL 17 tools and a trusted GitCrab binary. Take the expected
digest and source revision from the build job. Keep output outside all
three input directories. Do not supply an existing server or database.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_projects
python3 -B tests/compat/benchmark/projects_local.py \
  --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_SHA256" \
  --source-sha "$SOURCE_SHA" --scope "$SCOPE" --ce-source "$CE" \
  --out "$WORK/w02.json"
```

The command creates a new PostgreSQL cluster on a Unix socket and temporary
repository storage. A child GitCrab serves loopback only. The driver uses
synthetic users, proves the server digest via /proc on both processes and
rejects redirects by using direct HTTP to the supervised socket. It stops
the first child before restarting on the same port with the same database.
No CE code runs. Secrets, raw responses and child logs stay out of the report.

## Read the evidence

Each selector can be reproduced by replaying the complete fixture, then
selecting the step by its stable name. The report retains the original
domain assignments by kind and ID, the corresponding legs from the locked
plan and the distinct REST routes actually requested. Scope, declared binary
source and driver commits are separate inputs. A declared source SHA alone
does not authenticate a build.

| Selectors | Expectation |
| --- | --- |
| create, initial | Private parent and child, numeric IDs and encoded paths, disabled builds, distinct projects, namespace and runner defaults |
| denied, reporter | Unrelated and anonymous users receive 404. The inherited Reporter can read, gets 403 on editing, and the original description survives. |
| inherited, promoted | Reporter inherited at 20, direct project Maintainer at 40. Compare direct and effective member detail, then lists filtered by user_ids before pagination. |
| edit | Owner updates description, followed by a fresh GET through the encoded project path. |
| strict, restore | Disable shared runners at the root and inspect descendant groups and projects. Reject enabling under a strict parent, then restore and reread. |
| on, null, off | Compare explicit booleans independently of builds. Record explicit null and the following GET for review. |
| initial.verify, restart.verify | Repeat ID and path reads, saved description, direct and inherited levels, list filters and outsider denial. |

The ten RSpec anchors in projects.py are checked against the pinned source
and recorded with blob IDs. They guide individual projections, including
the default and override rows from Projects::CreateService. This driver
does not execute the full Ruby examples. A project PUT with explicit null
has no confirmed reference here. It cannot count as a successful contract.
Missing, null, true, false and unexpected field types are separate values.

The summary counts steps, including repeated observations, never distinct
bugs. Related issues #747 and #748 cover the project and group member
filters. #840 and #850 track group and project runner settings. A missing
flag remains a difference while independently validated identities still
allow unrelated checks. If a parent, membership or strict-policy write fails,
its dependent steps stay blocked. Compare restart_drift with the per-step
differences. Identical wrong results across restarts are still wrong.

Exit 2 indicates setup or transport failure. Exit 1 indicates a difference,
blocked dependency or changed restart observation. Exit 0 only describes
the locally asserted slice. The single-engine probe never awards paired
passes. Opposite-origin writes, swaps, conversions, rollback, Runner
eligibility, UI, transfers, imports, deletion and restoration remain
pending. Unexercised W02 assignments remain in the register for later work.

## Membership lifecycle

Append `--membership` to the command above to extend the same private
hierarchy with a second member. Keep a single combined W02 report for
the route inventory. The original reporter and the project owner provide
independent readback controls. The actor named `labmaint` starts with
no access. The fixture alias `maintainer` identifies this account throughout
the journey, even while its actual role changes.

| Owner action | Effective project level | Direct project level |
| --- | ---: | ---: |
| No grant | absent | absent |
| Add group Reporter | 20 | absent |
| Promote to group Developer | 30 | absent |
| Add direct project Maintainer | 40 | 40 |
| Reject invalid project level 13 | 40 | 40 |
| Lower direct grant to Developer | 30 | 30 |
| Remove direct grant | 30 | absent |
| Remove group grant | absent | absent |

For every state read the direct parent, direct child, inherited child,
direct project and effective project membership by user ID. Recheck
project visibility as the changed user by numeric ID and encoded path.
A successful deletion requires HTTP 204 with zero response bytes.
All writes use the fixture owner's session. The driver accepts DELETE
only for the selected fixture account on a numeric group or project
member endpoint. No writes follow the final removal.

The 77 added observations include a final read on each server process
without reapplying grants. The `membership` summary separates those
observations from the complete W02 result. For a dependency failure,
consult the blocked steps and the stage at which a difference occurred.
Thirteen extra anchors bind the scenario to the pinned CE membership API
and its RSpec examples, including update status and level, nested member
lookup, invalid level rejection and delete effects. The original group
and project records are checked via REST. A direct database swap, CE HTTP
comparison, token expiry and performance remain outside this diagnostic.

## Optional access requests

Append `--access-requests` to the local driver command above with a new
output file. This includes `--membership`. Run the additional offline
controls with `python3 -B scripts/compat.py run compat.benchmark.test_projects_access`.

The driver creates a public top-level group and a separate public personal
project inside the same disposable loopback instance. Both applicants start
outside these objects. The fixture labels `outsider` and `maintainer`
identify accounts across the run. Only the second applicant should obtain
level 40 after approval. No grants are reapplied at restart.

Both applicants must read the same public source by ID. The checks bind
ID, path and visibility before a queue denial counts, including on fresh
reads after restart. An inaccessible or private source blocks the public
contract. For both resources the owner tries to decline and approve absent requests
before either user applies. The owner checks the requester's identity,
state and nonempty request timestamp against the single pending row and
the pagination headers. A duplicate request should return 400. The owner
declines the first application with an empty 204, then approves the second
with 201. Only the first applicant's request on the two newly bound IDs
can be deleted in this phase. Repeat reads on both processes check the
final empty queue, direct memberships and access to public and private
queues. The report omits timestamps, user identifiers and raw responses.

The 23 additional source anchors use
`spec/requests/api/access_requests_spec.rb` in the same pinned CE tree.
For POST the expectation follows line 115 (201). The endpoint description
in `lib/api/access_requests.rb` advertises 200. A live CE comparison remains
outstanding.

Consult the `access_requests` subtotal together with individual selectors.
For example, GET returning an empty list and an unknown endpoint returning
404 cannot demonstrate a successful decline or approval. A failed POST
is a difference and dependent decisions stay blocked. A clean queue still
allows an independent second applicant. Calling a route only establishes
that a request was sent. The probe grants no paired or swap credit.

## Optional sharing

Use `--shares` for direct membership and sharing. Combine it with
`--access-requests` for all three optional paths. Use a fresh output path.
Exercise the extra offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_projects_shares`.

The owner creates an independent private group and grants the synthetic
`maintainer` account level 40 in that recipient group. A level 30 link with
a fixed synthetic expiration grants indirect Developer access to each
source in turn. The owner checks both the invited and receiving listings,
duplicate conflicts, the direct and effective member APIs, and project
group search. The recipient member separately attempts to read each
private source.

The driver removes the root group link, then shares and unshares the
nested project from each side. The receiving owner is the separate
synthetic `outsider` actor. The probe requires level 50 in the recipient
and effective level 30 in the source before that actor can unlink it. A separate link to the private personal project remains
active. Fresh reads on both processes must show this one shared project,
no group or nested project access and unchanged level 40 in the recipient.
DELETE is restricted to the synthetic links. All objects disappear with
the disposable cluster.

The `shares` subtotal includes dependent checks marked blocked on failed
setup. Thirty-one source anchors cover linked access, share and invitation
responses, pagination, projection of shared groups and link removal.
An observed status and a successful exchange are separate counts. No
jobs run. Runtime expiry, live CE, throughput
and both swap directions remain untested here.

## Optional runner policy

Run a separate nested group in the same disposable lab with
`--runner-policy`. The builds feature must stay disabled on every project.
This option can run independently of the membership and sharing extensions.

```sh
python3 -B tests/compat/benchmark/projects_local.py --runner-policy \
  --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_SHA256" \
  --source-sha "$SOURCE_SHA" --scope "$SCOPE" --ce-source "$CE" \
  --out "$WORK/w02-policy.json"
python3 -B scripts/compat.py run compat.benchmark.test_projects_policy
```

The `policy` selectors start with a project that omits the switch and
two more that explicitly request true or false. The owner disables the
switch on the control, updates only its description, then enables it.
Check a fresh encoded-path GET after each write. An omitted setting must
preserve the previous value. A separate project receives an explicit
null. Keep this response and its readback under review, since the nil
case in the CE create service omits the parameter entirely. Unexpected
HTTP statuses still count as differences.

The group switches to `disabled_and_overridable`. Confirm the write by
path before testing the disabled default and explicit override on two new
projects. A failed transition blocks both creations. A missing setting
stays a difference while an independently verified project identity can
still support role and runner checks. Repeat group and project reads by
ID and path after restarting GitCrab.

The inherited Reporter must have level 20, cannot change the switch or
register a project runner, and cannot list runners. The non-admin owner
must be denied instance registration. The owner registers a synthetic
project runner and verifies its registration with the coordinator. A
fresh private cluster has no instance runners. Both before and after the
restart the project filter must return exactly that registration and
the instance filter must return an empty page. Compare IDs, type, scope,
paused state and pagination by both project addresses. A project runner
returned for `type=instance_type` is a difference. The report stores only
the type from an allowlist and omits the registration credential.

See the `runner_policy` subtotal and `supplemental_w07r` for the three
borrowed REST routes. No job is requested and no executor runs. The
filter and registration controls establish visibility only. Actual
assignment to an instance runner, paired CE behavior and database swaps
remain unverified.
