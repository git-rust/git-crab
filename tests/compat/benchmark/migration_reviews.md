# D06 inline review history after restart

The [local probe](migration_reviews.py) imports the same-project inline
format from the [review version fixture](../../server/merge_request_versions.rs).
It uses a newly generated Git bundle and a private PostgreSQL 17 cluster.
The GitCrab API runs on loopback twice, with the original project and
database retained between starts. The probe accepts no service URL,
repository, database or credentials.

## Reproduce

Follow the [D06 prerequisites](migration.md#run-locally). Provide the
approved executable, the SHA-256 from the build record and its full
source commit. Set a short private temporary path outside the checkout.
Run each counterexample separately and inspect its receipt.

```bash
umask 077
python3 -B scripts/compat.py run compat.benchmark.test_migration_reviews --timeout 120
driver=tests/compat/benchmark/migration_reviews.py
args=(--candidate "$CANDIDATE_SHA" --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256")
python3 -B "$driver" "${args[@]}"
python3 -B "$driver" "${args[@]}" --counterexample title
python3 -B "$driver" "${args[@]}" --counterexample author
python3 -B "$driver" "${args[@]}" --counterexample parent
```

## Verification

A feature branch advances twice. The target advances between the pushes.
Version 84 contains one commit. Version 87 contains both in reverse
chronological order. A resolved inline discussion still points to version 84.
The exported approval remains historical. Current approvals must stay empty.

* Import the bundle with its preview digest and grant the mapped reviewer
  Developer access. Check row counts, sequences and Git after review preview.
  Import both versions, then require rejection of an internally consistent
  inventory that drops the older one. Compare SQL before and after the refusal.
* Replay the same export twice. Check import counts, the [strict
  audit](../../../docs/migration.md#check-that-nothing-was-lost) and its identity digests for project
  membership, review, versions, note and approval. Compare SQL bindings,
  comment positions, patch bytes and the next version ID. Check both worker
  cycles, CI counters and delivery records for unintended work.
* After each replay, verify the client accounts and the reviewer’s grant.
  Fetch the review, discussion, imported and current
  approvals, version list and both details as the reviewer. Require seven
  denials each for an outsider and an anonymous reader. Check each version's
  list order and reissued review ID. Resolve both histories in the original
  and imported Git repositories. Compare the parent chain, title, message,
  attribution and timestamps with the stored SQL fields and REST details.

## Counterexamples and receipts

The [inline audit](../../../src/import_reviews/external_diffs.rs) compares
commit IDs in order. GitCrab builds the remaining commit fields from Git
at import time. For each counterexample, after the first server stops, copy
one group of fields from the earlier commit onto the newer one in the
stored version 87. The commit IDs, patch bytes, source receipts, row counts
and encoded metadata sizes stay unchanged. Both audits must still report
two matched versions for this particular demonstration.

| Case | Expected exit | Fields that differ from Git |
| --- | --- | --- |
| Clean | 0 | None |
| `title` | 1 | `message`, `title` |
| `author` | 1 | `author_email`, `author_name` |
| `parent` | 1 | `parent_ids` |

Require three commit observations including the earlier one in both
versions. A counterexample must have `exact=false` and only one changed
record at version 87, index 0. A generic error or a different change set
fails the demonstration. Exit 2 indicates invalid data or a lab failure.
Keep the redacted hashes and build provenance outside the checkout.

This probe covers one open review with inline text diffs on GitCrab.
It leaves forked and closed reviews, external diff files, live CE export
and paired replay open. It grants no behavioral passes.
