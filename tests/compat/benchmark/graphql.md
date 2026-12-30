# GraphQL source and execution evidence

Use Python 3.12, Git, Node and the same local `graphql@16.11.0` installation
as [the existing comparison suite](../graphql_catalog.cjs). Set
`GRAPHQL_MODULE` to the absolute package directory. The importer requires
the complete [F01 inventory](inventory.md) and Git objects for the
GitLab FOSS CE 19.6.2 revision `1d622aeef067af01274e9569ac3760c8c15c7e1d`.
Use a fresh output file outside the repository.

```sh
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_graphql_inventory --timeout 90
GRAPHQL_MODULE="$GRAPHQL_MODULE" node --test "$b/graphql_documents.test.cjs"
python3 -B "$b/graphql_inventory.py" --scope "$SCOPE_DIR" --ce-source "$CE_CHECKOUT" \
  --graphql-module "$GRAPHQL_MODULE" --out "$OUT/graphql-sources.json"
```

## Source mode

The importer checks 991 unique operation IDs and 953 root IDs separately.
It verifies the plan digest, per-kind counts, file blobs and declaration lines.
The original CE source introspection has digest
`1f17039d94992b390ad34a53d6b5a4e331fae8a0d25d9cc68edd812cb7fc84d9`.
The archived control used by #42 has a different digest. Source validation
cannot substitute for a fresh CE observation.

The importer reuses #42's operation loader and root comparison. The report
includes variable type and default, fragment-expanded document digest,
aliases, selected field types, referenced roots, and the enum and input
object definitions. GraphQL.js validates projected selections independently
against each available schema. `uncovered_roots` lists CE roots without a
source selection. The `page_info` marker tracks the selected field name
even when its response key is an alias. A selection does not imply execution
or validation success.

Quality runs the six Node projection tests with the same GraphQL package as
the CE catalog. Keep the two TAP totals in the frontend job in sync when
adding tests. A skipped case or empty collection fails the job.

| CE source classification | Count | Required evidence |
| --- | ---: | --- |
| Server | 875 | Actual operation and response on each required leg |
| Local only | 109 | Browser interaction, local resolver and resulting state |
| Mixed | 6 | Apollo state plus the captured network request and response |
| Unresolved EE import | 1 | Review applicability of the `iteration` fragment |

The text `@client` occurs in 115 operation files. `getSecurityTrackedRefs`
mentions it in comments. `getStates` inherits local selections through a
Terraform fragment. The AST determines the classification. `getPageInfo`
stays local. A projected document describes a possible server request.
Only an actual network observation can establish what Apollo sent.

## Disposable candidate mode

Add `--local` to the command with a new output file. Supply `FORGE_BIN`,
PostgreSQL utilities in `PATH` and, when needed, `PGSHAREDIR`. This starts
a local candidate and a temporary PostgreSQL cluster on a Unix socket.
It queries the candidate schema once and sends the pinned `currentUser`
operation as the fixture owner and anonymously. The record retains the
binary and document digests, role, data shape and error paths. A missing
field differs from a present null. The value of `scope_gitcrab_sha` identifies
the inventory baseline. The executable is identified independently by its
digest. This mode cannot certify a CE comparison.

## Import a paired #42 run

Use the complete browser capture procedure in the
[compatibility guide](../README.md). Replace `--local` with the following
arguments, taking the run ID and binary digest independently from the producer.

```sh
--pair "$OUT/ce-responses.json" "$OUT/forge-responses.json" "$RUN_ID" "$BINARY_SHA256"
```

The importer reconstructs all 66 browser queries and the sidebar mutation
from pinned source. It checks CE and candidate pins, run ID and binary digest.
The existing #42 comparator verifies the bundle digest, all roles, variables,
pagination, individual writes and denied operations. The two-document fallback
cannot establish a comparison. A failed operation stays in the output and
causes a nonzero exit. Source validation never clears a failed write.

The current adapter only imports the observations preserved by #42. Missing
cursor follow-ups, complete error paths for legacy captures, subscription
events, opposite-origin writes and fresh reads remain separate work.
Root rows link regression issues #728, #729, #730, #769, #772, #792 and #825.
Neither static rows nor individual request counts contribute behavioral votes.

## Plan the next T03 requests offline

Use the [request planner](graphql_plan.md) to separate roots without a
source selection from those without a recorded request. It also lists
operations awaiting a client, fixture or review.

## Link direct CE mutation classes to the schema

Run this private F01 review on an unapproved draft. It uses Python 3.12,
Git and Ruby with Ripper and JSON (tested with Ruby 3.4.5). The parser
reads Git blobs as data. It does not load the application. Supply separately
recorded receipts for the scope lock and profile.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/mutation-links")
python3 -B "$b/graphql_mutations.py" write "${args[@]}"
python3 -B "$b/graphql_mutations.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_mutations --timeout 90
```

Inspect every proposed link in `source-links.jsonl`. Require a single class
with an explicit literal `graphql_name`, a unique direct mount under
`Types::MutationType` and a required root in the same domain. Only
experiment, deprecation, Gitaly and scope metadata may accompany a mount.
Skip aliases, acronyms and unsupported naming conventions. Verify the
field name, non-null input object and payload type against the pinned
introspection and confirm the source and schema lines.

On a subsequent draft the same command can propose a method link for
an already linked mutation file. It rechecks the mount and schema against
that exact target. Ripper must find a single direct instance definition of
`resolve`. Its identifier line must equal the lexical `#resolve@1` source
line and a second lexical definition disqualifies the file. The method and
class must have the same domain. Review the recorded method, GraphQL name
and mount lines. Dynamic dispatch and inherited methods remain unresolved.

After review, rebuild F01 with the new reviews and the original scope
as `--previous`. The diff should contain only the proposed file or method keys
under `remapped`. Keep all existing scenarios, profile bytes, roles and
six required legs. This records source provenance, with zero requests,
zero behavioral passes and no approval.

## Trace private helper calls inside a mutation

Use a draft containing both reviewed links for the mutation class and
its direct `resolve` method. Keep the same inputs and trusted Ruby as in
the mutation review. Supply a fresh output directory.

```bash
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/mutation-helpers")
python3 -B "$b/graphql_mutation_helpers.py" write "${args[@]}"
python3 -B "$b/graphql_mutation_helpers.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_mutation_helpers --timeout 90
```

The pass rechecks the direct mount, literal GraphQL name, schema input
and payload, then compares the two previous links to that same required
root. It inspects class declarations in `app/graphql/mutations/` for
reopened owners and subclasses. Check `ancestry` back to
`Mutations::BaseMutation`. Classes with additional top-level statements,
mixins or ambiguous parents remain open.

Each `calls` entry in `source-links.jsonl` records a call line, definition
line, method name and positional argument count. For example, in
`app/graphql/mutations/alert_management/alerts/set_assignees.rb`,
`resolve` calls `set_assignees`, which calls `find_target_users`.
Each private method must have one matching call in that class. A nested
block, another receiver, an inherited name, a prior review or a different
domain blocks the affected chain. Inspect each method against the class
blob. A call in a conditional branch remains a static reference.

Recompile the proposed reviews against the input draft. Check that the
diff remaps only the proposed `ce_method` keys. The profile, previous
source links, root cases and six required legs must be unchanged. This
review executes no mutations and leaves missing behavioral cases open.

## Review mutation finders called through authorization

Use the mutation draft inputs above and choose a new output directory.
This pass also accepts a draft with the private helper decisions already
applied. Run it from a clean GitCrab checkout.

```bash
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/mutation-finders")
python3 -B "$b/graphql_mutation_finders.py" write "${args[@]}"
python3 -B "$b/graphql_mutation_finders.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_mutation_finders --timeout 90
```

Check the proposed `ce_method` links to required mutation roots. The
class and its `resolve` method must already point at the same field.
The review repeats the schema, mount, ownership and ancestry checks.
It pins the [base class](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/graphql/mutations/base_mutation.rb#L7)
and the [authorization concern](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/graphql/authorize/authorize_resource.rb#L56-59)
that forwards the positional and keyword arguments to `find_object`.
Inspect all nine dependency blobs in `summary.json` before applying the draft.

For example, the [custom attribute mutation](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/graphql/mutations/groups/custom_attributes/set.rb#L36-51)
assigns the result of `authorized_find!(full_path: group_path)` on line 37.
Its own `find_object(full_path:)` on line 49 accepts the same keyword.
Check both lines, the forwarded arguments and included concerns in the
`calls` entry of `source-links.jsonl`. A second call, an unreviewed
mixin, a computed receiver, a splat or a call confined to a nested block
leaves the method unresolved.

Rebuild F01 against the prior scope after reviewing the links. Expect only
the new `#find_object@1` entries under `remapped`. The profile and existing
T01 request specs, T02 routes and T03 contracts stay unchanged. These
source links prove no actual authorization or execution. All six legs
still require behavioral evidence.

## Link a T01 mutation spec to one reviewed T03 field

Use a draft containing both the class and resolver reviews above. Keep
the original review stream and full profile. Select a fresh private output
directory and supply both independently recorded receipts.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/mutation-specs")
python3 -B "$b/graphql_mutation_specs.py" write "${args[@]}"
python3 -B "$b/graphql_mutation_specs.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_mutation_specs --timeout 90
```

The pass parses `spec/graphql/mutations/**/*_spec.rb` with Ruby Ripper.
It checks the pinned spec helpers and matcher. Each file must describe
one literal mutation class and match its implementation path and domain.
Replay the unique mount, ancestry, schema input and payload, then require
both earlier reviews to point to that same six-leg field.

Inspect the spec and implementation blobs, owner, mount, resolver and
expectation lines in `source-links.jsonl`. Two forms qualify.

* A spec using `GraphqlHelpers` must reference `resolve` directly on
  `described_class.new(...)` or through a single outer `let(:mutation)`
  or `subject(:mutation)` constructor. Check every recorded call and
  constructor line. Literal checks on `described_class.graphql_name` must
  agree with the mutation. Shared examples, shadowed factories and
  other receivers remain open.
* A file containing only a permission example must pass the same literal
  symbol to `require_graphql_authorizations` as its class passes to
  `authorize`. For example, the tag creation spec on line 6 checks
  `create_repository_tag` against line 40 of
  `app/graphql/mutations/repositories/tags/create.rb`. The evidence records
  the matcher and directive under `authorization` and leaves `calls` empty.

Rebuild F01 against the input scope and check that only the proposed
`ce_spec` keys changed. The links preserve T01 ownership, all existing
cases and every required T03 leg. Expectation lines locate source
declarations. The review runs zero RSpec examples and zero requests.
It cannot validate assertions, dynamic dispatch or CE parity.

## Review direct CE query resolvers

Use the same inputs as the mutation review, with a fresh output directory.

```bash
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/query-links")
python3 -B "$b/graphql_queries.py" write "${args[@]}"
python3 -B "$b/graphql_queries.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_queries --timeout 90
```

Review the literal field declaration in `app/graphql/types/query_type.rb`,
the resolver class and the introspection field under `Query`. A proposal
requires a unique direct field and resolver, a simple symbol name, literal
nullability matching the pinned schema and the same T03 domain. The parser
skips block declarations, dynamic resolver expressions, ambiguous names
and unsupported options. A separate method link requires exactly one
direct `def resolve` at the line recorded in the source inventory.

Verify the new review file against the original inputs before compiling
the next draft. Check that the profile is byte-identical. These links show
source locations only. They do not execute a request, check dynamic Ruby
dispatch or complete a behavioral contract.

## Review fields with methods on QueryType

Use the direct resolver inputs with a fresh output directory. This separate
pass covers ten fields defined by instance methods on the pinned CE type.

```bash
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/inline-links")
python3 -B "$b/graphql_inline.py" write "${args[@]}"
python3 -B "$b/graphql_inline.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_inline --timeout 90
```

Inspect the field, Ruby method and schema locations in `source-links.jsonl`.
For example, `Query.milestone` at line 139 of `app/graphql/types/query_type.rb`
uses a global ID and requests lookahead. The method on line 339 takes
both required keywords. Ripper checks unique declarations and signatures
against the reviewed blob. The field must agree with the required T03 root
on nullability and the method must share its domain. Gitpod and restricted
visibility levels have different method and root domains and stay open.
The shared application settings helper has no direct field.

Recompile with the verified reviews and the prior scope as `--previous`.
Only the proposed `ce_method` keys should change. Check that the profile
is identical. This pass makes no requests, verifies no runtime dispatch
and awards zero behavioral passes.

## Trace reviewed Query resolvers to CE specs

First recompile the F01 draft with the reviewed Query links. Use its
scope, receipts, reviews and profile as inputs. Point the output at a
fresh private directory.

```bash
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --reviews "$REVIEWS" --e8 "$E8" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/query-spec-links")
python3 -B "$b/graphql_query_specs.py" write "${args[@]}"
python3 -B "$b/graphql_query_specs.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_graphql_query_specs --timeout 90
```

The pass replays each eligible Query field against CE introspection, its
resolver declaration and the reviewed line of `def resolve`. For a spec in
`spec/graphql/resolvers` it requires a matching path and RSpec owner, the
pinned GraphqlHelpers import and a direct `resolve(described_class)` call.
It traces a restricted set of expectations through direct receivers,
local results, subjects and single-expression helpers. Every accepted
resolver call needs a corresponding example in the same lexical scope or
a child context. Ambiguous owners, shared contexts, substitute schemas
and untraced calls remain pending.

The pinned GraphqlHelpers method on line 701 checks the class and message
of the value its block returns. For `expect_graphql_error_to_be_created`,
require one expression tracing to the resolver, a literal GitLab GraphQL
`ArgumentError` or `ResourceNotAvailable` class and at most one literal
message. Each accepted `error_blocks` entry records the example, helper
and resolver call lines. Changing the class or returning a different
expression invalidates that witness.

A helper may wrap a single resolver call in `force` when the spec explicitly
includes the pinned `Gitlab::Graphql::Laziness` module immediately after
GraphqlHelpers. The parser distinguishes a single-value RSpec `include`
matcher from a module import. A nullable connection type matcher must
agree with the resolver's single explicit `type` declaration and the
Query field must be nullable. Neither matcher replaces a resolver call.

Inspect `source-links.jsonl` for the two source blobs, mount, method, call
and example lines. A proposed link identifies a file's source owner only.
Some examples in the file may use other assertion styles. Run T01 to
enumerate and execute examples, and T03 to check the actual wire response.
The profile and all six required legs stay unchanged. These links add
zero votes and cannot establish authorization or dynamic Ruby dispatch.
