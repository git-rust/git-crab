# Plan GraphQL work from a T03 inventory

Use the same pinned CE checkout, F01 scope and GraphQL.js 16.11.0
installation as the [GraphQL importer](graphql.md). Keep reports private.
Use the SHA-256 receipts recorded when collecting `scope.lock.json` and
the importer output. The planner rebuilds the source projection from CE
Git objects. It never starts either application or sends a GraphQL request.

To extend a disposable candidate report, use the separate
[local root reads](graphql_reads.md) command. It rebuilds this queue before
opening a temporary database and produces a separate list of pending IDs.

```bash
set -eu
umask 077
b=tests/compat/benchmark
plan=(
  --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_SHA256"
  --ce-source "$CE_CHECKOUT" --graphql-module "$GRAPHQL_MODULE"
  --inventory "$T03_REPORT" --inventory-receipt "$T03_SHA256"
  --out "$OUT/graphql-queue.json"
)
# For an existing disposable candidate report, add the trusted build digest.
plan+=(--binary-sha256 "$BINARY_SHA256")
python3 -B "$b/graphql_plan.py" write "${plan[@]}"
python3 -B "$b/graphql_plan.py" verify "${plan[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_plan --timeout 90
```

For source-only reports omit the binary argument. For a #42 comparison,
replace that argument with the original
`--pair "$CE_RESPONSES" "$FORGE_RESPONSES" "$RUN_ID" "$BINARY_SHA256"`.
The planner reruns the #42 import from those inputs and checks the full
comparison. A fallback bundle or a changed role cannot supply the evidence.
Candidate-only schema diagnostics come from the pinned report. The planner
checks their internal counts and keeps them separate from execution.

Exit 0 confirms planning or byte-for-byte verification with no recorded
request failures. Exit 1 preserves the queue and signals a failed request
or comparison. Exit 2 indicates invalid inputs, a failed rebuild or a
changed output. Inspect `counts.failed_requests` and the individual attempts.
Each #42 response comparison counts once in that failure total. The
per-side request totals stay under `requests_executed`. The queue provides
no behavioral credit. All six legs still require independent evidence.

## Read the queue

* `pending.graphql_operations` lists documents with no recorded attempt.
  `pending.graphql_roots` lists fields referenced by no attempted document.
  Regressions #728, #729, #730, #769, #772, #792 and #825 come first.
  A request can reference several fields and can fail before resolving any.
  Both owner and anonymous `currentUser` attempts refer to one operation
  and one root. Those two attempts leave 990 operations and 952 roots in
  the two lists. A source-only inventory leaves all 991 and 953 pending.
* `operations` retains every ID, including failed attempts. Follow its
  projected digest back to the exact document in the input inventory.
  The AST routes 109 client-only operations to Apollo, six mixed operations
  to browser and network capture and one unresolved EE import to review.
  Ten invalid CE projections require review. The 865 remaining server
  operations are candidates for fixture design. Bind the actual client,
  permissions, phase and data state before execution.
* `roots` picks the CE-valid server operation with the fewest required
  input paths, breaking ties by operation name. Review the selected
  document's other root fields and variable definitions as well.
  Required paths retain list and nullability syntax. For example,
  `input.assignments[].assigneeId` requires a `UserID!` per supplied
  assignment. Resolve IDs in the destination fixture. Defaults and
  optional inputs stay in the original inventory.
* `documents` holds 639 generated probes. CE has 636 roots without
  a source selection and another three with only invalid projections.
  GraphQL.js validates all 123 queries, 494 mutations and 22 subscriptions
  against the pinned CE source schema. Composite results initially select
  only `__typename`. Review the selection and provide synthetic values
  before using any probe in an isolated fixture. A mutation can change data
  even with a minimal selection. Preserve cursor follow-ups, opposite-origin
  writes and fresh reads, subscription events and teardown as separate
  requirements.

## Check projected variables and conditional root fields

A document may mention a root field without selecting it for a given
variable map. Use the same CE source pin and private F01 lock as above.
The diagnostic rebuilds the source inventory and queue without reading
a candidate capture. GraphQL.js 16.11.0 supplies the same field collector
it uses for execution. No resolver runs.

```bash
variables=(
  --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_SHA256"
  --ce-source "$CE_CHECKOUT" --graphql-module "$GRAPHQL_MODULE"
  --out "$OUT/graphql-variables.json"
)
python3 -B "$b/graphql_variables.py" write "${variables[@]}"
python3 -B "$b/graphql_variables.py" verify "${variables[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_variables --timeout 90
GRAPHQL_MODULE="$GRAPHQL_MODULE" node --test "$b/graphql_documents.test.cjs"
```

The 1,510 checked documents include 865 server operations, six Apollo
network projections and 639 generated probes. The `blocked` map retains 109 local operations,
ten invalid CE projections and one unresolved import. Browser interaction
and the actual Apollo network payload remain unverified.

* Compare `variables` and `removed` with the original operation. Projection
  drops three variables from `getDeployKeys` and 37 from `getWorkItemsRest`.
  Only the projected definitions drive coercion and `required_inputs`.
* The first input supplies required variables, leaving optional values
  and defaults to GraphQL.js. A second input supplies all top-level
  variables. Input objects supply their required members and lists
  contain one item. The `rejected` counters record single changes that
  GraphQL.js rejected on the affected variable. The CE pin yields 9,580
  rejections across missing values, nulls, invalid enums and built-in
  scalars, and unknown object fields. For 740 documents the `opaque` list
  names custom scalars represented by placeholders. Introspection cannot
  provide their server-side parsers.
* `initial` lists the root fields selected with the first input. The
  driver varies Boolean conditions on root selections and fragment
  spreads. It records the first working overrides per field in `enable`.
  Aliases resolve to schema field names. A directive on a nested selection
  alone does not gate its parent. The initial input omits 31 field
  references. Five operations initially select no root fields. The driver
  rejects documents with more than eight switch variables to bound
  enumeration.

For the 953 queued roots, inspect `roots[key].overrides`. An empty map
means no change to the initial input. A null means no tested branch
selected the field. Two regression selectors require explicit changes.

| Selector | Document | Override |
| --- | --- | --- |
| #728 `Query.project` | `BoardLabels` | `{"isProject":true}` |
| #730 `Query.group` | `listProjects` | `{"useGroupBranch":true}` |

Bind real fixture paths and IDs before sending any request. For example,
the default `groupFullPath` is an empty string in `listProjects`. Selecting
the group branch alone provides no evidence of a resolved group, access
or persistence. The two #825 tag probes remain generated documents.

Exit 0 means every referenced root had a selectable branch. Exit 1
retains unreachable roots. Invalid inputs, a failed coercion control or
a changed report block verification with exit 2. Source diagnostics leave
all HTTP attempts, behavioral passes and transfer evidence at zero.
