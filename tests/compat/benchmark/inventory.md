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

For the optional W01/T01 profile, [bind the six inherited Developer
examples](qa_review.md) using the pinned local reports. Each binding is
a draft for review and leaves all six legs blocked.

For a separate file-level review, [link single-example QA files](qa_source_links.md)
to their required T01 IDs without changing any bindings.

## Link literal T02 declarations to registered REST v4 routes

For a private draft, parse the pinned CE Git blobs as data with Ruby Ripper.
Use a trusted Ruby on PATH with JSON and Ripper (tested on Ruby 3.4.5).
Supply the independently recorded SHA-256 receipts for the previous
scope lock and profile. The review rebuilds F01, checks the original
inventory and profile bindings and compares the registered routes to
the CE 19.6.2 capture.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/rest-links")
python3 -B "$b/rest_declarations.py" write "${args[@]}"
python3 -B "$b/rest_declarations.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_declarations --timeout 90
```

Inspect each file, line, owner and direct mount in `source-links.jsonl`.
Repeated mounts of the same class in the unprefixed v4 namespace
are recorded together. A declaration must resolve to a unique verb and
literal path through supported resource or namespace blocks. Keep
parameter names and require the same domain and a required target with
all six legs. Unclassified owners, dynamic or ambiguous declarations
and previously reviewed sources stay unchanged. These links establish source provenance only. The tool
executes no requests and awards no compatibility credit.

In an explicit parent resource, a bare `resource do` or `namespace do`
can group routes under a shared filter. For example, the export handlers in
`lib/api/project_export.rb` keep the `/projects` prefix. Only an argument-free
block with no block parameters inherits the prefix. Inspect the nested
declarations for collisions with routes directly on the parent. A static
link does not establish that a feature flag or authorization check allows
the request.

A reopened class such as `API::Integrations` can contain a separate API
inside a Ruby module. Check the outer class mount and the full inner
owner, including the module name. The inner class must inherit directly
from `::API::Base` and have its own mount. For example, the two Jira
`Subscriptions` classes retain their distinct `JiraConnect` and `JiraForge`
owners. The parent mount supplies no URL path or endpoint by itself.

For the two qualified Error Tracking class names, check the `request_spec`
field in each proposed link. `lib/api/error_tracking/client_keys.rb` and
`project_settings.rb` declare `ErrorTracking::ClientKeys` and
`ErrorTracking::ProjectSettings` under `module API`. Require one direct
v4 mount for each full name, a direct `::API::Base` superclass and a
single defining file among the inspected API sources. Each of the three
verb and path pairs per file must match its own literal request description
under the same fully qualified RSpec owner. The declaration and spec blobs
are pinned separately. A conflicting owner, missing description or
duplicate mount blocks the draft. The review reads these specs without
executing Ruby examples or inferring feature availability.

For the two MLflow entrypoints, check the extra `entrypoint` record.
It contains the reviewed CE file and blob, the outer mount, the project
prefix and the inner mount line for the child class. The prefix constant
is accepted only in these two pinned files. A missing or ambiguous parent,
an unexpected child or a changed blob blocks the draft. Keep wildcard
paths and cross-domain declarations unresolved.

A literal Grape `segment` preserves all path parameters. For example, in
`lib/api/boards.rb` and `lib/api/group_boards.rb`, the same
`segment ':id/boards/:board_id'` belongs to different parent resources.
The `route_param :id` block adds `/:id` before nested resources. Accept
only a single parameter symbol, optionally followed by the literal
Integer type and description form in `lib/api/organizations.rb`. Leave
computed segments, extra arguments, unknown metadata or conflicting
owners for review. Count collisions across ordinary and nested declarations
before proposing links.

F01 also records a verb that inherits its entire path from the surrounding
resource, such as `get do` inside `resource :projects`. The file, declaration
and occurrence distinguish repeated verbs. A single-line keyword form is
a discovery hint. Only literal symbols for `urgency` and `feature_category`
can qualify for an inherited path link. A computed value, format option,
duplicate keyword or second declaration of the same endpoint needs review.
Rebuild the input scope first when upgrading an inventory that lacks these
declarations. Inspect the additions against the previous scope separately
from the proposed links.

After review, recompile with the proposed `reviews.jsonl` and the
original scope as `--previous`. Check that the remapped set equals the
proposed `ce_api_route` IDs, with no additions, removals or exclusions.
The profile must remain byte-identical. Exit 1 still indicates a blocked
draft when unresolved rows remain.

## Review a declaration shared by groups and projects

Use `rest_declarations.py` with `--resource-pairs` and the same inputs as
the literal declaration pass. First rebuild the prior scope using this
compiler, the existing reviews and the same E8 export. Verify that the
inventory is byte-identical. Record the new lock digest before running
the following commands in a private directory.

```bash
b=tests/compat/benchmark
args=(--resource-pairs --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT"
      --ce-source "$CE" --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/resource-pairs")
python3 -B "$b/rest_declarations.py" write "${args[@]}"
python3 -B "$b/rest_declarations.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_pairs
```

Each of four reviewed CE files declares a literal loop over the two
resource names and passes the plural name to Grape. The review pins the
file blob and its unique v4 mount. Inspect the loop, resource and verb
line numbers in `source-links.jsonl`.

| Source under `lib/api/` | Loop | Resource | Shared declarations |
| --- | ---: | ---: | ---: |
| `access_requests.rb` | 13 | 24 | 4 |
| `badges.rb` | 24 | 32 | 6 |
| `invitations.rb` | 31 | 35 | 2 |
| `resource_access_tokens.rb` | 16 | 17 | 5 |

For a draft with none of these declarations reviewed, expect 17 links
to 34 registered routes. Keep the two invitation handlers with an email
parameter open because their declared and registered domains differ.
A shared declaration must name the exact group and project routes
together, in that order. Verify both parameter spellings and owners.
A second claim on either route or another registration with the same
normalized shape blocks approval. The inventory and public scope table
check these links independently. No shared declaration contributes a
behavioral case. Both target routes still require their own fixtures,
scenarios and live checks.

## Review named wildcard routes

Use [the wildcard pass](rest_wildcards.py) on a draft with the inputs above.
It checks the 1,544 captured routes and parses the CE API files with Ruby
Ripper. It leaves the general declaration pass and both MLflow entrypoints
unchanged.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/rest-wildcards")
python3 -B "$b/rest_wildcards.py" write "${args[@]}"
python3 -B "$b/rest_wildcards.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_wildcards --timeout 90
```

Check `mounts`, `owner`, `scope_lines`, `line` and `request_spec` for each
entry in `source-links.jsonl`. Each reviewed class inherits from
`::API::Base` and has a single direct mount. A wildcard occupies a complete
path segment and keeps its literal name. For example, Go's `*module_name`
comes from the enclosing namespace, while Maven's `*path` appears directly
in the verb declaration. Preserve `@v` and the Go version suffixes.

Each proposal needs the exact verb and template in the registered routes
and in a request spec for the same owner. Remove only an explicit
`/api/v4` prefix from the request description. Use direct descriptions,
plus PyPI's `file download endpoint` context. Keep an ambiguous signature
open even when the competing direct declaration has a different parameter
name. Do not equate `:package_name` and `*package_name` in PyPI's simple
index. Optional groups, interpolated strings, shared concerns and indirect
mounts need separate evidence.

| Reviewed class | Eligible declarations before earlier reviews |
| --- | ---: |
| `API::GoProxy` | 4 |
| `API::MavenPackages` | 5 |
| `API::NpmProjectPackages` | 2 |
| `API::NugetProjectPackages` | 3 |
| `API::PypiPackages` | 2 |
| `API::Releases` | 1 |

Recompile the proposed reviews against the prior scope. Check that only
the proposed `ce_api_route` IDs change and that the profile is byte-identical.
These links identify CE declarations. Whether an encoded slash reaches
the handler, which formats dispatch, and who can download a file require
live T02 cases. This pass runs no requests or RSpec examples.

## Review a T02 file with one registered operation

Run this separate pass after recompiling the reviewed declaration links.
Point the input paths and receipts at that draft and choose a new output
directory. Use the same trusted Ruby and CE checkout as above.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/rest-file-links")
python3 -B "$b/rest_file_links.py" write "${args[@]}"
python3 -B "$b/rest_file_links.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_file_links --timeout 90
```

Only six reviewed CE files are eligible. They define Avatar, Ci::Catalog,
ClusterDiscovery, ProjectAvatar, ProjectStatistics and UserCounts.
Each file contains one direct API class with one handler. Its description,
parameters, access checks and route settings belong to that handler. Keep
files with helpers, mixins, other declarations or unknown macros open.
For example, GroupAvatar imports a helper and ProjectEvents includes shared
pagination and access controls.

The pass checks the source blob and parses all Ruby files under `lib/api`
to detect class reopenings and duplicate registrations, including files
without a lexical route. Require one direct v4 mount and replay the
declaration against the exact captured verb and path. Check its prior
`ce_api_route` review, domain and unique target. A separately pinned request
spec must name the same owner and template. Inspect `declaration_id`,
`mounts` and `request_spec` in each entry of `source-links.jsonl`.

Recompile the proposed reviews against the input scope. Only the proposed
`ce_api` file IDs should be remapped. The previous declaration, required
REST target, all six legs and profile stay unchanged. These file links
record provenance. No requests or RSpec examples run in this pass.

## Link a local T02 helper to its only direct caller

Use a draft containing the reviewed `ce_api_route` links and the matching
profile and receipts. This pass is independent of the file-level links.
Set the input paths as in the declaration review and use a fresh output.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/rest-helper-links")
python3 -B "$b/rest_helper_links.py" write "${args[@]}"
python3 -B "$b/rest_helper_links.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_helper_links --timeout 90
```

Check the helper definition (`line`), its call (`call_line`) and the
registered handler (`route_line`, `declaration_id`, `mounts`) in each
`source-links.jsonl` record. The pass reads ten pinned API classes and
their request specs. It counts literal references and Ruby identifiers
across `lib/api` to rule out additional callers or definitions. Only a
class-level `helpers do` method and one unqualified call of the same
positional arity in a handler of that class can qualify. Calls inside
nested blocks, optional parameters, keyword arguments, reopened owners
and repeated mounts stay open.

For example, the jobs index calls `filter_builds_by_ref` in
`lib/api/ci/jobs.rb`. The definition, method call and registered GET
must agree with the prior review and the literal request description
under `API::Ci::Jobs`. A parameter renamed in the spec needs separate
review. Check the CE source and spec blobs before expanding the list of
audited classes, including imports and any dynamic dispatch.

Recompile against the input draft. Only proposed `ce_method` IDs should
change. Leave the class, T01 request spec, prior route links, REST cases
and profile intact. A source link records a static call site. It does
not prove a branch ran or that a user could perform the operation.

## Trace a granular permission pair to one reviewed T02 declaration

Use a draft containing the original REST declaration reviews. Set the
input paths and receipts as in the declaration review. Use a fresh private
directory for each new proposal.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/rest-permissions")
python3 -B "$b/rest_permissions.py" write "${args[@]}"
python3 -B "$b/rest_permissions.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_rest_permissions --timeout 90
```

Check the pinned CE loaders, validation task and both YAML blobs. The raw
definition and its assignable group must agree on action, resource and name.
Only a complete plain YAML record for one granular access token permission
and one boundary qualifies. A reference elsewhere under `config/authz`,
including another group or role, prevents both links. For example, the
`share_group` group includes `unshare_group` and stays open.

The permission must occur exactly once as a whole identifier across the
Ruby and Rake files under `app/` and `lib/`. Even a second mention in a
comment blocks the proposal. Ripper must place a literal
`route_setting :authorization` immediately before the registered handler
in the same scope. Check `setting_line`, `boundary` and `declaration` in
`source-links.jsonl`. For example, `read_job_token_scope` applies to the
project boundary at `lib/api/project_job_token_scope.rb#L26` for the
GET on line 27. The replay checks the original mount, unique owner, exact
path, verb and prior declaration review against the required REST key.

Recompile the proposed reviews against the draft. Only the paired
`ce_authorization` rows should change. Both keep their original T05 owner.
Leave the T02 target, six required legs, profile and role checks intact.
Static links cannot rule out dynamically constructed names, prove runtime
authorization or supply a behavioral pass.

## Route CE source declarations

Declarations inherit the driver of their source file. REST API and controller methods use T02.
The GraphQL controller, schema, application types and shared GraphQL infrastructure use T03.
Upstream specs, QA and Jest stay on T01 even when the code they exercise uses another driver.

A product name in a path or declaration has priority. For a remaining source the
[owner table](owners.py) tries an exact Ruby or Rake file, then the narrowest
reviewed component by whole path segments. The routing hint records the file
(`ce_file/`) or root (`ce_component/`). For example, `lib/gitlab.rb` provides
version information for W11. That assignment does not extend to files under
`lib/gitlab/`. The schema reflection helpers in `lib/gitlab/reflections/` belong
to D02. The general YAML loader is instance infrastructure in W11. The CI
configuration entry definitions stay in W07.

For specs, check reviewed test-only roots before looking for a corresponding
source file. A Jest DOM shim belongs to the test infrastructure owner. A
`spec/workers/merge_worker_spec.rb` row keeps its own T01 anchor while pointing
at `app/workers/merge_worker.rb` in W05. The GitLab task mirror maps
`spec/tasks/gitlab/backup_rake_spec.rb` to `lib/tasks/gitlab/backup.rake` in D01.
API schema fixtures keep their original T02 driver.

When extending the table, inspect a pinned source unit and its specs. Use an
exact file for mixed directories and a component only for a coherent subtree.
Keep an unknown sibling as a negative control. Run the focused checks from the
repository root.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_source_owners --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_inventory --timeout 90
```

Recompile with the same review inputs and `--previous` as above. For an
ownership-only update, check that only previously unclassified rows were
remapped. Counts, dispositions, scenario bindings and exclusions must be
unchanged. An explicit review still overrides the table. An unknown sibling
still blocks approval, and a routed discovery still needs a disposition.
Rebuild any bound selector index after a routing change. Retain the original
lock with historical evidence.

## Apply the CE 19.6.2 routing review

The optional [routing review](ce-19.6.2-routing.jsonl) assigns the 21 previously unclassified service settings in `config/gitlab.yml.example`. It also records the pinned declarations of `gitaly_enforce_requests_limits` and `gitaly_mep_mep`. Both have type `undefined` and default to off. Keep the two flags in scope.

```bash
compile --reviews tests/compat/benchmark/ce-19.6.2-routing.jsonl \
  --previous "$out/first" --out "$out/routing"
cat "$out/routing/diff.json"
```

The review also assigns 2,316 previously unclassified source rows from 2,236
files. Each entry selects an exact kind and ID. Methods retain their own anchors
and the file's driver. These decisions do not apply to a new file under the
same directory. Review assignments when changing the source pin or owner rules.

- Use the feature description and responsible group for flags. For example,
  the decision log concerns work items (W04), while MLflow limits concern
  model artifacts (W08). A flag can still need a separate CE availability check.
- Assign source-specific helpers and tests to the workflow they exercise.
  Shared UI infrastructure, standalone brand images and reusable test utilities
  go to W11 for review. In particular, the logo and illustrations
  `aws_logo.svg`, `experienced.svg` and `novice.svg` have no confirmed consumer
  in this tree. Their assignment covers the static assets only. Likewise,
  `spec/fixtures/sample_schema.json` is an empty shared schema with no
  identified consumer. It stays in W11 for review.
- Distinguish tools by their job. The permission generator goes to W01 and
  the backup CLI to D01. Neither assignment proves an executable case.

Against a fresh inventory without reviews, expect 2,339 remapped keys, no
additions, removals or exclusions and zero behavioral passes. The reviewed
inventory has no unclassified rows. All 2,339 still need a disposition. To
use additional reviews, merge fields for each key into a single object in a
private copy.

To combine a verified local REST queue with the repository contracts, follow
the [T02 review procedure](rest_review.md). It requires an explicit choice
for each displaced case and leaves the original inventory unchanged.

## Review a discovery

Pass a private UTF-8 JSON Lines file with `--reviews`. One object may update each key. The following lines illustrate alternatives for different rows. Replace the sample scenario, reason and review reference with verified ones before use.

```json
{"kind":"rest","id":"GET /projects/:id","domain":"W02","scenario_ids":["project.read.private"],"fixture":"private-project","clients":["REST v4"],"roles":["owner","outsider"],"data_states":["existing","revoked"]}
{"kind":"ce_model","id":"app/models/project.rb","disposition":"linked","target":["rest","GET /projects/:id"]}
{"kind":"ce_service","id":"app/services/projects/transfer_service.rb","disposition":"required","domain":"W02","scenario_ids":["project.transfer"],"fixture":"nested-groups","clients":["REST v4"],"roles":["owner"],"data_states":["before","after"]}
{"kind":"ce_app","id":"app/serializers/README.md","disposition":"support","reason":"Documentation for serializers","review":"#853"}
```

[Multi-example QA files](qa_source_links.md#review-a-spec-that-declares-several-examples) may use `targets` in place of `target`. This form requires all sibling ID pairs, in sorted order, with the same source, blob and owner. Each required QA key keeps its own legs and bindings. The file receives no behavioral vote.

The example project model link illustrates how to track a source obligation. A single detail request cannot establish parity for the model. Promote independent actions to their own cases. Files and lexical declarations initially have `needs_review` and no required legs. Repository markers such as `.keep` have `support`. A linked row needs an existing required target, while a manual support decision needs a reason and a review reference. Neither creates additional behavioral cases. A required contract cannot be demoted to support. Required cases cover A, B, C, converted forward, converted reverse and rollback on isolated installations.

T01–T05 route drivers. W01–W11 route product domains, including W07R for Runner jobs and W08O for OCI. D01–D07 route storage work. A W11 fallback marked `unclassified` blocks approval even after a reviewer sets `disposition` to `required` and supplies all scenario bindings. Set `domain` explicitly to confirm W11 or choose another owner. Owners can supply a domain and, when established, a candidate source anchor and a static implementation state of `absent`, `partial` or `needs_tests`.

For an undefined flag include `flag_review` with `ce_blob` from the row, `evidence` equal to the exact CE path followed by `#L` and `flag.type_line`, a nonempty `reason` and an issue number in `review`. This resolves only the flag metadata question. A missing type declaration remains blocked. Only a separate `exclusion` with reason `EE-only`, an existing pinned CE source path and line in `evidence` and a review issue can record an exclusion. The compiler checks references offline. A maintainer must assess the justification, including availability on a real CE instance.

## Link a single GraphQL declaration to its required operation

The optional [GraphQL review](ce-19.6.2-graphql-links.jsonl) links 434 frontend
documents and 12 files under `app/graphql/queries/`. Each file declares one
named server operation in the pinned CE source. Its T03 operation stays
required on all six legs. The source link gives no credit for a UI flow,
an independent fragment, an upstream test or an executed request.

Use the routing review above as the comparison point. These two files have
disjoint keys.

```bash
cat tests/compat/benchmark/ce-19.6.2-{routing,graphql-links}.jsonl > "$out/linked.jsonl"
compile --reviews "$out/linked.jsonl" --previous "$out/routing" --out "$out/linked"
cat "$out/linked/diff.json"
```

Expect 446 remapped keys, no additions, removals or exclusions, and 132,829
discoveries still awaiting a disposition. To review a change, parse the
pinned CE blob with GraphQL 16.11.0. Keep only a sole operation with no
imports, fragment spreads, local directives or directives beyond standard
`@skip` and `@include`. Check the name and line against the T03 inventory.
Require a valid CE server document with the same printed declaration before
and after projection. The compiler also checks that the target is the sole
required operation from this path, has the same blob and owner, and has no
`@client` marker. Changing a target to another known operation blocks the
scope with `broken_link`.

For documents that depend on fragments, use the separate
[imported operation review](graphql_imports.md). It checks the full CE
document against the browser loader and leaves the fragment files independent.

## Limits and offline checks

For Ruby relations and validations the compiler consumes the full leading
identifier before looking for a literal symbol, quoted field or validator
constant. Option labels such as `validates:` keep the colon. Grape validators
such as `validates mutually_exclusive:` retain the option. Computed arguments
and multiline calls keep the leading identifier and line for review.
An identifier such as `validated_url` can be a local variable. Treat the
entry as a lexical hint until its use has been checked.

Recompile older drafts against the previous directory. An anchor with
a corrected key appears as a removal and an addition in the diff. Check
the original file and line as well as the key before carrying a review
forward. New hints still need a disposition.

File enumeration follows the selected CE tree in [ce_sources.py](ce_sources.py). Ruby declarations and DDL objects use lexical hints with line numbers. They can miss dynamic definitions and include nested declarations. RSpec, QA and Jest source files remain distinct from executed examples. REST anchors refer to the CE mount and the exact route capture. Web anchors use the entry, template or routes file. A GraphQL file containing `@client` requires separate analysis of client state and transmitted fields. No live behavior follows from static availability.

```bash
python3 -B scripts/compat.py check
python3 -B scripts/compat.py run compat.benchmark.test_inventory
ruff check --no-cache tests/compat/benchmark
```

The tests include a complete synthetic scope that earns zero behavioral passes, malformed or duplicate route mappings, removed methods, unknown flags, invalid reviews and a corrupted previous lock. To exercise input rejection from the CLI, remove one data row from a copy of the E8 plan and use the copy as `--e8`. Expect exit 2 before creating a new lock.
