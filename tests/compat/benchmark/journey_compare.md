# Compare isolated and composed R00 journeys

[The driver](journey_compare.py) starts fresh private GitCrab labs in sequence.
The first runs the [contribution](contributor.md) through revocation. The last
publishes a package and release after merging, then sends [GraphQL](journey_graphql.md)
reads as the owner and contributor at all four checkpoints. The release fault
adds a separate healthy publication between these runs. Each lab requires Git
LFS. No job or deployment runs. Deployment records exist only in the disposable
database.

Use the PostgreSQL 17 tools, CE source and pinned clients from the contribution
instructions. Supply a [frozen scope](inventory.md), an independently recorded
binary digest and build revision. Unset BASE_URL, DATABASE_URL and FORGE_REPOS.
Use a short private TMPDIR with at least 655 MiB free and a new output directory
outside both checkouts. On a non-root Linux host run

```bash
python3 -B scripts/compat.py run compat.benchmark.test_journey_compare --timeout 90
run_comparison() {
  python3 -B tests/compat/benchmark/journey_compare.py \
    --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --scope "$SCOPE" --ce-source "$CE" --out "$OUT/$1.json" --fault "$1"
}
run_comparison none || exit 1
for fault in wrong-issue wrong-asset; do
  rc=0
  run_comparison "$fault" || rc=$?
  test "$rc" = 1 || exit 1
done
```

## Expected fault evidence

Both deliberate faults must return 1, set `control_matched` to true and
identify exactly one failed handoff in `failure`. Unexpected differences,
missing evidence and early failures in a fault run return 2.

* `wrong-issue` changes the Developer's reloaded `R00Project` query to ask
  for the other existing issue. Expect W04 at `reloaded.developer.R00Project`.
* `wrong-asset` links the release to the valid package file `baseline.txt`
  from the initial Git revision. Expect W09 at `release_to_package`.
  The `focused` contribution and the `publication_control` with the correct
  LFS asset must both finish with `local_match`. In the combined run the 24
  GraphQL checks must still match. Both publications must produce the same
  50 REST operations in order, including actors, owners, routes, statuses and
  denials after membership removal. W08 still serves the correct attachment
  by name and ID. W09 selected the wrong file for its release link.

For the asset fault, `composed.publication.failed_links` retains that same
error at publication, after restart, after access removal and after a second
restart. Each linked file must hash to the baseline. The failed publication's
`verified` list stays empty. The standalone [publication command](contributor.md#extend-the-same-graph-with-a-package-and-a-release)
still stops at the first incorrect link. Only this comparison continues
after the exact expected error so later checkpoints remain observable.

## Interpretation

* A return code of 0 requires all focused checks, all publication checks and all
  GraphQL checks to agree with their local expectations. REST and Git traces,
  roles, order, rejection results, IIDs, fixture commits, attachment digest and
  restart checkpoints must agree across the fresh labs.
* Each lab checks the actual merge parents and tree. Fresh merges can have distinct
  timestamps. The comparison retains their individual SHAs and binds the release
  to its own merge. The raw graph digests include database-generated identifiers
  and stay local to each lab.
* A behavioral difference returns 1. An invalid pin, dirty driver, changed input,
  unavailable prerequisite or other lab error returns 2. A nested successful
  contribution can still be followed by a failed cross-check. Read the outer
  outcome and retain all runs.

This exercises a focused subset of #888. It gives no component votes and no
paired credit. The other roles, clients, transfers, CE counterpart and performance
runs remain open.
