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
