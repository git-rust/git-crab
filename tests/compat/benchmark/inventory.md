# Freeze the CE benchmark scope

Run this before measuring either server. The compiler reads Git objects and local exports. It does not start applications or execute code from CE. The lock contains zero behavioral passes, including when every row has an owner and a scenario.

## Build and compare

Use Python 3.11 or newer, Git with `--no-lazy-fetch`, the [pinned CE revision](../../../docs/upstream.md), and a matching [E8 evaluator](../../../tools/e8/exchange.md). A partial clone needs all selected objects available locally. Use a clean GitCrab checkout. Keep private plans outside both checkouts. Set `CE_SRC` and `E8_EXE` to the CE checkout and the trusted local E8 executable.

```bash
set -eu
out=$(mktemp -d)
"$E8_EXE" --inventory > "$out/e8.json"
python3 -B tools/e8/contract-report.py --inventory "$out/e8.json" > "$out/plan.tsv"
compile() {
  python3 -B tests/compat/benchmark/inventory.py \
    --ce-source "$CE_SRC" --e8 "$out/plan.tsv" "$@" || test "$?" -eq 1
}
compile --out "$out/first"
compile --out "$out/second" --previous "$out/first"
cmp "$out/first/scope.lock.json" "$out/second/scope.lock.json"
cmp "$out/first/inventory.jsonl" "$out/second/inventory.jsonl"
cat "$out/second/diff.json"
```

Exit 0 means the scope was approved. Exit 1 means that the compiler wrote a scope with unresolved work. The example accepts this expected result to compare blocked inventories. In a release gate invoke the Python command directly and require exit 0. Exit 2 indicates invalid inputs or missing prerequisites. Use a fresh directory after any interrupted or invalid run.

* `inventory.jsonl` contains one row per `(kind,id)`. The lock binds its exact bytes, compiler and catalog digests, candidate SHA, CE SHA, counts, dispositions and blockers. Blockers can overlap.
* The E8 TSV includes dynamically registered cases. The compiler checks the exact pinned digest and all 4,001 contract IDs, including REST parameter and wildcard names. The normalized `matrix_id` is only a secondary lookup. Regenerate and review both the fixtures and the export before changing pins. A prior lock with a different CE pin cannot be used for an in-place comparison.
* 601 rows carry `e8_assignment`. The remaining 3,400 have no E8 assignment. A registration identifies a client and intended predicate. The executable workload still needs a fixture and specific `scenario_ids`. Keep the 358 page entries and 21 capability gaps separate from the five E8 families.
* `diff.json` lists added and removed keys, changed definitions under `remapped` and new exclusions of existing keys under `excluded`. Changing an anchor or its metadata can change a definition. None of these counters represents a compatibility percentage.

## Route CE source declarations

Declarations inherit the driver of their source file. REST API and controller methods use T02.
The GraphQL controller, schema, application types and shared GraphQL infrastructure use T03.
Upstream specs, QA and Jest stay on T01 even when the code they exercise uses another driver.

A name that already identifies a product domain keeps its routing. For an unresolved source,
the [component table](owners.py) checks whole path segments, starting with the narrowest
reviewed root. For example, shared GraphQL loaders belong to W11 and GraphQL authorization
to W01. The same rules cover matching Ruby specs and frontend tests. The `ce_component/`
hint names the selected root. A missing root leaves the `unclassified` blocker in place.

Explicit reviews can override a component. Routing never assigns cases, changes a disposition
or certifies a feature. Rebuild the lock and any bound selector index after a routing change.
Retain the original lock with historical evidence.

## Apply the CE 19.6.2 routing review

The optional [routing review](ce-19.6.2-routing.jsonl) assigns the 21 previously unclassified service settings in `config/gitlab.yml.example`. It also records the pinned declarations of `gitaly_enforce_requests_limits` and `gitaly_mep_mep`. Both have type `undefined` and default to off. Keep the two flags in scope.

```bash
compile --reviews tests/compat/benchmark/ce-19.6.2-routing.jsonl \
  --previous "$out/first" --out "$out/routing"
cat "$out/routing/diff.json"
```

Expect 23 remapped keys, no additions, removals or exclusions and zero behavioral passes. All 23 still need a disposition. To use additional reviews, merge fields for each key into a single object in a private copy.

## Review a discovery

Pass a private UTF-8 JSON Lines file with `--reviews`. One object may update each key. The following lines illustrate alternatives for different rows. Replace the sample scenario, reason and review reference with verified ones before use.

```json
{"kind":"rest","id":"GET /projects/:id","domain":"W02","scenario_ids":["project.read.private"],"fixture":"private-project","clients":["REST v4"],"roles":["owner","outsider"],"data_states":["existing","revoked"]}
{"kind":"ce_model","id":"app/models/project.rb","disposition":"linked","target":["rest","GET /projects/:id"]}
{"kind":"ce_service","id":"app/services/projects/transfer_service.rb","disposition":"required","domain":"W02","scenario_ids":["project.transfer"],"fixture":"nested-groups","clients":["REST v4"],"roles":["owner"],"data_states":["before","after"]}
{"kind":"ce_app","id":"app/serializers/README.md","disposition":"support","reason":"Documentation for serializers","review":"#853"}
```

The example project model link illustrates how to track a source obligation. A single detail request cannot establish parity for the model. Promote independent actions to their own cases. Files and lexical declarations initially have `needs_review` and no required legs. Repository markers such as `.keep` have `support`. A linked row needs an existing required target, while a manual support decision needs a reason and a review reference. Neither creates additional behavioral cases. A required contract cannot be demoted to support. Required cases cover A, B, C, converted forward, converted reverse and rollback on isolated installations.

T01–T05 route drivers. W01–W11 route product domains, including W07R for Runner jobs and W08O for OCI. D01–D07 route storage work. A W11 fallback marked `unclassified` blocks approval even after a reviewer sets `disposition` to `required` and supplies all scenario bindings. Set `domain` explicitly to confirm W11 or choose another owner. Owners can supply a domain and, when established, a candidate source anchor and a static implementation state of `absent`, `partial` or `needs_tests`.

For an undefined flag include `flag_review` with `ce_blob` from the row, `evidence` equal to the exact CE path followed by `#L` and `flag.type_line`, a nonempty `reason` and an issue number in `review`. This resolves only the flag metadata question. A missing type declaration remains blocked. Only a separate `exclusion` with reason `EE-only`, an existing pinned CE source path and line in `evidence` and a review issue can record an exclusion. The compiler checks references offline. A maintainer must assess the justification, including availability on a real CE instance.

## Limits and offline checks

File enumeration follows the selected CE tree in [ce_sources.py](ce_sources.py). Ruby declarations and DDL objects use lexical hints with line numbers. They can miss dynamic definitions and include nested declarations. RSpec, QA and Jest source files remain distinct from executed examples. REST anchors refer to the CE mount and the exact route capture. Web anchors use the entry, template or routes file. A GraphQL file containing `@client` requires separate analysis of client state and transmitted fields. No live behavior follows from static availability.

```bash
python3 -B scripts/compat.py check
python3 -B scripts/compat.py run compat.benchmark.test_inventory
ruff check --no-cache tests/compat/benchmark
```

The tests include a complete synthetic scope that earns zero behavioral passes, malformed or duplicate route mappings, removed methods, unknown flags, invalid reviews and a corrupted previous lock. To exercise input rejection from the CLI, remove one data row from a copy of the E8 plan and use the copy as `--e8`. Expect exit 2 before creating a new lock.
