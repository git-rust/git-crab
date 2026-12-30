# Enumerate upstream QA examples

The collector resolves GitLab FOSS CE 19.6.2 QA declarations from commit
`1d622aeef067af01274e9569ac3760c8c15c7e1d`. It executes RSpec discovery
in a new archive with no instance URL, credentials or application services.
Example bodies never run. A dry run always contributes zero behavioral passes.

The [frontend source inventory](jest_sources.md) accounts for the separate
T01 Jest family and includes native registration for two shared specs.

## Rails spec source locations

For the separate T01 `ce_spec` family, bind the F01 file anchors to the
pinned Git tree. With Ruby 3.4 and Prism available on PATH, run the
following from the repository root. Use a private output path outside the
checkouts and scope. Keep the lock receipt from the inventory build.

```sh
for mode in write verify; do
  python3 tests/compat/benchmark/rails_sources.py "$mode" \
    --ce-source "$CE_SOURCE" --scope "$SCOPE" --scope-receipt "$RECEIPT" \
    --out "$PRIVATE/rails-sites.json" || exit 1
done
```

The report distinguishes 12,647 `*_spec.rb` files, 1,577 additional
`spec/support/**/*.rb` inputs and 1,567 other files retained by blob ID
only. Prism parses the selected blobs without loading Rails or executing
source. Each site records the one-based line and byte column of the method
name, method, one-based parent index in that file (zero at the root), block
presence and whether another Ruby block encloses the declaration. The
projection pins all of these fields. Verification rebuilds it from Git.

There are 153,120 static example calls, 147,429 groups, 7,329 shared
definitions and 28,510 inclusions. A loop can register many examples at
one location. Shared definitions may be unused or included repeatedly.
The visitor skips method and example bodies, does not evaluate conditions,
and cannot resolve runtime aliases or dynamically generated names.
Native collection remains unknown. These counts provide no behavioral
passes and do not change the F01 plan.

## Offline setup

Use Python 3.12, Git with `--no-lazy-fetch`, Ruby 3.4.10 and Bundler 4.0.19.
Restore the local gem cache for the pinned `qa/Gemfile.lock` into an isolated
directory. Its SHA-256 is
`3703431370af81f39061f31222a4093259b5e6b4019cb8c7d2bd835d7974e78b`.
With the exact source checkout and an absolute `BUNDLE_PATH` outside it,
prepare the bundle from cached packages in a disposable copy if needed.

```sh
export BUNDLE_FROZEN=true BUNDLE_WITHOUT=development:ci BUNDLE_AUTO_INSTALL=false
(cd "$DISPOSABLE_CE/qa" && bundle install --local && bundle check)
```

Generate the [F01 inventory](inventory.md) first. A provisional inventory can
drive discovery. Its approval state remains visible. The collector checks all
368 IDs, source blobs, lock totals and plan digest and uses a fresh output file.

```sh
b=tests/compat/benchmark
python3 -B "$b/rspec.py" --ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --out "$OUT/all.json"
python3 -B "$b/rspec.py" --ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --out "$OUT/smoke.json" --tag smoke
python3 -B scripts/compat.py run compat.benchmark.test_rspec --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_rspec_controls --timeout 90
```

The runner uses native RSpec with seed 20261, C.UTF-8, UTC and QA dry-run
mode. It inspects all examples and records the selected subset separately.
A missing dependency, changed ID set or zero runnable selections blocks the
command. The report retains the declaring ID, definition and inclusion
locations, expectation name, flags, dependency tags and E8 assignments.
`ready` means selected for discovery. The real QA instance runner can add
filters for service availability, credentials, feature flags or quarantine.

The unfiltered catalog has 93 API and 275 browser declarations. Each
`families` entry reconciles two partitions of the same upstream IDs.

* `translated + unassigned = collected` for this adapter. Three Users
  API IDs carry translations, independently of selection.
* `attempted + skipped + not_run = collected`. Discovery attempts zero
  examples. Skipped here includes filtered, skipped and pending entries.
  Ready entries stay in `not_run`.

The 12 E8 assignments overlap these partitions. The [local inherited
Developer review](qa_review.md) counts its own attempted IDs separately.
Never add those counts as passes or combine reports as independent votes.
`sources` records F01 file counts for QA, Rails specs and Jest. Only
successful QA discovery supplies example totals. A blocked QA run and
families without a collector have null example counts.

## Native shared example control

Before collecting upstream QA, the command runs the local
[shared fixture](rspec_fixture.rb) three times in the temporary archive.
`controls.shared.examples` records the owner and guest identities, the
common definition on line 4 and their inclusion site on line 10. The
second run adds `--tag selected`. Both identities must remain ready while
the skipped and pending examples become filtered. The third run selects
`--tag no_match`. RSpec Core 3.13.0 clears the groups in its world when
nothing matches. The formatter retains the original roots so the report
can distinguish four filtered entries from an empty collection. Missing
records, changed scoped IDs and selection drift block discovery. None of
the four fixture entries enters the upstream catalog.

When the complete QA discovery selects zero runnable examples, its exit
code is 1. The blocked report includes the validated catalog and family
totals if all 368 IDs were present. An incomplete collection remains a
separate blocker without an example count.

The [missing dependency fixture](rspec_missing.rb) deliberately requires
an absent local module with gems disabled. Only a LoadError for that
module yields the expected exit 43. Missing Ruby, other failures and
unexpected success block collection. This control runs after the locked
bundle checks. An unavailable real gem still blocks the run.

## Offline discovery of 47 declarations with RSpec Core

The [shared example runner](rspec_shared.py) loads 13 unchanged CE files
whose shared definitions are local to the files. It checks the source
blobs against F01, loads RSpec with `--dry-run` and uses no QA application
modules, browser, server or credentials. This smaller check accepts
Ruby 3.4.x and records the patch version. Full QA discovery still requires
Ruby 3.4.10, Bundler 4.0.19 and the complete dependency set above.

Supply `rspec-support-3.13.0.gem` and `rspec-core-3.13.0.gem` in a local
cache directory. The command checks each package against the CHECKSUMS
section of the pinned CE QA lock, then extracts the runner and libraries
in a private temporary directory. It installs no gems. Use a fresh output
path outside the source, scope and cache directories.

```sh
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_rspec_shared --timeout 90
for mode in write verify; do
  python3 -B "$b/rspec_shared.py" "$mode" --ce-source "$CE_CHECKOUT" \
    --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_RECEIPT" \
    --gem-cache "$GEM_CACHE" --out "$OUT/shared.json" --tag smoke
done
```

The unfiltered catalog digest covers titles, IDs, definition and inclusion
sites, feature categories, flags, boolean tags and selection state. It
includes 13 API and 34 browser examples. Of those, 43 use shared blocks.
The smoke run must select exactly six and retain the other 41 as filtered.
Repeat with `--tag no_match` and a different output path to exercise the
empty selection. Both write and verify must report 47 filtered, zero
ready and exit 1. Missing packages, lost examples or a changed report
produce exit 2. The remaining 80 API and 241 browser declarations are
listed as counts under `not_collected`. No example body runs and all
product comparison legs remain blocked.

## Extended native QA discovery

Use the same two offline gems and Ruby 3.4.x as for shared discovery.
The extended catalog checks all 212 feature spec paths against the CE
Git tree and all 368 IDs against F01. It verifies a source manifest
covering the untouched specs and nine helper or shared context files
before Ruby loads them. It also checks the [reviewed dependency
sites](rspec_catalog.py) and the original 47 examples within the
larger catalog. The two catalogs overlap. Do not add their counts.

```sh
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_rspec_catalog --timeout 90
for mode in write verify; do
  python3 -B "$b/rspec_shared.py" "$mode" --catalog extended --tag smoke \
    --ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_RECEIPT" \
    --gem-cache "$GEM_CACHE" --out "$OUT/extended-smoke.json"
done
```

| Family | F01 IDs | Native declarations | Selected by smoke | Outside this runner |
| --- | ---: | ---: | ---: | ---: |
| API | 93 | 82 | 12 | 11 |
| Browser | 275 | 230 | 56 | 45 |
| Total | 368 | 312 | 68 | 56 |

RSpec Core enumerates 184 files, including 58 shared example inclusions.
Each of the remaining 56 IDs in 28 files has an `unloaded` entry with its
CE path, blob, required legs, family and dependency lines. A file can
need multiple dependencies. These include the parameterized DSL, QA
extension hooks, external contexts, Parallel, Praefect and FIPS key
selection. They remain required and are excluded from the dry-run
selection counts. Missing sources or helper bytes, a changed boundary
or any omitted ID block verification with exit 2.

Repeat both commands with a fresh path for each additional filter.
`--tag all` uses the unfiltered catalog of 312. `--tag no_match` retains
312 filtered and 56 unloaded entries and returns 1 for both commands.
`--tag metrics` selects three declarations. The first example in
`api/8_monitor/metrics_spec.rb` calls `skip` inside its body on line 20.
The report records that line as `body_skip_site`. It keeps RSpec's
`ready` selection because a dry run never executes the body. The three
Users API translations and the twelve E8 assignments retain their IDs.
Product attempts and behavioral passes remain zero. This mode does not
evaluate the application runner's runtime filters or boot Rails.

## Full QA registration using a limited set of modules

Use [rspec_modules.py](rspec_modules.py) to resolve the 56 IDs that lack
dependencies in the extended mode. The full catalog includes all 312
previous declarations and verifies their separate digest. It loads the
original FOSS edition hooks, QA contexts, helper classes, Parallel and
the parameterized DSL. It does not initialize the application, invoke
service managers, generate keys, execute hooks or run test bodies.

| Family | Native IDs | Smoke | Outside this collector |
| --- | ---: | ---: | ---: |
| API | 93 | 12 | 0 |
| Browser | 275 | 59 | 0 |
| Total | 368 | 71 | 0 |

All 212 original spec files, 22 QA helpers and two edition files are
bound by a source manifest. Every ID, example location, title, flag
and shared inclusion must match the pinned registration. Six examples
point to an npm shared context at line 36. Each retains the definition
blob separately from the spec and its inclusion. The independent
[QA table parser](rspec_parameters.py) reconciles 17 examples including
16 named datasets. The 71 shared inclusions and 71 smoke selections
are different subsets. A dry run cannot observe conditional skips in
the example body. The metrics skip stays visible in the report.

### Prepare a private cache

Use Linux with Ruby 3.4, RubyGems, the matching development headers, a
C compiler, make and an executable temporary directory. The local
registration control used Ruby 3.4.5. The full QA environment above still
requires its own pinned Ruby and Bundler. This collector installs 24 gems
from a verified cache into a fresh private directory on every invocation.
It does not load the rest of the bundle. RubyGems runs offline and builds
native extensions, including Prism, inside the temporary directory.
The separate source table parser uses the Prism bundled with Ruby.

List the exact archives and expected SHA-256 values before staging
them in `GEM_CACHE`. Supply the original files from the pinned QA cache.
Use the same CE checkout and F01 inventory for all runs.

```bash
set -euo pipefail
umask 077
b=tests/compat/benchmark
git -C "$CE_CHECKOUT" show 1d622aeef067af01274e9569ac3760c8c15c7e1d:qa/Gemfile.lock |
  PYTHONPATH="$b" python3 -B -c '
import sys, rspec_modules as qa
lines = sys.stdin.read().split("\nCHECKSUMS\n", 1)[1].splitlines()
for name, digest in sorted(qa.pins(lines, qa.GEMS).items()):
    print(digest, name + ".gem")
'
python3 -B scripts/compat.py run compat.benchmark.test_rspec_modules --timeout 90
args=(--ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_RECEIPT"
      --gem-cache "$GEM_CACHE" --out "$OUT/full-qa.json")
python3 -B "$b/rspec_modules.py" write "${args[@]}"
python3 -B "$b/rspec_modules.py" verify "${args[@]}"
```

Use a new private report path for each filter and give both commands
the same option. `--tag smoke` selects 71 IDs, `--tag metrics` selects
three and `--tag no_match` retains all 368 filtered IDs and returns 1.
A missing archive, changed catalog or mismatched replay returns 2.
A successful unfiltered run confirms registration only. It leaves 368
results at `not_run`, all transfer legs blocked and zero behavioral passes.

## Named QA datasets

The [parameter check](rspec_parameters.py) reads all six feature specs with
`with_them` from the pinned CE tree. It checks every generated ID against
the [F01 inventory](inventory.md), including the ordinary example alongside
the container registry table. It preserves the row label, typed values,
lines for `where`, the row, `with_them` and `it`, and the source blob.
Ruby symbols appear as objects with a `symbol` key. The only token data
are public names and types from the spec source.

| Browser spec | Table lines | Example line | Rows |
| --- | --- | ---: | ---: |
| Self-managed registry without TLS | 38–55 | 78 | 3 |
| Dependency proxy | 39–59 | 86 | 3 |
| Maven project | 50–67 | 79 | 3 |
| NuGet group | 65–71 | 98 | 3 |
| NuGet project | 42–59 | 82 | 3 |
| Auto DevOps templates | 25–29 | 50 | 1 |

The registry example at line 131 uses TLS. It has the same title as
line 78 and no dataset. The NuGet group table puts CI job credentials
second. The project table puts them third. The parser preserves these
orders and the upstream field names, including `maven_header_name` in
the NuGet project spec.

For source inspection use Ruby 3.4 with Prism and JSON available under
`--disable-gems`. The report records both Ruby and Prism versions. Supply
the SHA-256 of `scope.lock.json` from the F01 run. Keep new output files
outside the source and scope trees.

```sh
b=tests/compat/benchmark
ruby --disable-gems "$b/test_rspec_parameters.rb"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_parameters --timeout 90
for mode in write verify; do
  python3 -B "$b/rspec_parameters.py" "$mode" --ce-source "$CE_CHECKOUT" \
    --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_RECEIPT" --out "$OUT/tables.json"
done
```

Source inspection parses literal hashes and pipe tables without evaluating
their contents. It gives ID candidates in declaration order. The
`source_only` report leaves `native` and `ready_datasets` null.

For a separate native check, repeat both commands in the loop with
`--native` and a fresh path. Use the exact QA bundle above. An optional
`--tag registry` exercises filtering. The check calls the same discovery
runner on all 368 IDs and compares the 17 declarations against the line,
blob, title and dataset name. Filtered, skipped and pending entries keep
their data. The report retains the catalog digest and totals for both
families. Exit 1 means discovery succeeded but selected no ready datasets.
Exit 2 blocks on missing prerequisites, zero runnable examples in the
catalog, mismatched identities or a changed report.

Both modes leave every example at `not_run`. Neither starts a browser,
registry, job or product server. All transfer legs remain blocked.

## Three translated Users API checks

[rspec_users.py](rspec_users.py) follows
`qa/qa/specs/features/api/9_tenant_scale/users_spec.rb` lines 11, 18 and 27.
The list case expects HTTP 200. Filtering by the signed-in username additionally
requires exactly that user. An unused username must yield an empty array.

Build the F02 profile with `[users.case(name) for name in users.MAPPING]`.
Use the locked run and an authenticated `read(path, query)` callable per side
that returns the real status and decoded JSON from an isolated loopback lab.
The caller supplies equivalent synthetic owners and an unused name and
confines the HTTP client to its own server. The adapter verifies the current
user first and emits only the status and the projection required by each
expectation. It persists no usernames, tokens or response headers.

```python
shard = users.produce(run, scope, profile, side, read, owner, unused_name)
```

Collect both shards through F02, seal the evidence and verify its receipt.
Pass the verified events and `users.policy(name)` to F05 for leg A, attempt 1.
The offline tests compare synthetic replies through a sealed F02 ledger.
A changed candidate yields `difference`. A 500 or empty response for the
known user on the CE side yields `invalid_oracle` whether the candidate
returns the correct user or repeats the error.
These translated checks use their own client identity. They leave native
client execution and all transfer legs pending. The F01 plan remains unchanged.

## Three translated project webhook checks

The [pinned QA file](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/specs/features/api/1_manage/integrations/webhook_events_spec.rb#L239-295)
checks a tag, a release and a deployment transition. With the
[local server prerequisites](rspec_inherited_local.md), a verified F01
receipt and 750 MiB of temporary space, use a fresh private output path.

```sh
python3 -B tests/compat/benchmark/rspec_webhooks.py \
  --ce-source "$CE_SOURCE" --scope "$SCOPE" --scope-receipt "$RECEIPT" \
  --binary "$FORGE_BIN" --source-sha "$SOURCE_SHA" \
  --binary-sha256 "$BINARY_SHA256" --out "$PRIVATE/hooks.json"
```

One local owner pushes a deterministic commit to three private projects,
each with a separate loopback receiver and a single enabled trigger.
The deployment is an API record for a testing environment. No jobs run.
The receiver acknowledges every valid delivery, preserving the existing
[issue retry test](effects.md) as a separate mode. Require one tag event,
one release event and two distinct deployment events within 30 seconds.
Compare each body with the project journal, including redaction of the
synthetic Git author's email. Verify the same journals after restart,
an empty delivery queue and no new requests. Release creation and
publication require UTC milliseconds, the Git commit requires whole
seconds with a numeric offset and deployment success requires milliseconds
with a numeric offset.

Exit 0 indicates a local match, 1 a timestamp or restart difference and
2 a blocked check such as an incomplete or unrelated delivery. Only
counts, classifications, pinned inputs and private digests are retained.
These three translations do not execute upstream QA, contact a shared
server, perform a deployment or provide paired results.

## Remaining scope

This slice covers QA discovery. Rails RSpec, Jest and actual browser sessions
need separate environments. The CE root pins Node 22.23.1 in `.nvmrc` and
the `yarn.lock` Git blob `66bda888fe584478f34f620ae6d9280045dac6cb`.
A compatible browser and driver, test services, local workers and account
fixtures must be verified before running the relevant native examples.
