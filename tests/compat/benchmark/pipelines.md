# W07 CI before Runner pickup

This first diagnostic uses the F01 scope lock, pinned FOSS CE 19.6.2 request specs and
model, T02 client and a private GitCrab process. It registers every W07 inventory key by
kind. The pipeline jobs read is a dependency owned by W07R. The result separates the
assigned inventory, the borrowed route, requested routes and individual selectors.
Registration alone carries no test credit.

Use Python 3.11+ with PyYAML 6, Git and PostgreSQL 17 tools as a non-root lab user.
Supply a reviewed local server binary with its independent SHA-256, its build commit, the
CE tree with the required blobs, an F01 scope directory and a fresh output outside the
source trees. Use short temporary paths for PostgreSQL sockets. No running instance,
account, project, Runner, remote include or external endpoint is needed.

```sh
python3 -B tests/compat/benchmark/pipelines_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_pipelines
```

The driver verifies its child process and the local origin, creates a fresh database and
private project, grants Reporter, then writes two synthetic files on main. The graph
contains one pending job and one dependent job. Each script is the shell no-op.
The service declaration is lint input only. No Runner is attached.

* Compare valid, malformed, retry and service inputs, mutually exclusive arguments and
  denied creation. Check the push-only pipeline set before a successful API creation.
  The retry and service controls follow #726 and #725.
* Inspect the stored local include and merged YAML, static jobs, dry-run projection
  and omission of jobs. Validate stages, needs, fixture SHA, source, permission failures,
  unclaimed jobs, bridges, variables, cancellation, filters and stable job identities.
* Create independent triggers T and U. Fire A and B via T and C via U. Check last_used
  by the largest surviving pipeline ID at millisecond precision, both detail and list.
  Delete only the newly bound B and A. Assert disappearance, null rather than a missing
  field, and survival of U and C. These probes follow #845.
* Stop and restart only the application with the same lab database. Recheck actor IDs,
  stored configuration, history, aggregate states, independent negative reads and exact
  remaining pipeline set. Compare the selected observations by selector.

The output excludes raw HTTP bodies, token values, timestamps and generated IDs. Exit 0
means local expectations held, 1 indicates differences, blocked reads or restart drift,
and 2 indicates setup or transport failure. A repeated difference remains a difference.
Trigger setup failure stops dependent mutations. No unavailable replay gets a pass.

This slice does not run CE, the worker queue or a Runner. It cannot certify any A/B/C,
conversion or rollback leg. Remaining work includes the full parser matrix, MR, child,
manual, scheduled and multi-project pipelines, concurrency, protected refs, settings
inheritance (#840 and #850), converted history (#32), and opposite-origin mutations.
The diagnostic assumes synchronous local push visibility. Paired asynchronous execution
will require bounded polling and explicit worker controls before inclusion in scoring.

## Disabled schedule and real ownership transfer

Run the independent schedule mode with the same private worker prerequisites
and the system IANA time zone database. Use a fresh output file for every run.

```sh
python3 -B tests/compat/benchmark/pipelines_local.py --schedule-state \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --binary-sha256 "$DIGEST" --source-sha "$BUILD_SHA" --out "$FRESH_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_pipelines_schedule --timeout 90
```

This W07 mode creates a private project with a README and no CI configuration.
Auto DevOps stays off. It never activates or plays the schedule. The T02
schedule adapter covers inactive CRUD, variables and a same-owner request.
These additional selectors use the existing W07 route assignments and have
zero behavioral credit. They exercise transfer between two different actors.

1. Create a disabled schedule for 23:57 UTC on December 31.
   Deny a Reporter takeover, confirm the record, then transfer ownership to a
   Maintainer. Reject an edit by the previous owner and read back the unchanged
   schedule before the new owner changes the timezone to Asia/Kathmandu.
2. Compare the exact schedule, owner, creation and modification times, next worker
   pickup, empty pipeline history and explicit null last pipeline for both the
   Maintainer and Reporter. Compare active and inactive lists. Restart just the
   application and repeat those reads before making further changes.
3. Edit the calendar to February 29 and then July 1 in America/New_York.
   Transfer ownership back, reject the former Maintainer's edit and repeat
   the readbacks. At each of the three checkpoints, compare the API state to
   the sole schedule stored in the private PostgreSQL database and require
   zero plays, pipelines and jobs.

The four annual events use 23:57 local time. Compute the next valid calendar
date using zoneinfo, then the default CE worker minute from `3-59/10 * * * *`
in UTC. The pinned anchors include the CE request spec, schedule model,
`CronSchedulable` fallback and example worker configuration. The fixture
assumes no plan-specific frequency limit. It avoids ambiguous local times.
An edit straddling a change of expected occurrence is inconclusive.

For example, the end of 2026 in Kathmandu maps to December 31 at 18:12 UTC
and a pickup at 18:13. A restarted server returning 18:23 must produce
`worker_time` on `restart.verify.maintainer.detail` even with HTTP 200.
The driver blocks dependent requests, including all subsequent writes.
Exit 1 preserves such differences, blocked selectors and storage failures.
The output retains no generated IDs, credentials or response timestamps.

The checks establish snapshots of a disabled schedule on one local engine.
They do not execute the CE worker, test a missed run becoming due, or prove
that a Runner would handle scheduled work. Active scheduling, nonempty
history, blocked owners and paired transfers still need isolated runs.
