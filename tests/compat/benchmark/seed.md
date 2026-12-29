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
