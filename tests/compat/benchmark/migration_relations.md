# D06 portable relation recovery

This is the offline identity step in [the migration workflow](../../../docs/migration.md#map-identities-before-importing-related-data). It complements the [coordinator interruption tests](migration.md). The fixture models the output of the CE [identity query](../../../scripts/export-project-identities.sql) and the shape used by [portable exports](../../portable_export.py) and [project members](../../portable_members.py). It invokes GitCrab's real `prepare-export-relation` command, which needs no database, application server or network.

## Reproduce

Use an approved executable and the full revision it was built from. Keep its build log and independently recorded SHA-256. The script verifies the binary digest before and after the exercise and reads the importer and SQL query from local Git objects. An executable digest alone cannot establish source provenance.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_migration_relations --timeout 90
python3 -B tests/compat/benchmark/migration_relations.py \
  --candidate "$CANDIDATE_SHA" --binary "$FORGE_BIN" --binary-sha256 "$APPROVED_BINARY_SHA256"
```

A successful control restores 18 object identities across two synthetic projects. It checks project members, issues, merge requests, milestones, labels and nested notes. Both projects reuse IID 1. Different relation types share source IDs. The source includes a comment with no remaining actor, a restricted comment and a restricted membership. The check compares canonical object digests against independently constructed expected records, including nested metadata, parent references, author identity and restriction flags. The JSON receipts omit object bodies.

For each of ten files the initial invocation discards the acknowledgement. A second process must refuse to overwrite the same output, preserving its inode and modification time. A third process targets a clean directory and must reproduce the exact bytes. Independent invalid inputs exercise a mismatched project, missing or ambiguous identity and conflicting preexisting ID. A late refusal after a valid first row must leave no partial output. Captured input digests must stay unchanged.

## Failure controls

Repeat the command with one of these flags. Each counterexample changes only an in-memory copy of the clean readback in project 42 and keeps the number of receipts constant.

| Flag | Required observation |
| --- | --- |
| `--counterexample wrong_author` | One changed issue despite matching IDs |
| `--counterexample wrong_link` | Two changed issues and two changed note relationships |
| `--counterexample missing_digest` | One missing issue digest |

Exit 0 means the selected file recovery matched. Exit 1 indicates a mismatch, rejected prerequisite or failure of an expected refusal. Exit 2 indicates invalid data or a laboratory failure. The acknowledgement test models an already published file, without killing a writer. CE export generation, native database import, rollback, API readbacks and parity remain unverified. No case confers DB Swap or behavioral credit.
