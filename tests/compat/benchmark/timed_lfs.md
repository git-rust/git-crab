# P02 local Git LFS measurement

[The driver](timed_lfs.py) runs [lfs-fetch-v1](workloads/lfs-fetch-v1.json)
on one disposable GitCrab. It uses the [isolated PG17 setup](samples_local.md)
and a private group project with CI disabled. The owner uploads two distinct
[fixture objects](../paired_lfs.py) and commits their pointers. A separate
Reporter clones without checkout. Before and after the series the driver
checks the account, effective access level 20, read-only main branch, project
identity, tip, local pointers and two available LFS download actions.

Use Linux with readable procfs, Python 3.11+, Git, Git LFS, PostgreSQL 17
utilities, a clean checkout and a private temporary filesystem with at least
655 MiB free. Pin the trusted executable digest and source revision separately.
Choose a new private output path outside the checkout.

```sh
tool=tests/compat/benchmark/timed_lfs.py
python3 -B "$tool" --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY_SHA256" \
  --source-sha "$SOURCE_SHA" --out "$PRIVATE_DIR/lfs.json"
```

Save the printed SHA-256 separately as `RECEIPT`. Replay works offline without
the application, Git LFS or a database. The offline controls use synthetic
responses, temporary object files and clocks.

```sh
python3 -B "$tool" --verify "$PRIVATE_DIR/lfs.json" --sha256 "$RECEIPT" \
  --binary-sha256 "$EXPECTED_BINARY_SHA256" --source-sha "$SOURCE_SHA"
python3 -B scripts/compat.py run compat.benchmark.test_timed_lfs --timeout 90
```

## What the receipt covers

* One client runs two warm-ups and 20 timed calls to
  `git lfs fetch '--include=assets/Selected Model.bin' origin main`.
  Each call gets a new `lfs.storage` directory. The driver checks the effective
  loopback endpoint, media path, empty local inventory and absence of reference
  directories. It retains all stores until teardown and fingerprints their
  identities. Each fetch must leave only the selected object in the media
  directory, with its expected path, 40,800 bytes, SHA-256 and exact contents.
  Symlinks and shared files fail. The runner never retries a failed command.
* Latency includes Git process startup and any internal client retries.
  Setup and readback fall outside each call. The rate window runs from the
  first timed start through the final timed end, including intervening checks.
  Byte rates count verified payloads. Replay recalculates nearest ranks and
  flags p99 as insufficient at 20 observations.
* Five [app scans](memory_trace.md) bracket groups of five timed calls. Replay
  checks the process identity, counters, ten-second maximum scan gap and
  alignment with the calls. PostgreSQL and client processes are excluded.
* Exit 2 indicates a blocked run or failed verification. The collector writes
  private mode 0600 evidence, preserving completed requests on failure when
  possible. It excludes credentials, responses, local paths and Git output.
  Replay checks the externally retained file digest, declared source,
  binary digest, client metadata, fixture fingerprints, requests and trace.
  It cannot independently attest to the original host or build.

This short loopback HTTP diagnostic leaves [paired measurements](workload_profiles.md)
open. It does not collect CE, HTTPS, fixed-duration stack windows, capacity
or performance approval. It awards zero behavioral passes.
