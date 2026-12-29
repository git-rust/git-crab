# P02 workload plan preflight

Use these seven profiles for planning an isolated CE 19.6.2 and GitCrab
comparison on one Linux host before any transfer. Each has an independent
name, version and [pinned digest](workload_profiles.py). The historical
[E8 workload](../../../tools/e8/capacity-v1.json) and
[serial DB Swap workload](samples.md) retain their own sample definitions.

| Profile | Warm-up / timed per side | Operation and prerequisite |
| --- | ---: | --- |
| [issue-write-v1](workloads/issue-write-v1.json) | 8 / 80 | [Owner creates issues](planning.py) in a private empty project without CI. Retain the warm-up writes. Expect IID 9 through 88 during timing and read back every write afterward. |
| [large-history-v1](workloads/large-history-v1.json) | 8 / 80 | [Reporter reads the first 20 commits](../../../examples/e7/api.rs) with one client on a larger project. |
| [graphql-metadata-v1](workloads/graphql-metadata-v1.json) | 8 / 80 | Reuse the [T03](graphql_reads.py) owner metadata document, request bytes and expected projection. |
| [lfs-fetch-v1](workloads/lfs-fetch-v1.json) | 2 / 20 | Fetch the [selected object](../paired_lfs.py) as a reporter with an empty local store for each request. Verify the OID and size. |
| [wiki-search-v1](workloads/wiki-search-v1.json) | 8 / 80 | Use the [three seeded pages](../wiki_search.py) and require four ordered wiki matches with context. |
| [cold-app-v1](workloads/cold-app-v1.json) | 0 / 1 | Launch a fresh application process and complete the [owner GET](samples.py) without earlier HTTP requests. The database and host page cache remain warm. |
| [history-c8-v1](workloads/history-c8-v1.json) | 8 / 80 | Use the [E7 Git fixture](../../../tools/e7/git.sh). Eight clients each issue one warm-up and ten timed history reads. The existing E7 client runs only one and four clients. |

The plans use one closed loop per client with a common start barrier and
no replacements or retries. Serial numbers identify intended work. They
do not assert completion order across clients. These are new planning
defaults. Repetitions, uncertainty and performance thresholds require
separate evaluation.

## Prepare two private plans

From the repository root, select the reviewed candidate commit and release
binary SHA-256. Use a fresh private directory outside the checkout.

```sh
umask 077
tool=tests/compat/benchmark/workload_profiles.py
profile=issue-write-v1
for side in ce forge
do
  python3 -B "$tool" template --profile "$profile" --side "$side" \
    --candidate "$CANDIDATE" --binary-sha256 "$BINARY_SHA256" > "$PRIVATE/$side.json"
done
```

Record the following independently on each side in the null fields.

* `machine_sha256` identifies the same reviewed host and boot, including
  hardware, storage and clock configuration. `fixture_sha256` identifies the
  normalized logical fixture. For Git history use the inventory below.
* `limits` uses E8 cgroup v2 fields. Supply the kernel strings `cpu_max`,
  `memory_max` and effective `cpus`, and the boolean `shared` set to true.
  Use exact numeric versions under `clients`.
* `start_ns` reserves the beginning of the idle window on the shared
  monotonic clock. Reserve 30 seconds idle, 60 for warm-up where applicable
  and 300 for timed work with one-second resource sampling. The reservations
  must be disjoint in either order. The deadline never authorizes dropped work.

Keep both plan SHA-256 values separately before running. The check regenerates
the expected requests and verifies the side-specific E8 service boundaries,
CE revision and image, candidate revision and binary, release declarations,
driver hashes, topology, collection policy, cache, workload and host limits.

```sh
python3 -B "$tool" check --profile "$profile" \
  --candidate "$CANDIDATE" --binary-sha256 "$BINARY_SHA256" \
  --ce "$PRIVATE/ce.json" "$CE_PLAN_SHA256" --forge "$PRIVATE/forge.json" "$FORGE_PLAN_SHA256"
```

For either history profile first run the following command separately on
each frozen local repository. Supply `--repositories "$CE_REPO" "$FORGE_REPO"`
to `check` so it recomputes both inventories and verifies their planned digests.

```sh
python3 -B "$tool" history --profile "$profile" --repo "$REPO"
```

The two repositories must have distinct object stores. The checker reads
local objects with lazy fetching and replacement objects disabled. Require a
linear main branch with 64 commits and 32 branches for eight clients or
1,024 commits and 256 branches for the large profile. Feature branch N points
to main's Nth ancestor. Each main tip has one distinct 8,192-byte regular
file per commit. Use zero-based `file-N.bin` names and one-based `feature-N`
names, padded to the width of the largest index in each set. The digest
binds all branch tips, the tip tree and the ordered first 20 commit IDs.

## Interpret the result

Exit 0 produces a template or Git inventory. Exit 1 from `check` reports
plan differences and the missing paired timing adapter. Even with
`matched=true` every current profile is blocked. Exit 2 indicates unavailable
or invalid inputs, including a stale receipt or failed Git inventory.
No mode launches services or sends requests. The checker cannot attest to
build provenance, actual host settings, deployed fixture state, client overlap,
completed work or measured windows. It awards no performance approval.

Run the offline controls with
`python3 -B scripts/compat.py run compat.benchmark.test_workload_profiles --timeout 90`.
The tests use disposable local Git objects and synthetic plans. A contiguous
pair in reverse order matches. A single nanosecond of overlap fails. Replacing
one history client with another also fails at the same request count.
