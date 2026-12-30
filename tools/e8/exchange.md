# Test a two-way database exchange

The evaluator reports direct schema compatibility, two-way conversion and application replay separately.

Run this on an isolated Linux test machine. Use only a **disposable, entirely synthetic** Omnibus instance. The exchange command creates and deletes projects and a private group, runs shell jobs, stops all Omnibus writers, copies both databases and their storage, and starts the CE services again. The copies contain credentials. Protect them like the original systems. Keep all working directories outside the source tree.

## Set up the lab

For a new paired exchange, select the final server build and [check its
migrations](#check-the-server-before-changing-the-lab) before creating users,
issuing tokens or stopping clients. The direct probes alone do not require
reverse conversion.

Fetch the [CE helpers](../../tests/compat/README.md#set-up-the-ce-helpers) with `git submodule update --init tools/ce` before stopping any services.

Export `CE_CHECKOUT` and point `E8_GRAPHQL_MODULE` at the directory containing GraphQL.js 16.11.0. The default is `$CE_CHECKOUT/node_modules/graphql`. Both rounds run the [pinned server queries](project-queries.json) with the project owner and an outsider. The client expands fragments from the CE git objects and drops client-only selections through the same loader as the schema inventory. It checks each document digest, compares selected private data with the fixture or REST response, then verifies the exact outsider response. Only statuses, verdicts and document digests enter the report. A missing client or a changed document fails its checks.


Use the [paired workload prerequisites](../e7/README.md) with the pinned amd64 GitLab CE 19.6.2 image. Provide absolute paths in `FORGE_STOCK_ASSETS_DIR`, `GITLAB_RUNNER`, `CHROMIUM`, `E7_REGISTRY_BIN` and `E7_CE_CREDS`. Use the complete [CE browser package](../../docs/ce-assets.md) and four dedicated confirmed users. The owner needs permission to create private projects, groups and project runners. Give each user an API token. Disable outgoing email. Use the same cgroup limits on both sides. Ensure there are no other clients or builds running.
Check the [isolation manifest](#check-lab-isolation) before starting services.

Install Git LFS, jq, OpenSSL, curl, PostgreSQL 17 tools, Node.js, Playwright and pngjs. Both GitLab CE and Forge must allow the exact test webhook origin `http://127.0.0.1:39623`. On CE, add only this address and port to the outbound allowlist during lab setup. Forge receives that setting from the benchmark. The two receivers bind the same loopback port in separate network namespaces. Keep host loopback ports 18446 through 18459 free. Docker publishes only CE's internal port 8080 on 127.0.0.1:3457.

Set `CE_CHECKOUT` to an absolute path to the GitLab FOSS clone containing
`1d622aeef067af01274e9569ac3760c8c15c7e1d`. The [QA client](qa.sh) extracts
the pinned sources into a private directory on each side. It needs Ruby 3.4,
Bundler with the gems from that revision's `qa/Gemfile.lock`, GNU tar and
timeout, matching Chromium and ChromeDriver versions and NSS `certutil`.
Set `NATIVE_QA_RUBY` and `NATIVE_QA_BUNDLE` if Ruby and Bundler are outside
`PATH`. Keep the QA clients' browser profiles and logs private. The clients
use the disposable Owner account and compare its SSH keys, projects and snippets
before and after each suite. Start with no personal snippets on this account.

Set `E7_CE_CONTAINER` to the disposable container name. Confirm its identity and supply its full ID separately in `E8_DISPOSABLE_CE_ID`. The driver checks the image, the published port, the resource limits and the set of running services. It checks the ID again before selecting the container for the run.

```bash
docker inspect -f '{{.Name}} {{.Id}} {{.Image}}' "$E7_CE_CONTAINER"
cargo build --locked --release --bin forge-server --example e7 --example e8 --example e8_ci
cargo test --locked --release --example e7 --example e8 --example e8_ci
target=$(cargo metadata --no-deps --format-version 1 | jq -r .target_directory)
export FORGE_BIN=$target/release/forge-server
export E7_EXE=$target/release/examples/e7 E8_EXE=$target/release/examples/e8
export E8_CI_EXE=$target/release/examples/e8_ci
export E8_FORGE_SHA=$(git rev-parse HEAD)
umask 077
lab=$(mktemp -d "$HOME/forge-e8.XXXXXXXX")
export E7_RUN=$lab/run E8_CHECKPOINT=$lab/checkpoint
```

Record the commit that built the server in `E8_FORGE_SHA` if you use a previously built candidate. Both rounds must use the same server revision and executable digest. The driver checkout may differ from the server revision. Keep the driver at the same commit across rounds. The evaluator checks both identities before admitting writes and again when reading the final report.

Put the measured databases and repositories on disk. A separate private tmpfs can hold `E8_CHECKPOINT` if it fits both dumps, the storage archives and the restored PostgreSQL clusters.

For `--access-log`, select the exact server tested by the isolated access job
before starting round A. That job builds a debug executable. Keep the release
examples above and reproduce the job's build in a clean, trusted checkout
with the same toolchain. Set `APPROVED_REVISION` and `APPROVED_BINARY_SHA256`
from the independently verified job. Stop if the bytes differ, even at the
same commit. Any resulting measurements apply only to that debug build.

```bash
set -euo pipefail
revision=$(git rev-parse HEAD)
changes=$(git status --porcelain)
[[ $revision == "${APPROVED_REVISION:?}" && -z $changes ]]
CARGO_TARGET_DIR="$PWD/target" CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 \
  cargo test --locked --test server --no-run
server="$PWD/target/debug/forge-server"
[[ -x $server && $(realpath "$server") == "$server" ]]
[[ $(sha256sum < "$server" | cut -d' ' -f1) == "${APPROVED_BINARY_SHA256:?}" ]]
export FORGE_BIN="$server" E8_FORGE_SHA="$APPROVED_REVISION"
export APPROVED_REVISION APPROVED_BINARY_SHA256
```

## Check the server before changing the lab

Use the commit that built the selected server, including any `--access-log`
override. The [reverse converter](reverse/README.md) accepts complete SQLx
histories ending at 284–311 or 315–320. Beyond 320 the candidate check
requires the exact migration tree for 387 or 395. The restored database
must match all 336 or 343 checksums respectively. There is no migration 393.
Versions 321–386, 388–394 and all versions above 395 fail the check.

From 302 onward, both migration state tables must exist and be empty.
The converter guide lists the additional fixture checks for each version.
Passing preflight only admits a build to the rehearsal. Both transfers,
restart checks and round B still need to run.

The [original migration 320 build](https://github.com/git-rust/git-crab/commit/a71ff5052bbda0a63fd10941b22b51a9fdffa3ce)
fails the history check. It lacks migrations 311 and 315 through 319.
The [direct probe](direct.sh) requires the [project ID check](https://github.com/git-rust/git-crab/commit/c49e1038fcde9a520c4f28d59d93cf165d234356)
added at migration 322. [Forward conversion](forward-ci.sh) requires
[`import-ci-history --preflight`](https://github.com/git-rust/git-crab/commit/d93dfaf53fb0909e210fd511f32733cb9a42a2d5)
added at migration 351.

Point `FORGE_BIN` at the trusted executable and `E8_FORGE_SHA` at its exact
build revision. Verify the binary digest against the build record. Repeat
this step if either value changes. Fetch the server revision in the driver
checkout if needed. Keep the driver at its own commit.

Export `APPROVED_REVISION` and `APPROVED_BINARY_SHA256` together from the
verified build record. If either is set, the driver checks both before
running the server CLI. A fresh `E8_CAPACITY=1` run requires both. An
ordinary check or run can omit both. A checkpoint restart checks the
server revision and digest saved in round A even without the pair.

With `E8_CAPACITY=1`, the check also reads the host cgroup limits and the
counters required by the sampler. Run `python3 -B tools/e8/capacity_sample.py --check-host`
to check them independently. This produces no measurement.

The check reads the migration tree and runs the server's
`import-ci-history --help` to check for `--preflight` and
`--preserve-source-ids` without contacting CE. It cannot confirm the
executable's provenance or exercise the direct probe. Stop on any error.

```bash
bash tools/e8/paired.sh --check-candidate
```

At startup and on `--from-checkpoint`, the driver checks the importer
again. If its checkout lacks the server revision, it warns and defers
only the schema check. To resume, use the driver commit recorded in
round A. The driver checks this commit before contacting the lab on
`--from-checkpoint` and again before round B. A direct `resume.sh` also
checks the server revision and executable digest against round A before
checking clients. It rechecks the digest before starting the restored
server and after the inherited reads. Keep the checkout clean
because a commit ID cannot identify uncommitted changes.
The restored checkpoint must always pass the full migration checksum and
data inventory checks. Run `bash tools/e8/test-paired-schema.sh` to exercise
both startup paths with synthetic migration histories.

## Check lab isolation

Run `bash tools/e8/paired.sh --check-isolation MANIFEST` to validate the
declarations without starting services. Use a regular file owned by your
UID with no group or other write access. Export its absolute path as
`E8_ISOLATION_MANIFEST` to repeat the check on startup and
`--from-checkpoint`. The `--check-candidate` command ignores this variable.

Replace the example paths and IDs with values verified on the lab host.
Use absolute paths to existing directories outside the checkout. Each
directory must have mode 0700 and belong to its declared `uid`. Neither
directory may contain the other. Use distinct storage IDs, equal limits
and disabled external mail on both sides.

```json
{
  "version": 1,
  "ce": {
    "uid": 1000, "directory": "/srv/e8/ce",
    "recipient": "http://127.0.0.1:39623", "network_namespace": 4026533011,
    "external_mail": false, "limits": {"cpu_max": 2, "memory_bytes": 8589934592},
    "storage": {"db": "ce-db", "git": "ce-git", "registry": "ce-registry", "keys": "ce-keys", "recipient": "ce-receiver"}
  },
  "forge": {
    "uid": 1000, "directory": "/srv/e8/forge",
    "recipient": "http://127.0.0.1:39623", "network_namespace": 4026533012,
    "external_mail": false, "limits": {"cpu_max": 2, "memory_bytes": 8589934592},
    "storage": {"db": "forge-db", "git": "forge-git", "registry": "forge-registry", "keys": "forge-keys", "recipient": "forge-receiver"}
  }
}
```

The shared webhook address requires two distinct positive integer
`network_namespace` values. Use the Linux inode of `/proc/<pid>/ns/net`
for a process in each receiver's namespace. Before round A, verify actual
isolation of the stores, mounts, keys and receivers against the manifest.

## Freeze the scope before round A

Keep CE authoritative. After the candidate check, save the full
[inventory and plan](#check-a-candidate-against-the-pinned-inventory)
unchanged. For [each scope](#record-each-decision), record the required
IDs, actors, routes, operations, volumes and exclusions. Retain the full
denominators alongside any subset. Include the four-project workload and
both rollback points. Leave `target_ms` null until the operator approves
a downtime target.

Record the clean server and driver commits, binary digest, CE revision and
image digest, enabled services, topology, host limits and actual client
versions. Save the SHA-256 of the frozen scope record with the run ID.
Keep it separate from `candidate.fixtures_sha256`, which uses identities
created in round A. A changed scope or build requires a new run.

## Configure the workload

On a shared host, set `E8_BROWSER_CPUS=0,1` to pin the two UI workload clients
and their browsers to distinct available logical CPUs (CE first, Forge second).
This adds 10 to each client's nice value with `taskset` and `nice` throughout
warmup and measurement in both rounds. Without this setting they inherit the
driver's scheduling. The environment report records the choice. Keep the
same setting and CPU order when resuming from a checkpoint. The driver
checks them before conversion and again before round B starts. Application
servers, supplemental checks and timeouts are unchanged.

The timed work item navigation includes Chromium's network idle wait after
the title, description and action button appear. Each application uses the
same rule. A timeout fails the original series, including its throughput and
budget checks. The client can recover once if the initial GET navigation
times out for the owner or outsider, or if GraphQL explicitly reports the
pre-execution validation timeout with no data or error path. Before trying again, the
client verifies the title, description, state, full state event sequence and
outsider denial. It reloads the page before repeating a mutation. Recovery
contributes no new sample. The shared resource window still includes its cost.
An ambiguous result, failed verification or second error stops the workload.
Run `node --test tools/e7/ui-sample.test.cjs` to check those rules.

## Prepare a fresh pair on a previously used lab

You can keep the earlier checkpoints on a disposable Omnibus host. Give each run a new `E8_LAB_SLOT`. Keep that value through setup, both rounds and restoration. Only use this procedure after restoring the previous lab. Check that the old databases are parked with connections disabled and that there is room for two more databases and their repositories.

[Check the selected server](#check-the-server-before-changing-the-lab) before stopping the external clients and proxies. Once the check passes, stop them. Use the same private paths and container ID from setup. Save the original database IDs, storage checksums and Redis snapshot before creating any users.

```bash
export CE_REVERSE_CONTAINER=$E8_DISPOSABLE_CE_ID CE_REVERSE_URL=http://127.0.0.1:3457
export E8_LAB_SLOT=e7$(openssl rand -hex 4)
export E7_LABEL=$E8_LAB_SLOT CHECKPOINT=$E8_CHECKPOINT
export FBASE=$lab/seed
mkdir -m 700 "$FBASE"
export E7_CE_CREDS=$FBASE/creds.json
bash tools/e8/paired.sh --check-candidate &&
  bash tools/e8/fence.sh --stop-synthetic "$lab/fence-original" &&
  bash tools/e8/reverse/fixture.sh --fresh-synthetic &&
  bash tools/e8/reverse/identities.sh --seed-pair
```

The slot holds the original stores until you run `fixture.sh --restore-synthetic` with the converted CE fenced. The benchmark assigns a separate random run ID. Never reuse the seed directory for a conversion. Keep its credentials private.

## Run both rounds

Use the [isolated CE fixture](reverse/README.md) with the original stores parked, slot A initialized and all Omnibus services running. The driver requires an empty project list and the four confirmed non-admin accounts from the E7 setup. Use a new lab path of fewer than 65 characters and a short checkpoint path for PostgreSQL sockets. Install the [forward converter prerequisites](forward.md). Give the pinned Runner only the trusted synthetic CI file. The shell executor runs locally.

```bash
export E8_LAB=$lab/paired
bash tools/e8/paired.sh
```

If both direct probes completed but conversion has never started, keep the original path variables and run `bash tools/e8/paired.sh --from-checkpoint`. This entry point requires a private lab, a fenced CE with only PostgreSQL running, the matching release digest, both original four-project manifests and intact checkpoint digests. It refuses an existing reader, target or second round. Never rerun a workload over a partially written target.

If a client stops during B, keep those samples as an interrupted run. Revoke the test credentials and fence both targets. Save the B folder, both conversion targets, transfer receipts and logs under a separate private path. Keep the original A directories and digests. Park the stopped scratch reader separately. See [retry after an interruption](reverse/README.md#retry-after-an-interrupted-client-run) before choosing a new rotation slot. For the first retry use `E8_B_ATTEMPT=2 bash tools/e8/paired.sh --from-checkpoint`. Both conversions must run again. Never combine samples from different attempts.

After both conversions, run [the receipt checks](test-receipts.sh) with `bash tools/e8/test-receipts.sh`. Expect one valid pair and ten rejected receipts. If the run includes the CI push, expect eight more rejections for altered push evidence, 18 in total. Report only the counts and digests from [the comparison](reconciliation.jq). Keep private identifier maps in the lab.

Inspect the result even if the command returns nonzero. The benchmark rejects any incomplete direction, missing scenario, access discrepancy or strict budget miss. Recompute the verdict offline with the same version of the evaluator.

```bash
jq '{run_id, passed, transfer_modes, failures, budgets, coverage}' "$E8_LAB/b/results/report.json"
"$E8_EXE" "$E8_LAB/b/results/final.json"
```

For diagnosis, `bash tools/e7/run.sh exchange` runs only A and the direct probes. It leaves the conversion verdict pending. Its output lives under `$E7_RUN/results`. The paired driver keeps a separate `a/results` and `b/results`. If it stops between the two, inspect `forward.log`, `ce.log`, `reverse.log` and the two private conversion proofs. A blocked B must never receive a copy of A's samples.

Keep credentials, requests, logs, dumps, screenshots, service configurations and raw results private. Publish only reviewed aggregates. The lab contains synthetic identity and key material even after the benchmark returns.

## What runs

1. **Round A.** The [E7 clients](../e7/phases.sh) prepare four private projects on each side under a shared random label. That label seeds the LFS object and the issue titles. The clients run concurrent warm-ups, a 60-second idle measurement and a common load window. Both sides must finish each workload before the next one starts. The Registry clients synchronize every operation. See the [resource definitions](../e7/resources.md) for what the counters include.
2. **State checks.** Check all branch OIDs, the CI payload and archived job traces, release bytes, access denials and issue history. The CI payload contains the application's own pipeline ID. Each client checks its own expected bytes. The paired comparison uses the common commit, job names, status and verified artifact reads. Record each side's project IDs, pipeline relationship, work item and distinct origin issue. Update the marker twice, reject a nonmember write, delete another issue and compare the resulting list.
3. **Supplemental checks.** Outside timing, wait for the reopening event in Activity and compare raw RGBA hashes for the same work item at 1450 × 940. The hash includes generated names, relative dates and loading indicators. Inspect both private PNGs before attributing a difference to a product defect. Run each additional [case](coverage.json) in parallel. The LFS client pushes a pointer on the Registry project's first branch and verifies the Reporter's checkout. A separate metadata check tests `lfs_enabled`. The hook receivers check the issue and the event history after delivery.
4. **Fence.** Stop the clients, runners, proxies, native server and separate registries. The [write freeze](fence.sh) drains CE, records the ready, retry and scheduled queues, checks outstanding authorization events and compares two watermarks. Keep copies of PostgreSQL, Git, LFS, uploads, artifacts, packages, both registries, Redis and decryption material under the private checkpoint directory. Validate SHA-256 before and after the probes. The timing fields cover this lab's freeze, copy and conversion phases. They cannot establish production RTO or RPO.
5. **Direct interchange.** [Restore](direct.sh) each database on a separate socket in a disposable cluster. Confirm the opposite origin title, project count and migration count. Try the Forge startup path on the CE copy. On the other copy, use CE's ActiveRecord migration context and execute the first pending migration SQL in a transaction. The current schema conflicts happen before either target can use application storage. A zero exit from this internal diagnostic means it reproduced both expected migration failures. The benchmark records both directions as blocked. An unexpected migration outcome aborts the driver.
6. **Converted interchange.** After the schema probes, restore the frozen databases again on private sockets. [Convert CE to Forge](forward.md) and [convert Forge to CE](reverse/README.md) in parallel. Both conversions start with clean targets and separate credentials. Record both original SQL digests. Keep the first subset diagnostic separate from the converted results. The paired driver requires exactly four projects in each restored SQL copy. It rejects incomplete proofs and live traces recovered from another checkpoint. The direct probes compare project and migration counts. They do not compare database sizes in bytes.
7. **Round B.** [Start new client connections](resume.sh) and require two opposite markers, both conversion reports, the original role denials and the inherited object reads. Only then issue keys and enroll runners. Update a marker and delete a snippet created by the other stack. Work on fresh branches and package versions, keep the inherited histories, and check that the issue timeline grows from 44 to 88 transitions. After restarting both applications, verify the changes, old and new deletions and exactly one new webhook response.

Before enrolling runners or issuing keys for a direct swap, compare the
restored API's four project IDs and the marker's ID, IID and project ID
with the opposite source in A. The evaluator checks the IDs again after
the writes along with the work item IID and deleted issue IID.
Each side also records the personal namespace shared by the four projects
and the original group pending deletion under `namespace_ids`. Read both
IDs from the restored API into `proof.namespace_ids` before any writes,
then verify them again after replay. The group created during B has a
different name and ID. Missing or changed namespace IDs block direct
interchange. Conversions can remap global IDs using their verified links.

Use the two independent sources from the same round A checkpoint.
Preflight requires a distinct SQL dump for each origin. Never feed one
converter's output into the other. A successful
restore cannot override a blocked startup, an incompatible schema or an
error from the direct probe. A verified conversion may reuse the restored
dump after a failed direct probe.

For a separate two-version merge request rehearsal with a target branch update and a post-restore push, follow [the history check](review-history.md). It uses fresh copies so the measured Git workloads keep their original refs.

## Check write revocation

The untimed `revocation` case uses the same account and token throughout. On a private project the account first receives 404 for the main branch. The owner grants Developer access. The new member creates a branch from main and reads its commit with `can_push=true`. After a downgrade to Reporter the same commit remains readable with `can_push=false`. Creating another branch must return 403. Removing the member must make both reading and creating branches return 404.

The owner checks that each rejected write left no branch, then deletes the test branch and verifies its absence. Before B writes, the driver checks the restored member lists, denied repository access and the absence of both temporary refs. It repeats these checks for both rounds after restarting the targets. The report requires the expected status sequence on each stack. An identical permission error on both stacks fails the case.

The [credential check](revoke.sh) records the current Git refs and exercises
a temporary SSH key and personal access token. It repeats the requests after
revocation, checks that the original keys and refs still match, then repeats
the denial checks with the original credentials on the converted system.
The client also verifies that a retained Developer key still works.
CE queues removal from `authorized_keys` in `AuthorizedKeysWorker`. If GitLab
Shell immediately denies the repository read, the client logs that denial
and waits up to 60 seconds total for SSH to reject the key. Any returned
refs, successful access or unrelated error fails the check. Writes and
checks after conversion or restart must fail authentication on the first try.

Opening the README can dismiss the file tree hint in CE. Both converters
preserve repository hint dismissals by account, feature and UTC timestamp
and compare them after restart. Unknown features stop conversion. Run
`bash tools/e8/test-callouts.sh` with PostgreSQL tools on `PATH` to exercise
both mappings, repeated imports and mismatched records on an isolated cluster.

## Check roles and browser actions

The [group case](inheritance.sh) grants access to a private parent, checks the
effective role in a child, tries a downgrade and revokes membership. It removes
the temporary child and schedules deletion of the parent. Both converters carry
the empty top-level group, its sole Owner and its original deletion date. Check
these fields and three denials in B before the writes and again after restart.

The [transfer check](project-transfer.sh) creates an empty fifth project
under the Owner's personal namespace. The Owner lists eligible groups and
moves the project to the temporary child. The new Developer can read it
but cannot move it back. The check verifies its ID, description, empty
repository and visibility before removal. It requires both paths to disappear.
The restored applications recheck the old paths and reserve the deleted
project ID. This test leaves the four populated repositories in place.
Run `bash tools/e8/test-sequences.sh` with PostgreSQL tools on PATH to
exercise project, saved view and snippet ID allocation across restarts in both directions.

The [Pages checks](project-pages.cjs) distinguish project policy from the
Pages service. They disable and restore access on the private Git project.
If both Owners receive 404 for the service API, the report marks the
settings checks skipped. A disabled service gives no publication evidence.

The Owner creates a [private saved view](saved-views.cjs) filtered to the
temporary issue, edits the sort order and display mode, then unsubscribes and
subscribes again. Both CE clients read the same view. The outsider must
receive a null namespace on both reads and a permission error for each
write. The Owner deletes the view and checks that the namespace has no
remaining views before deleting the issue.
Both converters reserve the deleted ID. In round B the Owner must receive
a higher ID on the converted database.

The [administration case](administration.sh) uses the lab's CE root token.
On Forge it checks the database path, all four generated accounts and all four
private projects before temporarily granting the synthetic Owner instance
administration. It reads the default project limit, checks that a denied
outsider update left it unchanged, and submits the current value again.
It revokes the grant and verifies that the Owner receives 403. An interrupted
run must remain isolated until the disposable databases are retired.

The [settings checks](ci-settings.sh) create a project variable, a group
variable and a project trigger. The Owner reads and updates each one. An
outsider must be unable to read or modify it. The checks compare the state
before and after each denied write. Trigger updates must leave the token
unchanged. The group check runs before the deletion request. Both converters
require the test entries to have been removed. Round B checks the project
again before writing and after the restart.

The [schedule case](ci-schedules.cjs) uses REST and the four CE form
mutations on an unprotected branch of the Git project. The Developer creates
and edits two inactive schedules. The Owner takes them over and changes a
schedule variable from text to file. The former owner cannot read the value
or change the schedule. Neither schedule runs. The Owner deletes both. The
driver checks that the schedules are absent before the first restored write
and after the final restart.

The [standalone checks](standalone.cjs) edit and restore the Owner's bio using
the CE profile form. They verify the sign-in redirect and reject anonymous
access to the private project and the latest published OCI manifest.
An outsider must get 404 for the CI project's README. The Owner
must read its exact bytes and switch the stock blob viewer between source
and rendered Markdown. The report checks both pages' script paths against
the pinned asset catalog.

The second CI warm-up in each round is a [Git push](push.sh). The first
warm-up and all 20 timed pipelines still use the API. The new branch points
to the verified main commit. The push must deliver exactly one event to
the loopback receiver and create one pipeline with the same branch and SHA.
The driver checks the acknowledged request in the sender's history before
removing the temporary hook. The official Runner executes both jobs. The
client checks the ZIP contents, the consumer's hash in its trace and the
outsider denial. Round B verifies the inherited workflow, payload, README
and branch before enrolling the Runner. It creates `e8-proof-b` and preserves
`e8-proof-a`. The history check expects the push source at IIDs 2 and 24.

The [browser checks](browser.cjs) run in English on desktop. The
[case list](coverage.json) records the role and any local or component
renderer. The client checks fixture content and the stock entry where
required. A Reporter follows the empty fork list to the creation form and
edits the slug without submitting. The same account has no reminders, review
requests or assignments. The Owner switches between the two review tabs
on the dashboard and gets 404 on the admin page. An outsider must get 404
on private project pages. The client signs out after each role and checks
that the session no longer works.

Signed-out visitors must get a 302 redirect to sign-in on private account
and dashboard pages. In a separate browser context the client checks the
password recovery form, Help and both tabs of the public project and group
lists. It requires 401 from the current-user API and checks that the HTML
contains neither the fixture label nor its private commit SHA. Help must
also work for a signed-in member.

The disposable CE disables product telemetry. Omnibus advertises HTTP behind
the local TLS edge. On this CE origin only, the client sends POST requests
for `http://127.0.0.1:18446/api/graphql` through the same HTTPS edge as the
page. No other origin is allowed. The converters preserve the Owner's UI
and CI project visits and the Reporter and Developer visits to the Git project.

The [upstream QA checks](qa.sh) record example starts and clean up test sessions
with RSpec hooks. They use the default QA user setup. Set `E8_QA_PRELOAD_USER=1`
only to diagnose setup failures. The evaluator rejects that mode for release evidence.

Both stacks run the same GitLab RSpec examples,
including sign-in, API reads, SSH key changes and personal snippets. The
snippet examples check a private three-file editor, anonymous access to
a public link and the sharing controls after a change to private. The client
verifies the title and final visibility of each successful example through
the API. Even after a failed example, it removes only the new personal
snippets from this suite and checks that each ID returns 404.

The two repository API examples use new private projects in the Owner's
namespace. One writes, reads and deletes a file at a nested Unicode path.
The other downloads an SVG three times and checks its headers. Each example
must schedule its own project for deletion. The client records the random
project name at the start of each example and checks the Owner's project
list before cleanup. It removes only the matching new projects, even if an
example failed before deletion, and checks for 404 by ID and original path.

The client checks each pinned RSpec ID, its start message, its result and
the suite exit code. The private `qa.log` includes the first line of each RSpec
failure and its example ID.
A dry run cannot earn coverage. A failed example keeps its own result
alongside its peers. A missing suite fails the round.

## Check private project reads

After the supplemental writes in each round, the driver starts the
[read checks](../../examples/e8/probe/mod.rs) against both listeners in parallel.
The client verifies the four account identities and the origin issue first.
For private project REST cases it checks the authorized response against
the expected data and requires HTTP 404 for the outsider. Public endpoints
have separate response contracts. These requests run outside the resource
and latency windows.

The [GraphQL checks](../../examples/e8/probe/graphql.rs) execute CE documents
and verify their selected fields. The client verifies `getPermissions` separately
on all four projects. An outsider requesting a private project must receive
HTTP 200 and an explicit null project under the requested name or alias.
Account and catalog queries use their own expected results. An error,
omitted field or unexpected payload fails the check.

The [planning client](planning-queries.cjs) runs 13 original CE documents in
19 combinations of project and group scope. Each query runs while the edited
label or milestone still exists. It checks the owner's response against the
REST record and requires a null private resource for an outsider. The
[document pins](planning-queries.json) list the source, SHA-256 and required
scopes. The evaluator counts a document once per round and requires both
systems to pass every listed scope. A failed query remains in the evidence
even if later reads and cleanup succeed.

The two CI forms can return a project ID and a null field while CE fills the
cache. Following the CE forms, the probe repeats only this exact response at
three-second intervals within a 15-second deadline. It checks both roles each
time and sets `failOnCacheMiss` on the final attempt. The report records the
attempt count. An empty field must resolve to the expected array to pass.

The additional REST routes cover members, project users, Git objects, protections, pipelines, jobs, artifacts, packages, environments, merge requests, reviews, work items, boards, snippets, wiki, releases, integrations, hooks and export status. Each route is registered by the code that exercises it. The catalog test rejects duplicates and unknown CE routes. A check covers one role pair and one fixture, including the selected fields in its predicate.

To diagnose one existing private fixture while its listener is available, set `E7_BASE` to its loopback URL, `E7_CA` to the lab CA for HTTPS and `E7_CREDS` to the matching private credentials file. Pass that side's state file from the same round.

```sh
"$E8_EXE" --reads "$E7_RUN/results/forge-state.json"
```

Exit status 2 means at least one route failed. The paired driver keeps these observations and the evaluator fails the report. An invalid manifest, identity or origin aborts collection. A replay against a later build is diagnostic only. Keep the original run and its verdict intact.

## Read the recovery measurements

For the versioned workload, database and cgroup observations, a rollback
ledger and an explicit write downtime target, see the
[single-node capacity profile](capacity.md).

Keep the private `clock.jsonl` beside round A's original `input.json`.
The driver records Linux `CLOCK_BOOTTIME` in nanoseconds, the host
`boot_id`, attempt ID and clock resolution (1 ms or finer). Both intervals
start just before stopping the first CI client in A. They include draining,
storage copies, direct probes, conversions, restarts and waits.
The steady-state measurements exclude this work.

| Report field | End of the interval |
| --- | --- |
| `recovery.interval.fence_to_reads_ms` | Both targets passed the inherited reads and preflight. |
| `recovery.interval.fence_to_writes_ms` | Both targets accepted the issue edit and snippet deletion. The driver read back the changed state on both. |

Use the second interval for the lab's write downtime. The intervals overlap.
A process restart cannot replace the original start. Missing or inconsistent
clock records block evaluation. Never resume an older unfinished run without
its journal. A manual `--from-checkpoint` retry keeps the full elapsed time
for diagnosis only. It cannot establish a passing recovery interval.

After both transfers and the post-restart checks succeed, `recovery.verified_manifest_sql_sha256` identifies the source dump for each recovered manifest. A checkpoint restart can still establish this recovery point. If either transfer fails verification, the field stays null. These results cover the acknowledged writes in the synthetic manifest. Production RPO and RTO remain unverified.

## Inspect individual contracts and screenshots

The local report lists every CE identifier under `coverage.inventory.<family>.contracts`. Run the following command to inspect all catalog entries. Each mapped row includes the scenario, roles, expected outcome and client. Web keys include state or role. QA keys use the upstream RSpec IDs.

```bash
python3 tools/e8/contract-report.py "$E8_LAB/b/results/report.json" > "$E8_LAB/contracts.tsv"
awk -F '\t' 'NR == 1 || $3 != "covered" || $4 != "covered"' "$E8_LAB/contracts.tsv"
```

The [exporter](contract-report.py) checks mappings, scenario verdicts and round totals against the pinned catalogs before writing any rows. It reconstructs only unmapped rows. A successful export means the inventory is internally consistent. See `passed` and `failures` in the report for the admission verdict. Rebuild the GraphQL and QA lists from the [pinned CE captures](../../tests/compat/README.md) with `tools/e8/contract-ids.sh`. The script checks the three input digests before extracting identifiers.

The raw capture decides the UI check. Inspect `rounds.A.ui_comparison` and `rounds.B.ui_comparison` for the pixel counts and hashes. The client saves the original PNG before rendering a second diagnostic image. It changes relative dates only after checking the timestamps and the displayed ages. It standardizes the project avatar color only when the class matches the project ID. The comparison keeps the menu, badges and activity visible. A match on the second image cannot override a raw mismatch.

## Interpret the verdict

The [evaluator](../../examples/e8.rs) checks full sample counts, successful responses, unrounded per-operation p95 and throughput, CI queue p95, CPU time, mean and peak PSS. It reports disk and TCP counters separately. A failed series cannot yield valid throughput. Timeout counts include only explicit timeout records. If a client exits before writing the last sample, its incomplete series fails even when the exact timeout count is unknown.

Each side must record at least 60 seconds. E8 also checks for a process observation in every full second before the final barrier. If an older capture lacks `periodic_offsets_ms`, collect a new pair. The final snapshot cannot fill a missing interval.

Under load, both samplers must cover the timed work before the barrier. E8 sums the slower side’s active time for each workload family and truncates the total to whole milliseconds. The [capacity check](capacity.md) also includes the waits between paired Registry operations.

Coverage credits only the explicitly mapped operations. The inventory counts form a lower bound. Passing a single wiki transaction, for example, leaves the rest of the wiki surface untested. The `missing` list names areas where full coverage still needs work. An omitted test, an observed incompatibility and a skipped round have distinct outcomes. Never approve a switch on a partial report.

## Record each decision

Keep a versioned report per run and scope digest. Preserve earlier release
reports. Give each row its own GO, NO-GO or blocked decision and link the
first unresolved mismatch to its issue. A preflight stop leaves the
affected phases unmeasured.

| Scope | Evidence to review |
| --- | --- |
| Empty evaluation | Installation and client checks on a disposable instance with no imported data |
| Selected migration | Every selected object, permission and external store after conversion, restart and both rollbacks |
| Direct exchange | Native startup against independent copies in each direction without conversion |
| Full replacement | All CE requirements, including [browser](https://github.com/git-rust/git-crab/issues/20) and [GraphQL](https://github.com/git-rust/git-crab/issues/42) gaps |

Report passed, failed, skipped and missing counts against each phase's
required total. Keep client parity separate from storage recovery. Include
the observed downtime, objective status, acknowledged writes, first
bottleneck and reasons for API or visual differences. Recompute the report
from the same immutable evidence in a clean checkout. Missing mandatory
evidence, lost writes, unauthorized access, duplicate effects, failed
required samples and unexplained differences each block approval. Keep the
[existing CE installation](../../docs/compatibility.md#6-migration-decision)
authoritative regardless of the rehearsal result.

## Teardown

The client driver revokes its temporary SSH keys and runners. The paired driver leaves the converted databases and private registries available for inspection. Stop the two standalone registries and the converted PostgreSQL cluster, then follow [the lab restoration steps](reverse/README.md) with the new CE target fenced. Keep the original stores offline until the target is fenced. Check the original database identities and storage hashes before reopening the lab. Revoke fixture credentials and dispose of the private test data when the investigation ends.

## README preview

The [isolated README job](https://github.com/git-rust/git-crab/actions/runs/51962018157/job/160657208959) ran the [project summary and browser checks](../../tests/compat/README.md#project-summary-and-readme) against CE 19.6.2 and GitCrab `c783f17c95ab83dca5e4e9f4dd1ac5b431fa10ae`. Both sides passed all five shared API checks, including Markdown precedence and fallback to plain text after deletion. GitCrab also passed the activity timestamp check.

Chromium passed all seven cases on each server. Signed-out and Reporter sessions saw the empty repository and followed the selected file from the overview to the blob viewer and its direct URL. The rendered Markdown heading, body, plain text fallback and script safety checks passed. The Reporter could read the private project before removal and could no longer see its README after removal. Repeat these checks on the converted data before counting any round B results.

## Validate stock GraphQL documents

Use the CE 19.6.2 catalog, CE introspection and GitLab checkout from the
[GraphQL inventory](../../tests/compat/README.md). The catalog and CE schema
must match the digests in [the pinned capture](../../tests/fixtures/ce-19.6.2/ce-graphql-19.6.2.json).
Set `FORGE_URL` to an isolated Forge instance running the measured binary.
Use GraphQL.js 16.11.0 for both sides.

```bash
jq -Rs '{query: .}' tests/compat/forge_introspection.graphql |
  curl --fail --silent --show-error -H 'Content-Type: application/json' \
    --data-binary @- "$FORGE_URL/api/graphql" > "$OUT/forge-schema.json"
node tests/compat/graphql_catalog.cjs --upstream "$CE_CHECKOUT" \
  --graphql-module "$CE_CHECKOUT/node_modules/graphql" \
  --validate-operations "$OUT/graphql-catalog.json" \
  --ce-introspection "$OUT/ce-schema.json" \
  --forge-introspection "$OUT/forge-schema.json" \
  --output "$OUT/schema-check.json"
jq '.totals, (.missing | length)' "$OUT/schema-check.json"
```

The output lists absent CE roots under `missing`. Each stock operation has
a source path and a status. Filter `operations` for `forge_invalid` to find
documents that passed CE validation and failed against Forge. Inspect
`ce_invalid`, `client_only` and `unresolved` separately. Validation never sends
these operations to a server. Only the paired clients can produce a passing
workload result.

## Check a candidate against the pinned inventory

Build the evaluator from the reviewed checkout. Static mapping does not require either service.

```bash
cargo test --locked --example e8
cargo build --locked --example e8
python3 -B tools/e8/test_candidate.py
E8_EXE=target/debug/examples/e8
"$E8_EXE" --inventory > "$E8_LAB/inventory.json"
python3 -B tools/e8/contract-report.py --inventory "$E8_LAB/inventory.json" > "$E8_LAB/plan.tsv"
```

Every catalog ID is required for a full replacement. An unassigned ID has no mapped client or role. The TSV contains no execution verdict. Keep the compiled evaluator, server and the separate lab record under operator control. Use a fresh run ID. The lab records an exact candidate before accepting results from a collector.

| Private record field | Expected value |
| --- | --- |
| `candidate.run_id` | Fresh E7 label from the lab |
| `candidate.revision`, `candidate.binary_sha256` | Approved GitCrab commit and hash of the tested executable |
| `candidate.ce_revision` | Pinned CE commit in [upstream.md](../../docs/upstream.md) |
| `candidate.clients_sha256` | Digest of the expected `environment.clients` object including versions |
| `candidate.fixtures_sha256` | Digest of the initial manifest containing `ce` and `forge`, each restricted to `origin`, `projects` and `marker` from round A |
| `started`, `finished`, `expires` | Integer UTC epoch seconds from the operator clock and the approved evidence window |
| `blocking_issues` | Optional list of unique positive issue numbers in the public git-rust/git-crab repository |
| `input_sha256` | Canonical JSON digest of the sealed round B `results/final.json` |
| `effective_access.candidate` | Run, revisions, binary, client and fixture identity recorded independently with the access evidence. Must match the complete `candidate` object. |
| `effective_access.source`, `effective_access.converted`, `effective_access.restored` | Three private [access comparison documents](../../docs/migration.md#compare-effective-access) from this run when supplying observations inline |
| `effective_access.log_sha256` | SHA-256 of the approved comparison step output when supplying observations via `--access-log` |
| `access_review` | Private explanation and evidence digest for reviewed status or representation differences, when present |
| `capacity` | Completed private [capacity record](capacity.md) for these exact input bytes, including both observation windows in both rounds |
| `recovery.target_ms`, `recovery.initial_copy_ms` | Approved maximum fence-to-write time and measured initial storage copy duration |
| `recovery.before_writes`, `recovery.after_writes` | Independent rollback trials, each with `rollback_ms` and `acknowledgments` |

Compute JSON digests with [candidate.digest](candidate.py), which hashes sorted, compact, ASCII-escaped JSON encoded as UTF-8. Keep the receipt outside the collector's writable directory. Reconstructing it from an untrusted report defeats the identity check. The receipt is a trusted input, without any signature verification.

```bash
python3 -B tools/e8/contract-report.py --candidate "$E8_LAB/receipt.json" \
  --evaluator "$E8_EXE" "$E8_LAB/b/results/final.json" > "$E8_LAB/summary.json"
```

Use `final.json` because [resume.sh](resume.sh) adds the second round and verified read and write times during cleanup. The separate [capacity report](capacity.md) hashes the original file bytes. Keep that digest separate from the canonical JSON digest above.

For the same approved build and lab run, collect the 92 access decisions on
CE, on the converted copy and on an independent restore. Keep each complete
document with its `provider` and `observations` in the matching field above.
Capture the identity with those observations and leave earlier evidence
attached to its original run. The trusted operator verifies provenance.
The evaluator replays [the access comparator](../../scripts/compare-effective-access.py)
on all 276 observations. A missing phase, a mismatched identity, a lost
grant or a revoked credential regaining access forces NO-GO. A local
two-phase check or an aggregate pass flag cannot satisfy this requirement.

To use the isolated CE access job, verify the successful run on the approved
commit. From the downloaded GitHub Actions log archive, keep only the step
starting with **Compare one private project** as `access.log` in the private
lab. The reader accepts raw output or lines prefixed with a UTC timestamp
and a space. Keep the runner's group markers, line endings, all 276
observations and the final JSON summary intact. The formatted terminal view
can add job names and extra columns. Use the original step file.
Record the file digest from `sha256sum "$E8_LAB/access.log"` in
`effective_access.log_sha256` and omit the three inline documents. Keep the
independently approved `effective_access.candidate` in both input modes.
The evaluator reads one line at a time and hashes every original byte,
including the byte order mark, if present, and any text after the summary.
It rejects extra observations when a phase exceeds the number of cases
in the access comparison plan.

```bash
python3 -B tools/e8/contract-report.py --candidate "$E8_LAB/receipt.json" \
  --access-log "$E8_LAB/access.log" --evaluator "$E8_EXE" \
  "$E8_LAB/b/results/final.json" > "$E8_LAB/summary.json"
```

The job reports the full GitCrab commit and binary digest, plus the 11-character
revision from the pinned CE 19.6.2 API. These must match the approved binary,
commit and exact prefix of the full CE revision checked by E8. The evaluator
reconstructs all three documents and compares the recomputed counts with the
job summary. The access job cannot establish the E8 run ID, clients or fixture
digests. The operator must verify that association independently before approving
the file. Keep different builds and unrelated access runs separate.

The public `effective_access` summary separates authorization failures
from status and representation differences. Matching responses need no
additional review. If responses differ, explain every difference in the
private receipt's `access_review.explanation` and set
`access_review.evidence_sha256` to `candidate.digest(receipt["effective_access"])`.
This covers the candidate and the exact three documents or the original
log digest. Review the observations again if that evidence changes.

Only `checks.access_differences_explained` is added to the public summary
when responses differ. A missing, blank or stale explanation forces NO-GO.
The operator must verify the explanation and list unresolved differences
in `blocking_issues`. No explanation can override a changed grant, a failed
check or a blocking issue. Keep observation rows, sessions and raw responses
out of the public record.

For a direct swap, include the full supplemental record under
`capacity`. Use the same target, initial copy duration, post-write
rollback time and set of acknowledged writes per direction as the
independent recovery record. Readback order may differ. The candidate check replays the profile against the direct
transfer in both directions. It checks the original queue and registry
samples, process counters, cgroup events and database observations.
The standalone capacity command still requires two converted stores.
Neither result substitutes for the other.

The public summary includes only the capacity status. Missing observations,
a changed input file or a different rollback trial leave it `unverified`.
A missed operation budget leaves it `failed`. Only `within_profile`
can qualify for GO. Keep the host details and write ledgers private.

Run each rollback on an independent copy of the fenced stores. Keep the
[acknowledgment ledgers](capacity.md) for `ce_to_forge` and `forge_to_ce`
under each trial's `acknowledgments`. Record the hashes of each logical
write in `accepted`, then reconstruct them independently in `recovered`
and `rolled_back`. The first trial covers the frozen checkpoint. The second
must include every earlier acknowledgment and at least one new verified
write per direction.

Check each trial and direction against the client's original log. Reject
duplicate operation IDs even if the associated values differ. Recompute
[the canonical digest](candidate.py) for each original entry and require an
exact match with `accepted` before comparing the two independent readbacks.
This catches a write missing from all three ledgers.

Operation IDs must be unique within each direction. A ledger entry can
include the direction, but the comparator uses the containing direction
key. For example, both clients can independently record
`{"id":"issue-1-title","value":"Ready"}`. Their canonical digests can
match. Each direction still needs its own readbacks. A restored value of
`"Draft"` on one side fails that direction, even if the other side
restored `"Ready"`. Keep the original entry format across both trials.

Check each source SQL digest against the verified manifest for that same
direction. Swapping the two different source digests fails this check.
Require an empty driver error and the same attempt in the checkpoint
and resume records. Both recovery intervals must match the elapsed times
from the fence start to the verified read and write in the original run.
The comparison cannot establish independent collection from digest values
alone. Retain both dumps and both original client logs in the private lab.

The version 1 summary reports counts for both rounds, the two overlapping
recovery intervals, rollback durations and verified write counts. An absent
trial, a missing acknowledgment or a legacy receipt without recovery data
keeps the decision at NO-GO. Leave an unapproved `target_ms` null. The
summary reports an open downtime objective until one is approved and met.

For each rollback trial, count a write as verified only when both the
recovered store and the rolled-back store contain the accepted value.
`lost_acknowledgments` counts accepted writes missing from either store,
once per direction even when both copies lack the same write.
`unexpected_acknowledgments` counts distinct writes in either store that
were absent from the accepted ledger. Any nonzero count blocks recovery
even if `downtime` is `met`. Missing, empty or duplicate ledgers leave
recovery unverified. Keep the write identifiers private.

Read `e8.transfer_modes` for each direction (`direct`, `converted` or
`blocked`). The `blocked_transfers` count refers to directions. The
`budgets` entries distinguish a skipped round from a failed or passed
budget. A blocked transfer or a skipped round leaves recovery unverified
even if the receipt still includes rollback ledgers. A measured budget
miss alone preserves the observed times.
The evaluator's `failure_count` includes errors outside the
contract inventory. Keep the error messages private. If the command
rejects the evidence with exit 2, the summary retains the version, scope
and rejection reason without claiming any measurements.

Read `families` for the covered, failed, skipped and missing counts in each
round of each contract family. Check `qa` separately from REST and GraphQL.
The receipt must remain valid through the end of evaluation. Any issue in
`blocking_issues` forces NO-GO even when all measurements pass. The summary
links those numbers to the public repository without copying notes or URLs
from the receipt. The evaluator runs offline. It cannot discover additional
issues or verify their current status.

The command recomputes the original paired input with the trusted evaluator. It checks all rows against a second, static export. It returns 2 for invalid evidence, 1 for a measured NO-GO and 0 only for full direct replacement. A successful conversion has a separate flag and cannot approve a direct swap. A limited pilot requires its own approved scope and decision outside this command. Publish only the redacted summary with reviewed run IDs. Keep all raw data private.

On the `2d419a9` inventory the 4,000 contracts included 601 mapped IDs and 3,399 unassigned IDs. The catalog also listed 21 capability gaps. With no paired observations the full replacement verdict is **NO-GO**. This inventory snapshot leaves historical release decisions unchanged.

### Scenario assignments on 27 December 2026

The [eaf13da2 export](https://github.com/git-rust/git-crab/commit/eaf13da2d3267553b77b48ac7b6c1fa3c7290f2a)
adds the web state `explore/project topic`. It has no assigned scenario.
Regenerate the inventory and plan together. The current evaluator rejects
the older export because it lacks that state.

| Contract family | Required IDs | Assigned | Unassigned |
| --- | ---: | ---: | ---: |
| REST routes | 1,544 | 311 | 1,233 |
| GraphQL operations | 991 | 193 | 798 |
| GraphQL roots | 953 | 30 | 923 |
| Upstream QA | 368 | 12 | 356 |
| Web states | 145 | 55 | 90 |
| Total | 4,001 | 601 | 3,400 |

An assignment identifies the scenario responsible for an ID. The plan
contains no execution results. The 21 capability gaps are tracked separately.
The SHA-256 of the plan produced by `contract-report.py --inventory` on this
revision is `6ad46144110e758722b3244676aa53a4ba72f5dfead125a1be380d15479ba57e`.
See the [rehearsal record](../../docs/ce-rehearsal.md) for the scope and
independent results from earlier builds.

## Select F02 attempts before comparison

Call `candidate.verified_attempts(ledger, directory, record, now)` before comparing
the [F02 bundle](https://github.com/git-rust/git-crab/blob/3e2b4bb9bc7f46b4d8f757de4d997bf05c7e30bd/tests/compat/benchmark/ledger.md).
Keep the operator's trusted `record.json` outside the collector's writable
directory. It must contain exactly four fields.

| Field | Independent input |
| --- | --- |
| `receipt` | SHA-256 of the bundle receipt retained by the operator at sealing |
| `run_sha256` | `ledger.digest(ledger.encode(run))` for the independently recorded run |
| `expires` | Integer Unix time in seconds, strictly later than `now` |
| `attempts` | Array with one entry per case and leg, such as `{"case_id":"move.project","leg":"A","attempt":2}`. Use the latest positive integer attempt number expected by the operator. |

Run from the reviewed E8 checkout with Python 3.12+. Set `DRIVER` to a separate
trusted checkout at `3e2b4bb9bc7f46b4d8f757de4d997bf05c7e30bd` and `PRIVATE` to the
private directory containing `record.json` and `bundle/`. Use absolute paths.
Only the operator supplies code on `PYTHONPATH`.

```sh
PYTHONPATH="$PWD/tools/e8:${DRIVER:?}/tests/compat/benchmark" python3 -B -P -S - "${PRIVATE:?}" <<'PY'
import sys
import time
from pathlib import Path

try:
    import candidate
    import ledger

    root = Path(sys.argv[1])
    record = ledger.decode(ledger.read_file(root, "record.json"))
    rows = candidate.verified_attempts(ledger, root / "bundle", record, int(time.time()))
except (ImportError, OSError, ValueError, TypeError, KeyError):
    print("F02 selection failed", file=sys.stderr)
    sys.exit(2)
PY
```

Exit 0 confirms selection only. An absent retry fails verification even if
an earlier attempt succeeded. Both `missing` and `skipped` require a nonblank
`reason` string. A `blocked` observation may supply a nonblank `stage` string
instead. The returned event and observation pairs retain their states for
`oracle.compare_events`. Keep the rows private.
