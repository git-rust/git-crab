# Cross-check F01 database declarations with D02

F01 discovers SQL declarations by line. D02 reads physical catalogs from
two databases. A relation with identical table metadata can still have
a different key type, missing columns or different nullability. This
offline check joins both views without changing the source dispositions.

## Reproduce

Use the [F01 scope](inventory.md) for a fixed review revision and the
[private D02 capture](schema.md) from a trusted driver with matching
source files. Record the scope receipt, candidate commit and binary digest
independently. Keep both D02 receipts at capture time. The existing
reverse inventory receipt covers three files. The fourth file, the CE
catalog, needs a separate digest.

```bash
umask 077
(cd "$D02" && sha256sum comparison.json migrations.json rust.jsonl | sha256sum)
sha256sum "$D02/ce.jsonl" "$SCOPE/scope.lock.json"
```

On replay use the original digests from the trusted record. Keep the
output in a fresh private directory outside the inputs and both checkouts.

```bash
driver=tests/compat/benchmark/schema_declarations.py
for mode in write verify; do
  python3 -B "$driver" "$mode" --ce-source "$CE" --scope "$SCOPE" \
    --scope-receipt "$SCOPE_RECEIPT" --d02 "$D02" --receipt "$D02_RECEIPT" \
    --ce-catalog-sha256 "$CE_CATALOG_SHA256" --candidate "$BUILD_SHA" \
    --binary-sha256 "$BINARY_SHA256" --out "$OUT" || exit 2
done
python3 -B scripts/compat.py run compat.benchmark.test_schema_declarations --timeout 90
```

## Interpretation

* `objects.jsonl` binds each lexical key and source line to a physical
  kind, schema, relation and local object name. Resolve overloaded
  functions by identity arguments, repeated trigger names by relation,
  and partition indexes by the schema of the indexed table.
* For tables and views, compare the column names and their complete D02
  facts as part of the object fingerprint. Count missing, additional and
  changed columns separately. A same-named table with matching table
  attributes but a changed field counts as `changed`.
* The catalog can also contain indexes backing constraints and triggers
  inherited from a partition parent. Admit these only after verifying the
  matching constraint and flags, or the parent trigger, enabled state
  and normalized definition. They get no extra declarations.
* `rails.jsonl` binds migration versions to Git blobs, Ruby file hashes
  and the independent Rails version markers. The three secondary
  structure links in Git must resolve to the pinned primary DDL. SQLx
  history must match the candidate.
* `summary.json` counts CE declarations by physical comparison result.
  `ce_only` means no identical physical key. A mapped object may use a
  different name or representation. `same_projection` applies only to
  the compared facts. Other D02 facts such as foreign keys, extensions
  and collation stay in the full catalog comparison.

Exit 0 confirms a reproducible mapping even if projections differ. Exit 2
means missing, changed or inconsistent evidence. Neither result proves
that Rails migrations ran on a deployed CE installation, that data will
survive conversion or that either application will start on the other
schema. A catalog capture and its digest need independent provenance.
