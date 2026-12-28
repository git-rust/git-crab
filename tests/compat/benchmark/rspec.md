# Enumerate upstream QA examples

The collector resolves GitLab FOSS CE 19.6.2 QA declarations from commit
`1d622aeef067af01274e9569ac3760c8c15c7e1d`. It executes RSpec discovery
in a new archive with no instance URL, credentials or application services.
Example bodies never run. A dry run always contributes zero behavioral passes.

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
```

The runner uses native RSpec with seed 20261, C.UTF-8, UTC and QA dry-run
mode. It inspects all examples and records the selected subset separately.
A missing dependency, changed ID set or zero runnable selections blocks the
command. The report retains the declaring ID, definition and inclusion
locations, expectation name, flags, dependency tags and E8 assignments.
`ready` means selected for discovery. The real QA instance runner can add
filters for service availability, credentials, feature flags or quarantine.

The unfiltered catalog has 93 API and 275 browser declarations. Count
`translated` and `unassigned` as a partition of declarations for this adapter.
The 12 E8 assignments and the selection counters overlap that partition.
One behavior can have multiple upstream links. Never sum them as passes.

## Native shared example control

Run this in a temporary QA archive with its prepared bundle. Set
`BENCHMARK` to the absolute path of this directory and `OUT` outside the checkout.

```sh
bundle exec rspec --options /dev/null --dry-run --require "$BENCHMARK/rspec_export.rb" \
  --format GitCrabDeclarations --out "$OUT/shared.json" "$BENCHMARK/rspec_fixture.rb"
```

The two parameterized contexts share a definition and keep distinct IDs.
The other two entries are skipped and pending. Repeat with `--tag selected`
and a new output file to see both other entries marked filtered.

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
The tests demonstrate a changed candidate response and a broken CE control.
These translated checks use their own client identity. They leave native
client execution and all transfer legs pending. The F01 plan remains unchanged.

## Remaining scope

This slice covers QA discovery. Rails RSpec, Jest and actual browser sessions
need separate environments. The CE root pins Node 22.23.1 in `.nvmrc` and
the `yarn.lock` Git blob `66bda888fe584478f34f620ae6d9280045dac6cb`.
A compatible browser and driver, test services, local workers and account
fixtures must be verified before running the relevant native examples.
