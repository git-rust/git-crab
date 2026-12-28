# Paired evidence, version 1

Use the [scope compiler](inventory.md) to freeze the inventory. Keep the scope directory,
run metadata and workload profile outside the checkout. The driver prepares the plan before
collecting evidence. This format accepts normalized driver records. An existing DB Swap,
E8 or browser report needs a producer that emits those records under the original run ID.
An old report without that binding stays historical.

## Produce and verify a bundle

The importer checks the inventory digest and reads shards named explicitly by the operator.
Give it a new directory in a private location. Preserve the receipt from its standard output
in a separate, trusted job log. A digest supplied by the bundle itself cannot establish origin.

```sh
python3 -B tests/compat/benchmark/ingest.py \
  --scope "$SCOPE" --run "$RUN" --profile "$PROFILE" --out "$OUT" "$SHARD1" "$SHARD2"
python3 -B tests/compat/benchmark/ledger.py "$OUT" --receipt "$RECEIPT"
```

Both commands return 0 for a structurally valid bundle, including an unapproved scope or
blocked cases. They return 1 for invalid evidence. A failed import can leave a partial
directory without a receipt. Use a fresh directory on retry. Only the small JSON summary
contains public fields. It lists version pins, the receipt, the number of cases and counts
of observations by state. Observation counts do not measure agreement.

The verifier rejects stale inputs, duplicate JSON keys, unexpected columns, orphan records,
missing sides or steps, skipped attempt numbers, mismatched JSON and CSV, changed artifact
bytes and symbolic links in place of bundle files. It does not authenticate the producer.
The runner must verify the image and binary itself and keep the expected receipt safe.
Only controlled synthetic data is allowed. Do not put credentials in the event stream.
All inputs and artifacts are private, including event aliases and the CSV.

## Schema

The [validator](ledger.py) checks these structures. [Test fixtures](test_ledger.py)
construct a complete two-leg example. [Driver tests](test_ingest.py) exercise mixed clients.

* `scope.lock.json` and `inventory.jsonl` come from the same compiler invocation.
  The latter's exact bytes determine `plan_sha256`. The lock, profile and run hashes use
  sorted compact JSON with ASCII escaping, no non-finite numbers and one trailing LF.
  For a sealed scope, every required case and leg must be present, with no added case.
* Run metadata has integer `version` 1, `run_id`, `ce_sha`, `gitcrab_sha`, `driver_sha`,
  boolean `source_dirty` set to false, `runtime`, `clock` and `fixture_seed`. SHA-256 fields
  bind the plan, scope, profile, binary, pinned CE image, machine, configuration and fixture.
  Each field name ends in `_sha256`. Use lowercase hexadecimal without an algorithm prefix.
* The profile is a nonempty array. Each unique `case_id` declares a role, data_state,
  config, domain, driver, client, required legs and ordered steps. Use short stable aliases.
  Steps have a unique ID and a kind from read, write, readback, effect, transfer or measurement.
  Legs are A, B, C, converted_forward, converted_reverse or rollback. The reference side
  is the CE expectation for the declared operation. Each receiver needs its own reference
  and candidate. Never compare B directly to C as if one were a clean reference.
* Each shard has integer version 1, driver, run_sha256 and a records array. Use
  `ingest.shard(run, driver, records)` on the producer side. Drivers are db_swap,
  e8_direct, e8_converted, browser, qa, contract, capacity and git. Migration diagnostics
  accept transfer steps only. Conversion cannot be recorded as direct replay.
* A record contains an event and a nonempty observation object. The event names the
  run_id, case_id, leg, positive integer attempt, step, side and state. Every attempt
  must include every step and both sides, reference and candidate. States are observed,
  blocked, skipped, missing, invalid_oracle, lab_error and flaky. Represent missing data
  explicitly with a reason. Missing shards cannot produce a complete receipt.
* For observed transfer steps, supply origin (ce or gitcrab), stage, checkpoint_sha256,
  copy_sha256 and boolean confirmed. For observed measurements, supply operation,
  nonnegative integer start_ns, positive integer duration_ns and booleans completed
  and warmup. Other step bodies use the client's typed observation format.
* The producer binds each observation to the run digest and exact event. Its SHA-256
  names the private artifact and the index field artifact_sha256. The receipt binds
  run.json, scope.json, profile.json, events.json and events.csv. Reconstruct the
  primary events with `ledger.verify(directory, receipt)` before comparing outcomes.

The differential oracle determines matches, differences and invalid controls. Neither
driver success flags nor a matching artifact checksum count as behavioral evidence by themselves.
