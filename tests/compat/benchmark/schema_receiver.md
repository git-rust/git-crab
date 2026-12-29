# Cross-check D02 catalogs against D03 startup

A native server can report the expected number of successful SQLx rows while containing a different ordered history. A candidate, binary or catalog from another run could also belong to a different revision. This offline check requires independently retained [D02](schema.md) and [D03](direct_b.md) results from the same driver revision, exact candidate commit and approved binary. It launches no server and changes no database.

## Collect and retain

Run the two documented diagnostics separately. Preserve the four D02 files and the complete D03 stdout JSON, including nonzero exits. Retain one independent SHA-256 receipt at collection time. File names inside the digest are fixed, so the two output directories need not coincide. Use Bash with pipefail to prevent an incomplete collection.

```sh
set -eo pipefail
D03_ABS="$(realpath "$D03_FILE")"
(
  cd "$D02_DIRECTORY"
  sha256sum ce.jsonl rust.jsonl migrations.json comparison.json
  sha256sum < "$D03_ABS" | awk '{print $1 "  direct_b.json"}'
) | sha256sum
```

The receipt binds the five files. It cannot prove who produced them or establish a binary's build provenance. Retain the candidate SHA, executable digest and build evidence separately. Supply the original trusted receipt rather than deriving a new one from the files under review.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_schema_receiver --timeout 90
python3 -B tests/compat/benchmark/schema_receiver.py \
  --candidate "$CANDIDATE_SHA" --binary-sha256 "$APPROVED_BINARY_SHA256" \
  --ce-source "$CE_CHECKOUT" --d02 "$D02_DIRECTORY" --d03 "$D03_FILE" \
  --receipt "$APPROVED_RECEIPT"
```

## Interpretation

The `attempts` array lists the native control and both CE DDL copies in
launch order. Each `startup_ns` measures one process from the monotonic
clock sample before launch through observation of readiness or exit. The
reader requires positive signed 64-bit nanoseconds, including on refusal.
A successful `empty_list_read_ns` must be positive and no greater than
that process's `startup_ns`. The two clock samples can coincide. A refusal
has a null read time. No run may report a write. A read after the end of
its own observation, even by one nanosecond, invalidates the entire record.

The `ready` flag concerns only the empty project lists on both copies.
`blocked` counts unexercised checks that require a populated checkpoint.
These independent intervals cannot measure transfer downtime or confirm
that a receiver can read existing projects.

* The verifier re-reads both migration sets from pinned Git objects and compares the SHA-384 SQLx values, order and success fields with D02. It recomputes the D03 native ledger digest and both catalog fingerprints from the corresponding D02 evidence. Both receiver copies must start on that exact CE catalog.
* The D03 v2 profile binds every CE table count and sequence state to the original
  D02 inventory. Replay starts from zero rows and each sequence's own uncalled start,
  applies only reported changes to known objects and verifies each digest. Unknown
  names, incomplete coverage, a missing relation without catalog drift or a positive
  row count hidden by a false flag invalidate the evidence. A valid sequence-only
  change on refusal yields `refusal_with_changes`. Older v1 receipts lack this
  evidence and require a fresh capture.
* All ten query shapes are required on both engines. Native and shared probes are controls. The reported opposite-schema SQLSTATEs describe read-only PostgreSQL preparation, independently of any first error at application startup.
* The D03 verdict is recomputed. A repeated refusal identifying `projects.id` must match both catalogs. An example negative control is a native ledger with the correct row count and a different checksum. Tests also cover a future ready receiver, mismatched source revisions, missing probes and writes incorrectly marked as exercised.
* Exit 0 means verified startup on two empty-schema copies. Exit 1 means a verified repeated refusal. Exit 2 means invalid, incomplete or inconsistent evidence. All outcomes leave populated Phase B, previous data, mutations, restart and performance unverified. A valid refusal does not establish that an application can read or write opposite-origin data.
