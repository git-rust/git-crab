# Direct database exchange

Use a non-root Linux x86_64 host with a local Docker Engine, Git, an OpenSSH client, Python 3.12+, Bash, GNU coreutils and PostgreSQL server and client tools. Run the [server prerequisites](../../../CONTRIBUTING.md) first. Allow space for a full Omnibus image, a running container and independent PostgreSQL clusters. A VFS daemon can need another full image copy at startup.

The [recorded baseline](compat_report.md) is a redacted report for GitCrab `58ccee643db4f43a16f5182710dc3d08058a76d7` on Linux x86_64 using a debug binary with debug symbols disabled. Both swapped applications failed to start. The appendix groups repeated differences. The full machine-readable output stays in the private run directory. Reproduce the run to generate a new `diff.json` for the tested binary.

The initial seed checks [worker readiness](../benchmark/lab.md) after
administrator setup and before creating workload accounts. Private worker
records contain aggregate Sidekiq registration counts, a digest of worker
queue assignments, GitCrab heartbeat ages, queue totals and transfer counts.
Replays against exchanged data do not create new administrators.

## Reproduce the comparison

From the GitCrab checkout, select a binary built from that revision and a new directory outside the checkout. The full run always provisions its own installations. It takes no database URL, production repository root, CE container ID or live credentials.

```sh
./scripts/doctor server
git submodule update --init tools/ce
cargo build --locked --bin forge-server
export FORGE_BIN="$PWD/target/debug/forge-server"
export FORGE_SOURCE="$PWD"
export SWAP_CE_SOURCE="$(cd ../gitlab-foss && pwd)"
export DOCKER_HOST=unix:///var/run/docker.sock
unset BASE_URL DOCKER_CONTEXT
OUT="$(mktemp -d)/run"
python3 -B tests/compat/db_swap/bench.py --samples 100 --out "$OUT"
```

The optional `SWAP_CE_SOURCE` must point to a clean GitLab FOSS checkout at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Only the contents of `spec/fixtures/api/schemas` are required for a sparse checkout. Install Ruby with `json_schemer` 2.4.0 as described in the [compatibility guide](../README.md). These upstream checks run against decoded JSON in memory before redaction. The validator covers branch and tag details, issue lists and details, MR details and notes. No raw validator messages containing response values are saved. Without the variable the report records only the workload's required-field, type and error-envelope checks. A schema rejection on CE itself needs investigation before it can establish a product defect.

The exit code is 0 for passing scenarios and comparisons, 1 for failed or incomplete comparisons and 2 for invalid arguments or setup failures. Inspect startup evidence and errors for every run. Do not retry into a previous output directory.

## Review coverage offline

Run `python3 -B tests/compat/db_swap/scope.py "$OUT/results.json" > "$OUT/scope.json"` from the same
checkout. This requires the pinned CE image metadata, clean GitCrab build metadata and matching plan.
The index links REST cases to the CE route catalog by HTTP method and normalized path in
`rest-cases.json`. Update this map when adding HTTP cases. Multiple roles or outcomes for one route
count once per phase. A route with any failed pair stays flagged even when other roles pass.
Missing responses, skipped cases, transport errors and blocked swaps never count as paired responses.
If the private project is unavailable, the benchmark can record whole-family skips and
diagnostic requests named `replay.existing` and `replay.write`. These stay in the original
report. The index counts only planned cases and leaves any missing observations uncredited.

A successful command means the index was generated. Consult `compat_report.md` for the actual
comparison. Paired responses exercise only the recorded inputs. The separate GraphQL, page, UI state
and QA inventory sizes are context only. They do not measure executed scenarios or overall parity.

## Isolation and phases

1. **A — clean installations.** Create one auto-removed, digest-pinned GitLab CE 19.6.2 container with random loopback HTTP and SSH ports. Verify the image ID and embedded release. The CE application uses the bundled PostgreSQL server and Gitaly. GitCrab uses a separate PostgreSQL cluster on a private Unix socket, an empty directory for bare repositories and separate loopback ports. The root account in Omnibus and a local GitCrab administrator provision two ordinary users and disposable PATs through the same REST endpoints. The clients then run sequentially as group owner, Reporter, outsider and guest.
2. **B — GitCrab on CE data.** Stop CE writers and check for other database clients. Clone the quiescent database with PostgreSQL TEMPLATE and copy the repository tree byte for byte. Connect the GitCrab server through a temporary Unix socket forwarded to the container's local PostgreSQL socket. Attempt normal startup, including schema preparation. Record whether the SQLx ledger appeared during startup. This check is separate from application replay.
3. **C — CE on GitCrab data.** Stop the native GitCrab process, retain its private PostgreSQL server and take a logical dump without privileges or ownership. Preserve the original CE database under a new name. Restore into an empty database owned by the CE application role. Replace the disposable Git directory with a cold copy and adjust ownership. Compare table counts, fixture counts, project key type and regular file contents on each transfer. Clear only this container's stale Redis state. Run isolated ActiveRecord diagnostics, then capture new Rails, Puma and PostgreSQL messages during actual web startup. The diagnostic updates the one seeded issue titled `Verify guide`, reads the new title inside the transaction and verifies rollback using a fresh read. It does not allocate another issue ID. Both diagnostics must complete for the overall verdict and regression check to pass. They never contribute to HTTP success. Sidekiq stays stopped during C.
4. **D — evidence.** Write `results.json` with normalized observations and latency samples, `diff.json` with typed JSON Pointer differences, and `compat_report.md` with counts, measurements, diagnostics and the differences grouped by path and value. The report is checkpointed between phases. The exit status and final report determine the result. A successful transfer alone cannot demonstrate application compatibility.

The two swaps use independent copies of A. There is no conversion, schema rewriting, credential reissuance during replay or fallback to an origin application. PostgreSQL format, roles and filesystem ownership can differ between hosts. The storage comparison covers regular file paths and bytes. Git operations on a started target verify actual refs and file contents. A blocked application leaves repository readability by that application unverified.

When a target responds, the suite reuses the originating synthetic identity and recorded IDs, checks old entities and adds new notes, an issue and branches. It verifies sequence progression, persisted state, expected access denials and PAT revocation. A failed B startup still permits C. The manifest in `cases.json` makes silently omitted observations visible. The same failed response from both products cannot pass an expected-status or schema assertion.

## One disposable BASE_URL

Use the standalone seed workload only with a fresh disposable HTTP server at `http://127.0.0.1:PORT` that has no existing `swap-lab` group. Supply the owner's and reader's PATs for existing non-admin users `swapowner` and `swapreader` in `SWAP_OWNER_TOKEN` and `SWAP_READER_TOKEN`. Supply a separate expendable PAT for the owner in `SWAP_TEMPORARY_TOKEN`. It will be revoked. This mode creates data on the supplied server and leaves disposal to its owner. No real credentials or hosted instances should be used.

```sh
BASE_URL="http://127.0.0.1:$HTTP_PORT" python3 -B tests/compat/db_swap/bench.py \
    --disposable --ssh-port "$SSH_PORT" --out "$(mktemp -d)/one"
```

This produces one `results.json`. Omitting the SSH port records a skip. Standalone mode does not infer a process ID for memory sampling.

## Interpretation

The latency sample cycles through current user, private project, issue list and branch list GETs. Each path gets a warmup. One serial client opens a fresh HTTP connection per request. Percentiles use nearest ranks. RPS is the successful request count divided by total measured HTTP time, including failed requests. PSS is sampled from the GitCrab web process and single-process Puma before, during and after sampling. Mean and maximum are in MiB. Database, Gitaly, Redis, other services and probe overhead are excluded from the web measurements. These numbers characterize this fixture and machine. A development build and a short run cannot establish production performance.

The comparison preserves array order, status, selected headers, nullability and JSON types. Generated IDs, timestamps, hashes, local origins and personal fields are normalized. Separate assertions check identities, membership and Git object relationships before normalization. Multiple paths or repeated cases can describe the same defect. Review the grouped evidence before opening an issue.

The harness starts and stops only the container it creates. Normal exit, an interrupt and SIGTERM trigger cleanup. A host crash can interrupt cleanup. Inspect ownership, label and full container ID before removing any abandoned instance. Never run a global Docker cleanup.

Run the offline regressions without an application server or Docker daemon.

```sh
python3 -B -m unittest discover -s tests/compat/db_swap
ruff check --no-cache tests scripts
```

Compare two saved directories from the same reference and schema mode with
`python3 -B tests/compat/db_swap/regression.py "$BEFORE" "$AFTER"`. The JSON output separates changed case outcomes from added and removed response paths. It reports percentage changes in measured values when sample counts and memory scopes match. A null metric group means the pair cannot be evaluated. Both reports must confirm the Phase C ActiveRecord read and write transactions before comparing replay results or Phase C metrics. A missing or failed probe leaves native measurements available. The conservative exit check requires comparable exchanges, a passing candidate and no observed degradation. Repeat on the same host to assess measurement noise before attributing a difference to a change.
