# Focused GitCrab seed diagnostic

Use this check while the CE container or the second database is unavailable.
It executes the existing DB Swap seed workload against a new local GitCrab
and PostgreSQL cluster. It also checks the pinned CE REST schemas. It never
starts a CE application or assesses transfer, agreement or release readiness.

Prepare the [lab prerequisites](lab.md) except Docker and its image. Use a
clean checkout, a matching binary and a non-root Linux user with Git, SSH,
PostgreSQL tools, Python 3.12+ and Ruby with json_schemer 2.4.0. Use a local
temporary filesystem with Unix socket support and a short path. Keep the
output directory outside both checkouts. Run only on a disposable worker
with synthetic data, under the calling job's timeout.

```bash
git submodule update --init tools/ce
cargo build --locked --bin forge-server
unset BASE_URL DATABASE_URL DOCKER_CONTEXT DOCKER_HOST FORGE_REPOS SWAP_LAB_JOURNAL
bin="$PWD/target/debug/forge-server"
dest="$(mktemp -d)/seed"
python3 -B tests/compat/benchmark/seed.py --disposable \
  --candidate "$(git rev-parse HEAD)" --ce-source ../gitlab-foss \
  --binary "$bin" --binary-sha256 "$(sha256sum "$bin" | cut -d' ' -f1)" \
  --out "$dest" --samples 100
```

The runner checks the source, migration tree, binary and validator before
and after execution. Keep the build log to establish provenance. It uses
a new local administrator and creates users, projects and repositories
only on the temporary instance. PostgreSQL uses a private Unix socket.
HTTP and SSH bind to loopback. Normal and exceptional context exits stop
the processes and remove the temporary instance.

Exit 0 requires the exact seed case list, successful startup, no skipped
or failed assertions, every applicable upstream schema and a complete
[serial timing series](samples.md) with successful requests and PSS probes.
Exit 1 identifies an incomplete or failed workload. Exit 2 indicates setup,
input or collection problems. A directory without a final diagnostic is
incomplete. Use a new destination for every invocation.

Keep `inputs.json`, `runtime.json`, `samples.json` and `diagnostic.json` private.
The runtime file records the same [native origin checks](lab.md#origin-readiness)
as the paired driver. Its SHA-256 is included in the diagnostic.
The console reports counts and fixed case names only. The timing summary
uses wall time including sampling overhead. The default 100 requests supply
only 25 per operation. This is a diagnostic sample, insufficient for a p99
budget decision. Debug and release measurements must remain separate.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_seed --timeout 90
```

## Replay selected checks after a local restart

Use the same prerequisites and binary as above. Save the SHA-256 of the
exact [offline preview](lab.md#preview-a-focused-replay-offline), including
the trailing newline. Check the selected blocks, dependencies and omissions
before running them. The sample count and selection must match the preview.

```bash
set -euo pipefail
umask 077
b=tests/compat/benchmark
private="$(mktemp -d)"
selection=(--samples 4 --focus mr.branches)
python3 -B "$b/lab_driver.py" plan "${selection[@]}" > "$private/preview.json"
pin="$(sha256sum "$private/preview.json" | cut -d' ' -f1)"
python3 -B "$b/seed.py" --disposable "${selection[@]}" --expect-focus "$pin" \
  --candidate "$(git rev-parse HEAD)" --ce-source ../gitlab-foss \
  --binary "$bin" --binary-sha256 "$(sha256sum "$bin" | cut -d' ' -f1)" \
  --out "$private/diagnostic"
```

The command first runs the full seed. If it passes, GitCrab restarts on
the same temporary PostgreSQL cluster and repository directory. Before
reusing the synthetic users it checks the executable, repository SSH host
key, PostgreSQL cluster and catalog, migration checksums, application
readiness and workers. The example exercises Git over HTTP and SSH and
reads the original merge request. For issue notes use
`--focus issues.note.preserved` in a new preview and a fresh run.
Only the selected blocks and their prerequisites run after restart.
Omitting issues also suppresses the paired driver's fallback issue write.

Use an executable temporary filesystem for this mode. The runner installs
a temporary `FORGE_SENDMAIL` program for both launches. It accepts only
synthetic owner and reader notifications and discards them without forwarding.
Before and after replay, the runner counts local single-attempt receipts
in PostgreSQL. An outstanding retry, failed or ambiguous handoff blocks
the diagnostic. These counts do not attest to external delivery.

The sample count applies to the seed. The native restart has no paired
measurement leg, so selecting `perf.success` exits 2 before provisioning.
Missing or mismatched preview pins also exit 2. Exit 1 indicates failed
or incomplete checks. A failed seed blocks replay. Setup and restart
errors exit 2. Inspect `diagnostic.json` for separate `seed_ok` and
`focus.replay_ok` values, fixed case names, schema counts and the plan
digest. Keep `replay-runtime.json` with the other private files.

Exit 0 confirms the selected checks on this native instance. The
diagnostic has zero behavioral passes. It does not exercise CE, either
exchange direction, database transfer or recovery from a checkpoint.
