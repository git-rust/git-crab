# D05 reverse migration inventory

The [conversion preflight](conversion.md) identifies the first SQLx migration
outside the E8 reverse range. [This offline check](reverse_inventory.py)
enumerates every reviewed migration beyond that boundary and locates its
affected objects in a retained [D02 catalog](schema.md). No server, SQL
execution, converter, binary invocation or direct-startup result is needed.

## Retain and verify

Record a SHA-256 receipt alongside the trusted D02 run, outside its output
directory. Hash the three files below in the stated order, including their
relative names and the newlines emitted by GNU sha256sum. The CE catalog
is unused. A receipt computed later can check file identity only.

```bash
set -eo pipefail
(cd "$D02_DIRECTORY" && sha256sum comparison.json migrations.json rust.jsonl) | sha256sum
```

Use the same candidate commit and binary SHA-256 as D02, a local GitLab
FOSS CE 19.6.2 checkout at `1d622aeef067af01274e9569ac3760c8c15c7e1d`,
and a GitCrab checkout containing both the candidate and the D02 driver
commits. The Python, Bash, awk and Git prerequisites match the conversion
preflight. Keep the report in a fresh private destination outside the checkout.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_reverse_inventory --timeout 90
umask 077
python3 -B tests/compat/benchmark/reverse_inventory.py \
  --candidate "$CANDIDATE_SHA" --binary-sha256 "$APPROVED_BINARY_SHA256" \
  --ce-source "$CE_CHECKOUT" --d02 "$D02_DIRECTORY" --receipt "$APPROVED_RECEIPT" \
  > "$PRIVATE_REPORT"
```

The check re-reads both migration inventories from Git, verifies the D02
driver files, and matches each ordered SQLx row to its version, success flag
and SHA-384 over the original SQL bytes. It runs the pinned E8 source and
prefix checks. The executable digest is a binding to the original D02
inputs. Retain the build log to establish provenance.

## Read the result

* Exit 0 means the candidate passed the reverse source range and history
  checks. The checkpoint remains unchecked.
* Exit 1 means a verified history is outside E8's range. For candidate
  `7d4b47dea202ce6e01da597e11328bff97d13b9c`, 332 applied migrations end
  at 383. The first unsupported version is 321. The 41 files after 320
  have 100 reviewed object references. The 22 other numbers through 383
  have no files.
* Exit 2 means invalid evidence, unavailable inputs, a changed E8 gate or
  an unreviewed migration. A missing catalog entry, duplicate key or
  reordered SQLx row also prevents a conclusion.

The source tree at `8218ec96c472cb3e02fe1085c84f6139fa3b8fb1` contains
333 migrations through 388. Versions 384–387 have no files. That leaves
42 files, 101 object references and 26 gaps after 320. Migration
[388](../../../migrations/0388_ci_skip_branch_pipelines_for_mrs.sql)
adds `public.projects.ci_skip_branch_pipelines_for_mrs`. A retained
catalog ending at 383 cannot establish that this column exists. The
offline test reads all SQL files in the checkout and constructs an
in-memory history to check review coverage. Verifying an applied history
still requires the candidate's own D02 receipt and files.

Each `impact` item contains a source path, version, checksum and object
anchors in the [review](reverse_inventory.jsonl). Each anchor contains
the one-based SQL line, D02 kind, relation and local object name, in that
order. Look up the exact tuple in the public schema of `rust.jsonl`.
An index-only migration such as 367 has its own entry. A new table is
represented by its table key. Implicit indexes, generated constraints and
individual columns of new tables are outside this review. A key confirms
object presence only. Definitions, populated data, access and converter
support still need separate verification.

To extend the review, inspect the new SQL from the pinned candidate, record
its SHA-384 and source anchors, compare the keys with a fresh D02 catalog,
then update the review digest and tests. Leave the E8 support gate and
applied history intact. Direct B/C, migration diagnostics, both conversions
and converted replay stay unexecuted here. This inventory earns zero
behavioral passes.
